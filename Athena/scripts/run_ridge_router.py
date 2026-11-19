#!/usr/bin/env python3
"""Collect JOB labels, train a CPU ridge model, and generate shortlisted plans."""

import argparse
from collections import Counter, defaultdict
import json
import math
import os
from pathlib import Path
import re
from statistics import median
import sys
from time import perf_counter

import psycopg2

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.Athena.ridge_router import RidgeRouter, extract_features, join_order_matches, normalize_hint
from src.utils.db_utils import DBConn
from src.utils.workload_utils import read_workload


VERSION = 1
MAX_HINTS = 5
EXPORT_PATH = Path(os.environ.get("ATHENA_PLANS_FILE", "/tmp/Athena_join_order_plans.txt"))
DEFAULT_SETTINGS = ("SET enable_join_order_plans = off", "SET geqo_threshold = 12")
HINT_SETTINGS = ("SET enable_join_order_plans = off", "SET geqo_threshold = 20")
EXPLORER_SETTINGS = ("SET enable_join_order_plans = on", "SET geqo_threshold = 20")


def log(message):
    print(message, file=sys.stderr)


def template_for(name, workload):
    original = workload == "JOB"
    pattern = r"(\d+)[a-z]" if original else r"(\d+)_\d+"
    match = re.fullmatch(pattern, name)
    if match is None:
        raise ValueError(f"Invalid query name {name!r} for {workload}")
    # JOB-sample numbers templates from zero, while JOB starts at one.
    return str(int(match[1]) + (0 if original else 1))


def plan(db, query, settings, timeout_ms):
    return db.get_plan(query, (*settings, f"SET statement_timeout = {timeout_ms}"))


def hinted_query(query, hint):
    return f"/*+ Leading({hint}) */ {query}"


def export_state():
    try:
        stat = EXPORT_PATH.stat()
    except FileNotFoundError:
        return None
    return stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def discover_hints(db, query, timeout_ms):
    before = export_state()
    plan(db, query, EXPLORER_SETTINGS, timeout_ms)
    after = export_state()
    if after is None or after == before:
        raise ValueError(f"Athena did not refresh the plan export at {EXPORT_PATH}")
    lines = EXPORT_PATH.read_text(encoding="utf-8").splitlines()
    if export_state() != after:
        raise ValueError("Athena's plan export changed while reading it. Run collection serially.")
    hints = set()
    for line in lines:
        if not line.strip():
            continue
        try:
            hints.add(normalize_hint(line))
        except ValueError as error:
            log(f"Ignoring invalid exported hint: {error}")
    return hints


def measure(db, query, settings, repeats, timeout_ms, hint=None):
    times = []
    for _ in range(repeats):
        try:
            result = db.get_result(query, settings, timeout=timeout_ms)
        except psycopg2.errors.QueryCanceled:
            db.rollback()
            raise ValueError("EXPLAIN ANALYZE timed out") from None
        if hint is not None and not join_order_matches(result, hint):
            raise ValueError("EXPLAIN ANALYZE used a different join order")
        execution_ms = result.get("Execution Time")
        if not isinstance(execution_ms, (int, float)) or not math.isfinite(execution_ms) or execution_ms <= 0:
            raise ValueError("missing or invalid execution time")
        times.append(execution_ms)
    return median(times)


def collect_template(db, template, queries, args):
    observed = Counter()
    defaults = {}
    for name, query in queries:
        try:
            default = plan(db, query, DEFAULT_SETTINGS, args.timeout_ms)
            candidates = discover_hints(db, query, args.timeout_ms)
        except psycopg2.errors.QueryCanceled:
            db.rollback()
            log(f"Skipping {name}: EXPLAIN timed out")
            continue
        except ValueError as error:
            log(f"Skipping {name}: {error}")
            continue
        defaults[name] = default
        for hint in candidates:
            try:
                extract_features(default, hint)
            except ValueError:
                continue
            observed[hint] += 1

    shortlist = sorted(observed, key=lambda hint: (-observed[hint], hint))[:args.max_hints]
    log(f"JOB template {template}: measuring {len(shortlist)} hints from {len(defaults)} queries")
    samples = []
    for name, query in queries:
        if name not in defaults or not shortlist:
            continue
        try:
            default_ms = measure(db, query, DEFAULT_SETTINGS, args.repeats, args.timeout_ms)
        except ValueError as error:
            log(f"Skipping {name}: {error}")
            continue
        for hint in shortlist:
            try:
                features = extract_features(defaults[name], hint)
                hinted_ms = measure(
                    db, hinted_query(query, hint), HINT_SETTINGS, args.repeats, args.timeout_ms, hint=hint
                )
            except ValueError as error:
                log(f"Skipping {name} {hint}: {error}")
                continue
            samples.append({
                "template": template, "query": name, "hint": hint, "features": features,
                "default_ms": default_ms, "hinted_ms": hinted_ms, "runtime_ratio": hinted_ms / default_ms,
            })
    measured_hints = {sample["hint"] for sample in samples}
    return [hint for hint in shortlist if hint in measured_hints], samples


def collect(args):
    workload = defaultdict(list)
    names, queries = read_workload("JOB")
    for name, query in zip(names, queries):
        workload[template_for(name, "JOB")].append((name, query))
    templates = [str(value) for value in sorted(set(args.template))]
    missing = [template for template in templates if template not in workload]
    if missing:
        raise ValueError(f"No original JOB queries for template(s) {', '.join(missing)}")

    library = {}
    samples = []
    with DBConn(args.database) as db:
        for template in templates:
            library[template], measured = collect_template(db, template, workload[template], args)
            samples.extend(measured)
    if not samples:
        raise ValueError("No validated runtime samples were collected")
    return {"version": VERSION, "database": args.database, "templates": library, "samples": samples}


