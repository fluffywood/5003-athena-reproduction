#!/usr/bin/env python3
"""Measure offline-selected JOB hints against PostgreSQL on the same IMDb instance."""

from collections import defaultdict
from contextlib import closing
import hashlib
import json
import math
from pathlib import Path
import random
from statistics import mean, median, quantiles
import sys
from time import perf_counter

import psycopg2

sys.path.insert(0, str(Path.cwd()))
from src.Athena.ridge_router import join_order_matches, normalize_hint
from src.utils.plan_utils import plan_to_leading_hint


TOLERANCE = 0.20
REPEATS = 3
TIMEOUT_MS = 30000
MAX_HINTS = 6
ARCHIVE = Path("datasets/imdb/JOB/Athena")


def note(message):
    print(message, file=sys.stderr, flush=True)


def query_text(workload, name):
    return (Path("workloads") / workload / f"{name}.sql").read_text(encoding="utf-8")


def read_archive(names):
    archive_names = json.loads((ARCHIVE / "names.json").read_text(encoding="utf-8"))
    return {
        name: json.loads((ARCHIVE / f"query_{archive_names.index(name):04d}.json").read_text(encoding="utf-8"))
        for name in names
    }


def shortlist(names):
    relative = defaultdict(dict)
    for name, candidates in read_archive(names).items():
        observations = defaultdict(list)
        baseline = candidates[0]["Execution Time"]
        for candidate in candidates[1:]:
            time_ms = candidate.get("Execution Time")
            if not isinstance(time_ms, (int, float)) or not math.isfinite(time_ms) or time_ms <= 0:
                continue
            try:
                hint = normalize_hint(plan_to_leading_hint(candidate))
            except (KeyError, IndexError, ValueError):
                continue
            observations[hint].append(time_ms / baseline)
        for hint, ratios in observations.items():
            relative[hint][name] = median(ratios)

    shared = {hint: list(by_query.values()) for hint, by_query in relative.items() if len(by_query) == len(names)}
    if not shared:
        return []
    average = sorted(shared, key=lambda hint: (mean(shared[hint]), hint))
    worst = sorted(shared, key=lambda hint: (max(shared[hint]), hint))
    pooled = list(dict.fromkeys(hint for row in zip(average, worst) for hint in row))
    return pooled[:MAX_HINTS]


def connection(geqo_threshold):
    conn = psycopg2.connect(dbname="imdb", host="localhost", application_name="par2qo_hint_pilot")
    conn.autocommit = True
    with conn.cursor() as cursor:
        cursor.execute("SET default_transaction_read_only = on")
        cursor.execute("SET enable_join_order_plans = off")
        cursor.execute("SET geqo_threshold = %s", (geqo_threshold,))
        cursor.execute("SET statement_timeout = %s", (TIMEOUT_MS,))
        cursor.execute("SHOW pg_hint_plan.enable_hint")
        if cursor.fetchone()[0] != "on":
            conn.close()
            raise RuntimeError("pg_hint_plan is not enabled")
    return conn


def timed_query(cursor, sql, hint):
    started = perf_counter()
    if hint is not None:
        sql = f"/*+ Leading({hint}) */ {sql}"
    try:
        cursor.execute("EXPLAIN (ANALYZE, TIMING OFF, SUMMARY, FORMAT JSON) " + sql)
        plan = cursor.fetchone()[0][0]
    except psycopg2.errors.QueryCanceled:
        return {"status": "timeout", "wall_ms": (perf_counter() - started) * 1000}
    wall_ms = (perf_counter() - started) * 1000
    matched = hint is None or join_order_matches(plan, hint)
    return {
        "status": "ok" if matched else "hint_mismatch",
        "wall_ms": wall_ms,
        "planning_ms": plan["Planning Time"],
        "execution_ms": plan["Execution Time"],
    }


def execute(cursor, sql, hint):
    if hint is not None:
        sql = f"/*+ Leading({hint}) */ {sql}"
    cursor.execute(sql)
    return cursor.fetchall()


def collect_training(cursors, names, hints):
    observations = []
    for i, name in enumerate(names):
        sql = query_text("JOB", name)
        for rep in range(REPEATS):
            offset = (i + rep) % len(hints)
            for hint in hints[offset:] + hints[:offset]:
                observed = timed_query(cursors[hint is not None], sql, hint)
                observations.append({"query": name, "hint": hint, "repeat": rep, **observed})
        note(f"Measured training query {name}")
    return observations


