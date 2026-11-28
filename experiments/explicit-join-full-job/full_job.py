#!/usr/bin/env python3
"""Train fixed JOB join trees and benchmark their full PostgreSQL SELECT workload."""

from collections import Counter, defaultdict
from contextlib import ExitStack, closing
import hashlib
import json
import math
import os
from pathlib import Path
import random
import re
from statistics import mean, median
import sys
from time import perf_counter
from typing import NamedTuple

import psycopg2

sys.path.insert(0, "/prior")
from compare_explicit_join import connection, unordered
from src.Athena.ridge_router import _format_tree, _parse_hint, _read_plan_tree


ROOT = Path("/experiment")
ARCHIVE = Path("datasets/imdb/JOB/Athena")
TRAIN = Path("workloads/JOB")
TEST = Path("workloads/JOB-sample")
LITERAL = re.compile(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|--[^\n]*|/\*.*?\*/", re.S)
FROM_WHERE = re.compile(r"\bFROM\b(?P<relations>.*?)\bWHERE\b", re.S | re.I)
RELATION = re.compile(r"\s*([a-z_]\w*)\s+(?:AS\s+)?([a-z_]\w*)\s*", re.I | re.ASCII)
ARMS = ("postgres_default", "explicit_join_policy")
TRAIN_TIMEOUT = "35s"
TEST_TIMEOUT = "120s"
SHORTLIST_SIZE = 2
TOLERANCE = 0.20
SEED = 3407


class Query(NamedTuple):
    name: str
    family: int
    sql: str
    relations: dict
    from_start: int
    from_end: int


def tell(message):
    print(message, file=sys.stderr, flush=True)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def load_queries(folder, original):
    queries = []
    filename_pattern = r"(\d+)[a-z]" if original else r"(\d+)_\d+"
    for path in sorted(folder.glob("*.sql")):
        sql = path.read_text(encoding="utf-8")
        name = re.fullmatch(filename_pattern, path.stem)
        masked = LITERAL.sub(lambda match: " " * len(match[0]), sql)
        match = FROM_WHERE.search(masked)
        if name is None:
            raise ValueError(f"Unrecognized query name {path}")
        family = int(name[1]) - int(original)
        relations = {}
        if match is not None:
            for reference in match["relations"].split(","):
                rel = RELATION.fullmatch(reference)
                if rel is None or rel[2].lower() in relations:
                    relations.clear()
                    break
                relations[rel[2].lower()] = rel[1].lower()
        start, end = match.span("relations") if match is not None else (0, 0)
        queries.append(Query(path.stem, family, sql, relations, start, end))
    expected = 113 if original else 983
    if len(queries) != expected or len({q.family for q in queries}) != 33:
        raise ValueError(f"Unexpected corpus size in {folder}: {len(queries)}")
    return queries


def alias_map(source, dest):
    if source == dest and source:
        return {alias: alias for alias in source}
    if not source or Counter(source.values()) != Counter(dest.values()):
        raise ValueError("Different relation multisets")
    if len(set(source.values())) != len(source):
        raise ValueError("Ambiguous alias mapping across self joins")
    by_table = {table: alias for alias, table in dest.items()}
    return {alias: by_table[table] for alias, table in source.items()}


def remap(tree, mapping):
    if isinstance(tree, str):
        return mapping[tree]
    return tuple(remap(child, mapping) for child in tree)


def rewrite(query, tree, canonical):
    mapped = remap(tree, alias_map(canonical, query.relations))

    def render(node):
        if isinstance(node, str):
            return f"{query.relations[node]} AS {node}"
        return "(" + " CROSS JOIN ".join(render(child) for child in node) + ")"

    return query.sql[:query.from_start] + " " + render(mapped) + "\n" + query.sql[query.from_end:], mapped


def query_digest(queries):
    return digest(json.dumps([(q.name, q.sql) for q in queries], ensure_ascii=False).encode())


def connect(timeout, explicit=False):
    conn = connection(12)
    with conn.cursor() as cursor:
        cursor.execute("SET statement_timeout = %s", (timeout,))
        if explicit:
            cursor.execute("SET join_collapse_limit = 1")
    return conn


def timed(cursor, sql, started=None):
    if started is None:
        started = perf_counter()
    try:
        cursor.execute(sql)
        rows = cursor.fetchall()
    except psycopg2.errors.QueryCanceled:
        return {"status": "timeout", "wall_ms": (perf_counter() - started) * 1000}, None
    return {"status": "ok", "wall_ms": (perf_counter() - started) * 1000}, rows


def archive_shortlist(queries, canonical, indices):
    observations = defaultdict(dict)
    representative = {}
    for q in queries:
        try:
            mapping = alias_map(q.relations, canonical)
        except ValueError:
            continue
        data = json.loads((ARCHIVE / f"query_{indices[q.name]:04d}.json").read_text())
        baseline = data[0].get("Execution Time")
        if not isinstance(baseline, (int, float)) or baseline <= 0:
            continue
        ratios = defaultdict(list)
        for record in data:
            milliseconds = record.get("Execution Time")
            if not isinstance(milliseconds, (int, float)) or not math.isfinite(milliseconds) or milliseconds <= 0:
                continue
            try:
                directed = remap(_read_plan_tree(record), mapping)
            except (ValueError, KeyError):
                continue
            grouping = unordered(directed)
            ratios[grouping].append(milliseconds / baseline)
            representative.setdefault(grouping, directed)
        for grouping, values in ratios.items():
            observations[grouping][q.name] = median(values)
    ranking = [
        {"tree": _format_tree(representative[group]), "archive_ratios": measured,
         "support": len(measured), "mean_ratio": mean(measured.values()), "worst_ratio": max(measured.values())}
        for group, measured in observations.items()
    ]
    by_mean = sorted(ranking, key=lambda row: (-row["support"], row["mean_ratio"], row["worst_ratio"], row["tree"]))
    by_worst = sorted(ranking, key=lambda row: (-row["support"], row["worst_ratio"], row["mean_ratio"], row["tree"]))
    selected = {}
    for pair in zip(by_mean, by_worst):
        for row in pair:
            selected.setdefault(row["tree"], row)
            if len(selected) == SHORTLIST_SIZE:
                return list(selected.values())
    return list(selected.values())


def record_line(path, row):
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def read_log(path):
    if not path.exists():
        return []
    data = path.read_bytes()
    if data and not data.endswith(b"\n"):
        data = data[: data.rfind(b"\n") + 1]
        path.write_bytes(data)
    return [json.loads(line) for line in data.splitlines()]


def atomic_json(path, value):
    tmp = path.with_suffix(".partial")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def train_group(family, queries, candidates, canonical, cursors):
    baseline = {}
    evaluations = {row["tree"]: [] for row in candidates}
    trees = {row["tree"]: _parse_hint(row["tree"])[0] for row in candidates}
    for index, query in enumerate(queries):
        order = [None, *trees]
        offset = index % len(order)
        outcome = {}
        for candidate in order[offset:] + order[:offset]:
            if candidate is None:
                stats, values = timed(cursors["default"], query.sql)
            else:
                try:
                    sql, _ = rewrite(query, trees[candidate], canonical)
                except ValueError:
                    stats, values = {"status": "unsupported_shape"}, None
                else:
                    stats, values = timed(cursors["explicit"], sql)
            outcome[candidate] = (stats, values)
        reference, expected = outcome[None]
        baseline[query.name] = reference
        for candidate in trees:
            stats, actual = outcome[candidate]
            if expected is not None and actual is not None and actual != expected:
                stats["status"] = "result_mismatch"
            evaluations[candidate].append({"query": query.name, **stats})

    valid = []
    training_complete = all(row["status"] == "ok" for row in baseline.values())
    if training_complete:
        for row in candidates:
            candidate = row["tree"]
            attempts = evaluations[candidate]
            if any(arm["status"] != "ok" for arm in attempts):
                continue
            sql, expected = rewrite(queries[0], trees[candidate], canonical)
            cursors["explicit"].execute("EXPLAIN (FORMAT JSON) " + sql)
            plan = cursors["explicit"].fetchone()[0][0]
            try:
                grouping_matched = unordered(_read_plan_tree(plan)) == unordered(expected)
            except ValueError:
                grouping_matched = False
            row["training_plan_grouping_matched"] = grouping_matched
            if grouping_matched:
                valid.append(row)

    best = {name: baseline[name].get("wall_ms") for name in baseline}
    for row in valid:
        for attempt in evaluations[row["tree"]]:
            name = attempt["query"]
            best[name] = min(best[name], attempt["wall_ms"])
    for row in valid:
        measurements = evaluations[row["tree"]]
        row["training_wall_ms"] = sum(arm["wall_ms"] for arm in measurements)
        row["training_penalty_ms"] = sum(
            arm["wall_ms"] - best[arm["query"]]
            for arm in measurements
            if arm["wall_ms"] > (1 + TOLERANCE) * best[arm["query"]]
        )
    chosen = min(
        valid, key=lambda row: (row["training_penalty_ms"], row["training_wall_ms"], row["tree"]), default=None
    )
    return {
        "family": family,
        "training_queries": [q.name for q in queries],
        "canonical_relations": canonical,
        "chosen_tree": chosen["tree"] if chosen else None,
        "fallback_reason": None if chosen else "no_verified_tree",
        "baseline_training": baseline,
        "candidate_evaluations": evaluations,
        "shortlist": candidates,
    }


def train():
    queries = load_queries(TRAIN, original=True)
    families = defaultdict(list)
    for query in queries:
        families[query.family].append(query)
    indices = {name: i for i, name in enumerate(json.loads((ARCHIVE / "names.json").read_text()))}
    prior = json.loads(Path("/prior/results.json").read_text())["templates"][0]
    frozen = prior["policies"]["penalty_guarded"]
    source_sha = query_digest(queries)
    log = ROOT / "training.jsonl"
    records = read_log(log)
    trained = {record["family"]: record for record in records}
    if len(trained) != len(records) or any(record["training_sql_sha256"] != source_sha for record in records):
        raise RuntimeError("Existing training progress does not match this run")
    with closing(connect(TRAIN_TIMEOUT)) as default, closing(connect(TRAIN_TIMEOUT, explicit=True)) as explicit:
        with default.cursor() as base, explicit.cursor() as reform:
            cursors = {"default": base, "explicit": reform}
            for family, variants in sorted(families.items()):
                if family in trained:
                    continue
                canonical = variants[0].relations
                if family == 28:
                    candidates = [{"tree": frozen, "provenance": "prior policy, trained on 29a/29b and calibrated on 29c"}]
                else:
                    candidates = archive_shortlist(variants, canonical, indices)
                result = train_group(family, variants, candidates, canonical, cursors)
                result["training_sql_sha256"] = source_sha
                record_line(log, result)
                trained[family] = result
                tell(f"Training {len(trained)}/33, template {family:02}: {len(candidates)} candidate(s), "
                     + ("selected" if result["chosen_tree"] else "default fallback"))
    atomic_json(ROOT / "policy.json", {
        "training_count": len(queries),
        "training_sql_sha256": source_sha,
        "shortlist_size": SHORTLIST_SIZE,
        "training_measurements_per_arm": 1,
        "training_timeout": TRAIN_TIMEOUT,
        "penalty_fraction": TOLERANCE,
        "families": {str(k): trained[k] for k in sorted(trained)},
    })


def test_order(queries):
    by_family = defaultdict(list)
    for query in queries:
        by_family[query.family].append(query)
    rng = random.Random(SEED)
    order = []
    for family, items in sorted(by_family.items()):
        rng.shuffle(items)
        order.extend((q, ARMS if (index + family) % 2 == 0 else ARMS[::-1]) for index, q in enumerate(items))
    rng.shuffle(order)
    return order


def measure_pair(query, order, policy, choice, cursors):
    stats, values = {}, {}
    applied, reason = False, policy["fallback_reason"]
    for arm in order:
        if arm == ARMS[0]:
            stats[arm], values[arm] = timed(cursors["default"], query.sql)
        else:
            started = perf_counter()
            sql, cursor = query.sql, cursors["fallback"]
            if choice is not None:
                try:
                    sql, _ = rewrite(query, choice, policy["canonical_relations"])
                except ValueError:
                    reason = "unsupported_test_shape"
                else:
                    applied, cursor = True, cursors["explicit"]
            stats[arm], values[arm] = timed(cursor, sql, started)
    baseline, candidate = (values[arm] for arm in ARMS)
    return {
        "query": query.name, "family": query.family, "order": order, "arms": stats,
        "explicit_applied": applied,
        "fallback_reason": None if applied else reason,
        "matching_results": baseline == candidate if baseline is not None and candidate is not None else None,
        "baseline_all_null": bool(baseline) and all(value is None for row in baseline for value in row) if baseline is not None else None,
    }


def p95(values):
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * 0.95
    index = int(position)
    following = min(index + 1, len(ordered) - 1)
    return ordered[index] + (position - index) * (ordered[following] - ordered[index])


def stats(records):
    left, right, ratios = [], [], []
    confirmed = []
    for record in records:
        a, b = (record["arms"][arm] for arm in ARMS)
        left.append(a["wall_ms"])
        right.append(b["wall_ms"])
        if record["matching_results"] is True:
            ratios.append(b["wall_ms"] / a["wall_ms"])
            confirmed.append({
                "query": record["query"], "ratio": ratios[-1],
                "delta_ms": b["wall_ms"] - a["wall_ms"],
                "baseline_ms": a["wall_ms"], "policy_ms": b["wall_ms"],
            })
    return {
        "queries": len(records),
        "results_verified": len(confirmed),
        "result_mismatches": sum(record["matching_results"] is False for record in records),
        "explicit_applied": sum(record["explicit_applied"] for record in records),
        "fallbacks": dict(Counter(record["fallback_reason"] for record in records if not record["explicit_applied"])),
        "timeouts": {arm: sum(record["arms"][arm]["status"] == "timeout" for record in records) for arm in ARMS},
        "total_default_ms": sum(left),
        "total_policy_ms": sum(right),
        "p95_default_ms": p95(left),
        "p95_policy_ms": p95(right),
        "p95_paired_ratio": p95(ratios),
        "faster": sum(ratio < 1 for ratio in ratios),
        "slower": sum(ratio > 1 for ratio in ratios),
        "over_10_percent_slower": sum(ratio > 1.1 for ratio in ratios),
        "over_20_percent_slower": sum(ratio > 1.2 for ratio in ratios),
        "over_2x_slower": sum(ratio > 2 for ratio in ratios),
        "worst_relative_regressions": sorted(confirmed, key=lambda row: -row["ratio"])[:5],
        "worst_absolute_regressions": sorted(confirmed, key=lambda row: -row["delta_ms"])[:5],
    }


def benchmark():
    train_queries = load_queries(TRAIN, original=True)
    queries = load_queries(TEST, original=False)
    training_sql = {" ".join(q.sql.split()) for q in train_queries}
    if any(" ".join(q.sql.split()) in training_sql for q in queries):
        raise RuntimeError("Exact normalized training/test SQL overlap")
    policy_data = (ROOT / "policy.json").read_bytes()
    policy = json.loads(policy_data)
    if policy["training_sql_sha256"] != query_digest(train_queries) or len(policy["families"]) != 33:
        raise RuntimeError("The frozen training policy does not match this corpus")
    choices = {
        int(family): _parse_hint(record["chosen_tree"])[0] if record["chosen_tree"] else None
        for family, record in policy["families"].items()
    }
    manifest = {
        "test_count": len(queries),
        "test_sql_sha256": query_digest(queries),
        "policy_sha256": digest(policy_data),
        "rng_seed": SEED,
        "measured_pairs_per_query": 1,
        "timeout_per_request": TEST_TIMEOUT,
        "timed_operation": "Plain SELECT, policy routing/rendering, execute and complete result fetch",
        "timeout_accounting": "Observed time until timeout stays in workload wall totals; no retry",
    }
    manifest_path = ROOT / "workload_manifest.json"
    log = ROOT / "measurements.jsonl"
    if manifest_path.exists():
        if json.loads(manifest_path.read_text()) != manifest:
            raise RuntimeError("Cannot resume a different benchmark")
    elif log.exists():
        raise RuntimeError("Measurements exist without a workload manifest")
    else:
        atomic_json(manifest_path, manifest)
    previous = read_log(log)
    completed = {record["query"]: record for record in previous}
    order = test_order(queries)
    planned = {query.name: arm_order for query, arm_order in order}
    if len(completed) != len(previous) or any(tuple(record["order"]) != planned.get(name) for name, record in completed.items()):
        raise RuntimeError("Existing benchmark log has invalid request keys or order")

    with ExitStack() as stack:
        cursors = {}
        for role in ("default", "explicit", "fallback"):
            conn = stack.enter_context(closing(connect(TEST_TIMEOUT, explicit=role == "explicit")))
            cursors[role] = stack.enter_context(conn.cursor())
        cursors["default"].execute("SELECT version(), current_setting('join_collapse_limit')")
        version, default_collapse = cursors["default"].fetchone()
        for query, two_arms in order:
            if query.name in completed:
                continue
            row = measure_pair(query, two_arms, policy["families"][str(query.family)], choices[query.family], cursors)
            record_line(log, row)
            completed[query.name] = row
            count = len(completed)
            if count % 50 == 0 or count == len(queries):
                block = stats(list(completed.values()))
                tell(f"Benchmark {count}/{len(queries)} pairs, {block['explicit_applied']} explicit, "
                     f"{sum(block['timeouts'].values())} timeouts, {block['result_mismatches']} mismatches")

    rows = list(completed.values())
    atomic_json(ROOT / "results.json", {
        **manifest,
        "server": version,
        "geqo_threshold": 12,
        "join_collapse_limit": {"explicit_join": 1, "postgres_default": int(default_collapse)},
        "summary": stats(rows),
        "excluding_previously_examined_template_28": stats([row for row in rows if row["family"] != 28]),
        "applied_only": stats([row for row in rows if row["explicit_applied"]]),
        "non_null_baseline": stats([row for row in rows if row["baseline_all_null"] is False]),
        "all_null_baseline": stats([row for row in rows if row["baseline_all_null"] is True]),
        "per_template": {str(i).zfill(2): stats([row for row in rows if row["family"] == i]) for i in range(33)},
    })


if __name__ == "__main__":
    if sys.argv[1:] == ["train"]:
        train()
    elif sys.argv[1:] == ["benchmark"]:
        benchmark()
    else:
        raise SystemExit("Usage: full_job.py train|benchmark")