def load_artifact(path):
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or payload.get("version") != VERSION or payload.get("database") != "imdb":
        raise ValueError(f"Expected a version {VERSION} IMDb router artifact at {path}")
    return payload


def load_library(payload):
    library = payload["templates"]
    if not isinstance(library, dict):
        raise ValueError("Artifact template library must be an object")
    normalized = {}
    for template, hints in library.items():
        if not isinstance(hints, list) or len(hints) > MAX_HINTS:
            raise ValueError(f"Template {template} must have a list of at most {MAX_HINTS} hints")
        normalized[template] = list(dict.fromkeys(normalize_hint(hint) for hint in hints))
    return normalized


def train(args):
    payload = load_artifact(args.samples)
    samples = payload["samples"]
    library = load_library(payload)
    for sample in samples:
        if template_for(sample["query"], "JOB") != sample["template"]:
            raise ValueError(f"Sample {sample['query']} does not belong to template {sample['template']}")
        if sample["hint"] not in library.get(sample["template"], []):
            raise ValueError(f"Sample {sample['query']} has a hint outside its template library")
    model = RidgeRouter.fit(
        [sample["features"] for sample in samples], [sample["runtime_ratio"] for sample in samples], alpha=args.alpha
    )
    return {
        "version": VERSION, "database": payload["database"], "templates": library,
        "sample_count": len(samples), "ridge": model.to_dict(),
    }


def materialize(db, query, default, hints, model, args):
    plans = [default]
    scored = []
    ineligible = []
    for hint in hints:
        try:
            score = model.predict_log_ratio(default, hint)
        except ValueError as error:
            ineligible.append({"hint": hint, "status": "ineligible", "reason": str(error)})
            continue
        scored.append({"hint": hint, "predicted_log_ratio": score, "status": "not_explained"})
    scored.sort(key=lambda candidate: (candidate["predicted_log_ratio"], candidate["hint"]))
    attempts = scored[:args.top_k]
    for candidate in attempts:
        hint = candidate["hint"]
        try:
            result = plan(db, hinted_query(query, hint), HINT_SETTINGS, args.timeout_ms)
        except psycopg2.errors.QueryCanceled:
            db.rollback()
            candidate["status"] = "timeout"
            continue
        candidate["planning_ms"] = result.get("Planning Time")
        if not join_order_matches(result, hint):
            candidate["status"] = "hint_mismatch"
            continue
        candidate.update(status="accepted", plan_index=len(plans))
        plans.append(result)
    return plans, scored + ineligible, len(attempts)


def route(args):
    payload = load_artifact(args.model)
    library = load_library(payload)
    model = RidgeRouter.from_dict(payload["ridge"])
    template = template_for(args.query, args.workload)
    query = (Path("workloads") / args.workload / f"{args.query}.sql").read_text(encoding="utf-8")
    hints = library.get(template, [])

    started = perf_counter()
    with DBConn(payload["database"]) as db:
        default = plan(db, query, DEFAULT_SETTINGS, args.timeout_ms)
        plans, scores, attempts = materialize(db, query, default, hints, model, args)
    return {
        "status": "routed" if len(plans) > 1 else "fallback_required",
        "query": args.query, "workload": args.workload, "template": template,
        "plans": plans, "candidate_scores": scores,
        "planning": {
            "default_explain_calls": 1, "hinted_explain_calls": attempts, "explorer_explain_calls": 0,
            "default_planning_ms": default.get("Planning Time"), "accepted_hinted_explains": len(plans) - 1,
            "wall_time_ms": (perf_counter() - started) * 1000,
        },
    }


def positive_int(value):
    number = int(value)
    if not 1 <= number <= 2_147_483_647:
        raise argparse.ArgumentTypeError("must be an integer from 1 to 2147483647")
    return number


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)

    collect_parser = subcommands.add_parser("collect", help="label hints using original JOB queries")
    collect_parser.add_argument("--template", type=positive_int, action="append", required=True)
    collect_parser.add_argument("--database", choices=("imdb",), default="imdb")
    collect_parser.add_argument("--max-hints", type=int, choices=range(1, MAX_HINTS + 1), default=MAX_HINTS)
    collect_parser.add_argument("--repeats", type=positive_int, default=1)
    collect_parser.add_argument("--timeout-ms", type=positive_int, default=5000)
    collect_parser.set_defaults(run=collect)

    train_parser = subcommands.add_parser("train", help="fit and serialize the ridge router")
    train_parser.add_argument("--samples", type=Path, required=True)
    train_parser.add_argument("--alpha", type=float, default=1.0)
    train_parser.set_defaults(run=train)

    route_parser = subcommands.add_parser("route", help="generate a default plan and a shortlist of hinted plans")
    route_parser.add_argument("--model", type=Path, required=True)
    route_parser.add_argument("--query", required=True, help="SQL filename without its .sql extension")
    route_parser.add_argument("--workload", choices=("JOB", "JOB-sample"), default="JOB-sample")
    route_parser.add_argument("--top-k", type=int, choices=range(1, MAX_HINTS + 1), default=2)
    route_parser.add_argument("--timeout-ms", type=positive_int, default=5000)
    route_parser.set_defaults(run=route)

    args = parser.parse_args()
    try:
        output = json.dumps(args.run(args), allow_nan=False)
    except (OSError, TypeError, ValueError, KeyError, psycopg2.Error) as error:
        parser.error(str(error))
    print(output)


if __name__ == "__main__":
    main()