def summarize_training(names, hints, training):
    times = defaultdict(list)
    invalid_hints = set()
    for row in training:
        if row["status"] == "ok":
            times[row["query"], row["hint"]].append(row["execution_ms"])
        else:
            invalid_hints.add(row["hint"])
    if None in invalid_hints:
        raise RuntimeError("PostgreSQL default failed on a training query")
    eligible = [hint for hint in hints if hint not in invalid_hints]
    medians = {hint: {name: median(times[name, hint]) for name in names} for hint in eligible}
    best = {name: min(scores[name] for scores in medians.values()) for name in names}
    return [
        {
            "hint": hint,
            "execution_medians_ms": measurements,
            "mean_ms": mean(measurements.values()),
            "penalty_ms": mean(
                time_ms - best[name] if time_ms > (1 + TOLERANCE) * best[name] else 0.0
                for name, time_ms in measurements.items()
            ),
        }
        for hint, measurements in medians.items()
    ]


def check_validation(cursors, name, hint):
    measurements = collect_training(cursors, [name], [None, hint] if hint is not None else [None])
    default = [row["wall_ms"] for row in measurements if row["hint"] is None and row["status"] == "ok"]
    suggested = [row["wall_ms"] for row in measurements if row["hint"] is not None and row["status"] == "ok"]
    if len(default) != REPEATS:
        raise RuntimeError(f"PostgreSQL default failed on validation query {name}")
    approved = len(suggested) == REPEATS and median(suggested) < median(default)
    return approved, measurements


def benchmark(cursors, queries, policies):
    hints = list(dict.fromkeys(policies.values()))
    results = []
    randomizer = random.Random(3407)
    for index, (name, sql) in enumerate(queries):
        order = list(hints)
        randomizer.shuffle(order)
        for rep in range(REPEATS):
            offset = rep % len(order)
            for hint in order[offset:] + order[:offset]:
                row = timed_query(cursors[hint is not None], sql, hint)
                results.extend(
                    {"query": name, "policy": policy, "hint": hint, "repeat": rep, **row}
                    for policy, chosen in policies.items()
                    if chosen == hint
                )
        if (index + 1) % 5 == 0 or index + 1 == len(queries):
            note(f"Benchmarked {index + 1}/{len(queries)} held-out SQLs")
    return results


def summarize(rows, policies, query_names):
    per_query = {}
    for policy in policies:
        results = [row for row in rows if row["policy"] == policy]
        successful = defaultdict(list)
        for row in results:
            if row["status"] == "ok":
                successful[row["query"]].append(row)
        per_query[policy] = {
            name: {
                metric: median(row[metric] for row in repeats)
                for metric in ("wall_ms", "planning_ms", "execution_ms")
            }
            for name, repeats in successful.items()
            if len(repeats) == REPEATS
        }

    summary = {}
    reference = per_query["postgres_default"]
    for policy in policies:
        complete = per_query[policy]
        paired = sorted(reference.keys() & complete.keys())
        wall = [complete[name]["wall_ms"] for name in paired]
        baseline_wall = [reference[name]["wall_ms"] for name in paired]
        policy_rows = [row for row in rows if row["policy"] == policy]
        summary[policy] = {
            "complete_queries": len(complete),
            "expected_queries": len(query_names),
            "paired_queries": len(paired),
            "timeouts": sum(row["status"] == "timeout" for row in policy_rows),
            "hint_mismatches": sum(row["status"] == "hint_mismatch" for row in policy_rows),
            "paired_wall_ms": sum(wall),
            "paired_postgres_wall_ms": sum(baseline_wall),
            "paired_wall_p95_ms": quantiles(wall, n=20, method="inclusive")[-1] if len(wall) > 1 else None,
            "paired_planning_ms": sum(complete[name]["planning_ms"] for name in paired),
            "paired_execution_ms": sum(complete[name]["execution_ms"] for name in paired),
            "slower_queries_vs_postgres": sum(elapsed > default for elapsed, default in zip(wall, baseline_wall)),
        }
    return per_query, summary


def run_template(cursors, template):
    train_files = sorted(
        path for path in Path("workloads/JOB").glob(f"{template + 1}*.sql")
        if path.stem[:-1] == str(template + 1)
    )
    names = [path.stem for path in train_files]
    if len(names) < 3:
        raise RuntimeError(f"Template {template:02d} needs at least three original JOB variants")
    train_names, validation_name = names[:-1], names[-1]
    test_paths = sorted(Path("workloads/JOB-sample").glob(f"{template:02d}_*.sql"))
    if not test_paths:
        raise RuntimeError(f"Missing JOB-sample queries for template {template:02d}")
    queries = [(path.stem, path.read_text(encoding="utf-8")) for path in test_paths]
    training_hashes = {hashlib.sha256(path.read_bytes()).digest() for path in train_files}
    if any(hashlib.sha256(sql.encode()).digest() in training_hashes for _, sql in queries):
        raise RuntimeError("Exact SQL overlap between JOB training and JOB-sample test queries")

    hints = [None, *shortlist(train_names)]
    note(f"Template {template:02d}: {len(hints) - 1} candidate hints, {len(queries)} tests")
    training_started = perf_counter()
    measurements = collect_training(cursors, train_names, hints)
    scores = summarize_training(train_names, hints, measurements)
    fastest = min(scores, key=lambda row: row["mean_ms"])["hint"]
    robust = min(scores, key=lambda row: (row["penalty_ms"], row["mean_ms"]))["hint"]
    approved, validation = check_validation(cursors, validation_name, robust)
    offline_seconds = perf_counter() - training_started
    deployed = robust if approved else None
    policies = {"postgres_default": None, "mean_fixed": fastest, "penalty_guarded": deployed}
    if robust is not None and not approved:
        policies["penalty_without_guard_diagnostic"] = robust
    note(f"Template {template:02d}: penalty hint {'passed' if approved else 'did not pass'} validation")

    for name, sql in (queries[0], queries[-1]):
        expected = execute(cursors[False], sql, None)
        for hint in set(policies.values()) - {None}:
            if execute(cursors[True], sql, hint) != expected:
                raise RuntimeError(f"Different SQL result from the hinted arm on {name}")

    rows = benchmark(cursors, queries, policies)
    per_query, summary = summarize(rows, policies, [name for name, _ in queries])
    return {
        "job_sample_template": template,
        "training_queries": train_names,
        "validation_query": validation_name,
        "test_queries": [name for name, _ in queries],
        "sql_equality_checked": [queries[0][0], queries[-1][0]],
        "offline_measurement_and_validation_seconds": offline_seconds,
        "penalty_hint_validated": approved,
        "policies": policies,
        "training_scores": scores,
        "training_measurements": measurements,
        "validation_measurements": validation,
        "test_measurements": rows,
        "per_query_medians": per_query,
        "summary": summary,
    }


def main():
    templates = [int(template) for template in sys.argv[1:]] or [28]
    with closing(connection(12)) as default, closing(connection(20)) as hinted:
        with default.cursor() as default_cursor, hinted.cursor() as hinted_cursor:
            default_cursor.execute(
                "SELECT version(), current_setting('shared_buffers'), current_setting('shared_preload_libraries')"
            )
            pg_version, shared_buffers, preloaded = default_cursor.fetchone()
            default_cursor.execute(
                "SELECT default_version, installed_version FROM pg_available_extensions WHERE name = 'pg_hint_plan'"
            )
            extension = default_cursor.fetchone()
            if "pg_hint_plan" not in preloaded and (extension is None or extension[1] is None):
                raise RuntimeError("The IMDb database is not configured to load pg_hint_plan")
            results = [run_template({False: default_cursor, True: hinted_cursor}, template) for template in templates]
    print(json.dumps({
        "postgresql": pg_version,
        "shared_buffers": shared_buffers,
        "pg_hint_plan_available_version": extension[0] if extension else None,
        "pg_hint_plan_sql_extension_version": extension[1] if extension else None,
        "shared_preload_libraries": preloaded,
        "repeats": REPEATS,
        "timeout_ms": TIMEOUT_MS,
        "tolerance": TOLERANCE,
        "default_geqo_threshold": 12,
        "hinted_geqo_threshold": 20,
        "templates": results,
    }, indent=2))


if __name__ == "__main__":
    main()
