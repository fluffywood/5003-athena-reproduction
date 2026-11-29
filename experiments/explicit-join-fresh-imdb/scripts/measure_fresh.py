#!/usr/bin/env python3
"""Measure a frozen two-arm JOB policy on a separately generated SQL workload."""

import argparse
from collections import Counter
from contextlib import ExitStack, closing
import json
import math
from pathlib import Path
import sys
from time import perf_counter

sys.path.insert(0, "/frozen")
sys.path.insert(0, "/full")
import training_gate
from full_job import (
    FROM_WHERE, LITERAL, RELATION, SEED, TEST, TEST_TIMEOUT, TRAIN, Query, alias_map,
    atomic_json, connect, digest, load_queries, p95, query_digest, read_log,
    record_line, rewrite, tell, timed,
)


ROOT = Path("/experiment")
FROZEN = Path("/frozen")
OLD_HOLDOUT = Path("/old_holdout/holdout.json")
ARMS = ("postgres_default", "training_gated")
BASELINE, GATED = ARMS
FAMILIES = set(range(33))
TARGET_PER_FAMILY = 12


def canonical_case(case, choices):
    name, family, sql = case["query"], case["family"], case["sql"]
    if type(family) is not int or family not in choices or not isinstance(name, str) or not name:
        raise ValueError(f"Invalid test case identifier or family: {name!r}/{family!r}")
    if not isinstance(sql, str) or not sql.strip():
        raise ValueError(f"{name}: SQL is empty")

    masked = LITERAL.sub(lambda match: " " * len(match[0]), sql)
    match = FROM_WHERE.search(masked)
    if match is None:
        raise ValueError(f"{name}: SQL has no supported FROM/WHERE clauses")
    relations = {}
    for reference in match["relations"].split(","):
        relation = RELATION.fullmatch(reference)
        if relation is None or relation[2].lower() in relations:
            raise ValueError(f"{name}: unsupported table reference {reference.strip()!r}")
        relations[relation[2].lower()] = relation[1].lower()
    policy, tree = choices[family]
    try:
        alias_map(policy["canonical_relations"], relations)
        query = Query(name, family, sql, relations, *match.span("relations"))
        if policy["enabled"]:
            rewrite(query, tree, policy["canonical_relations"])
    except (KeyError, ValueError) as error:
        raise ValueError(f"{name}: query aliases do not match frozen template {family:02}") from error
    return query


def load_frozen():
    prior_manifest_bytes = (FROZEN / "workload_manifest.json").read_bytes()
    prior_manifest = json.loads(prior_manifest_bytes)
    policy_bytes = (FROZEN / "policy.json").read_bytes()
    policy_sha = digest(policy_bytes)
    if prior_manifest["policy_sha256"] != policy_sha:
        raise ValueError("Frozen policy does not match the original benchmark manifest")
    policy = json.loads(policy_bytes)
    originals = load_queries(TRAIN, original=True)
    if (
        policy["training_sql_sha256"] != query_digest(originals)
        or policy["script_sha256"] != digest((FROZEN / "training_gate.py").read_bytes())
        or policy["shared_harness_sha256"] != digest(Path("/full/full_job.py").read_bytes())
        or {int(family) for family in policy["families"]} != FAMILIES
    ):
        raise ValueError("Frozen policy input or script provenance does not match")
    choices = {}
    for key, row in sorted(policy["families"].items(), key=lambda item: int(item[0])):
        family = int(key)
        label = row["final_tree"]
        tree, aliases = training_gate._parse_hint(label) if label else (None, None)
        if (row["family"] != family or type(row["enabled"]) is not bool
                or (label and aliases != row["canonical_relations"].keys())
                or (row["enabled"] and tree is None)):
            raise ValueError(f"Inconsistent frozen policy for family {family:02}")
        choices[family] = row, tree
    return policy_sha, digest(prior_manifest_bytes), originals, choices


def load_workload(policy_sha, originals, choices):
    workload_bytes = (ROOT / "workload.json").read_bytes()
    workload = json.loads(workload_bytes)
    if workload["policy_sha256"] != policy_sha:
        raise ValueError("Fresh workload references a different frozen policy")
    if not isinstance(workload["cases"], list) or not workload["cases"]:
        raise ValueError("Fresh workload has no test cases")

    queries = [canonical_case(case, choices) for case in workload["cases"]]
    if len({query.name for query in queries}) != len(queries):
        raise ValueError("Fresh workload has duplicate query IDs")
    previous_sql = {
        training_gate.comparable_sql(query.sql)
        for query in (*originals, *load_queries(TEST, original=False))
    }
    if OLD_HOLDOUT.exists():
        previous_sql.update(
            training_gate.comparable_sql(item["original_sql"])
            for item in json.loads(OLD_HOLDOUT.read_bytes())["items"]
        )
    for query in queries:
        tokens = training_gate.comparable_sql(query.sql)
        if tokens in previous_sql:
            raise ValueError(f"{query.name}: SQL tokens duplicate a training or previously evaluated query")
        previous_sql.add(tokens)
    return queries, digest(workload_bytes)


def measure_pair(query, order, choices, cursors):
    metrics, values = {}, {}
    for arm in order:
        if arm == BASELINE:
            metrics[arm], values[arm] = timed(cursors[arm, False], query.sql)
            metrics[arm]["route_rewrite_ms"] = 0.0
            continue

        started = perf_counter()
        policy, tree = choices[query.family]
        enabled = policy["enabled"]
        sql = rewrite(query, tree, policy["canonical_relations"])[0] if enabled else query.sql
        route_ms = (perf_counter() - started) * 1000
        metrics[arm], values[arm] = timed(cursors[arm, enabled], sql, started)
        metrics[arm]["route_rewrite_ms"] = route_ms

    baseline = values[BASELINE]
    return {
        "query": query.name, "family": query.family, "order": order, "arms": metrics,
        "explicit_applied": {BASELINE: False, GATED: enabled},
        "fallback_reason": {BASELINE: None, GATED: None if enabled else "gate_disabled"},
        "matching_results": {
            arm: None if baseline is None or values[arm] is None else baseline == values[arm]
            for arm in ARMS
        },
        "baseline_all_null": bool(baseline) and all(value is None for row in baseline for value in row)
        if baseline is not None else None,
    }


def check_measurement(row, query, order, enabled):
    if (
        row["query"] != query.name or row["family"] != query.family or tuple(row["order"]) != order
        or row["explicit_applied"] != {BASELINE: False, GATED: enabled}
        or row["fallback_reason"] != {BASELINE: None, GATED: None if enabled else "gate_disabled"}
        or any(set(row[key]) != set(ARMS) for key in ("arms", "matching_results"))
    ):
        raise ValueError(f"{query.name}: saved record does not match the frozen benchmark schedule")
    for arm in ARMS:
        metric = row["arms"][arm]
        elapsed = metric["wall_ms"]
        overhead = metric["route_rewrite_ms"]
        comparable = metric["status"] == row["arms"][BASELINE]["status"] == "ok"
        matches = row["matching_results"][arm]
        if (
            metric["status"] not in {"ok", "timeout"}
            or not math.isfinite(elapsed) or elapsed <= 0
            or not math.isfinite(overhead) or not 0 <= overhead <= elapsed
            or (comparable and type(matches) is not bool)
            or (not comparable and matches is not None)
            or (arm == BASELINE and (overhead != 0 or (comparable and not matches)))
        ):
            raise ValueError(f"{query.name}: invalid saved measurement for {arm}")
    comparable = row["arms"][BASELINE]["status"] == "ok"
    null_marker = row["baseline_all_null"]
    if (comparable and type(null_marker) is not bool) or (not comparable and null_marker is not None):
        raise ValueError(f"{query.name}: invalid saved result marker")


def summarize(records):
    summary = training_gate.summarize(records)
    for arm in ARMS:
        overhead = [row["arms"][arm]["route_rewrite_ms"] for row in records]
        summary["arms"][arm]["route_rewrite_total_ms"] = sum(overhead)
        summary["arms"][arm]["route_rewrite_p95_ms"] = p95(overhead)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Validate frozen inputs without opening the database")
    args = parser.parse_args()
    policy_sha, frozen_manifest_sha, originals, choices = load_frozen()
    queries, workload_sha = load_workload(policy_sha, originals, choices)
    counts = Counter(query.family for query in queries)
    enabled_families = {family for family, (row, _) in choices.items() if row["enabled"]}
    # The shared scheduler and aggregator work with any tuple of arm names.
    # Its three-arm evaluator is not used.
    training_gate.ARMS = ARMS
    schedule = training_gate.ordered_test(sorted(queries, key=lambda query: (query.family, query.name)))
    manifest = {
        "query_count": len(queries), "target_queries_per_family": TARGET_PER_FAMILY,
        "counts_per_template": {f"{family:02}": counts[family] for family in sorted(FAMILIES)},
        "underfilled_templates": {
            f"{family:02}": TARGET_PER_FAMILY - counts[family]
            for family in sorted(FAMILIES) if counts[family] < TARGET_PER_FAMILY
        },
        "represented_templates": len(counts),
        "workload_sha256": workload_sha, "policy_sha256": policy_sha,
        "frozen_benchmark_manifest_sha256": frozen_manifest_sha,
        "measure_script_sha256": digest(Path(__file__).read_bytes()),
        "enabled_templates": [f"{family:02}" for family in sorted(enabled_families)],
        "seed": SEED, "arms": list(ARMS), "runs_per_query_per_arm": 1, "timeout": TEST_TIMEOUT,
        "timing": "Plain SELECT and complete result fetch; gated wall time includes route and rewrite.",
        "timeout_accounting": "Elapsed time through timeout contributes to total and P95. Paired ratios require equal, successful results.",
    }
    if args.check:
        print(json.dumps(manifest, indent=2, ensure_ascii=False))
        return
    tell(f"Frozen workload: {len(queries)} fresh SQL statements across {len(counts)}/33 templates")
    if manifest["underfilled_templates"]:
        tell(f"Generation shortfall relative to {TARGET_PER_FAMILY}/template: {manifest['underfilled_templates']}")

    manifest_path = ROOT / "workload_manifest.json"
    log_path = ROOT / "measurements.jsonl"
    if manifest_path.exists():
        if json.loads(manifest_path.read_bytes()) != manifest:
            raise ValueError("Output directory contains a different benchmark manifest")
    elif log_path.exists():
        raise ValueError("Saved measurements lack their frozen benchmark manifest")
    else:
        atomic_json(manifest_path, manifest)
    rows = read_log(log_path)
    if len(rows) > len(schedule):
        raise ValueError("Saved benchmark contains more records than scheduled pairs")
    for row, (query, order) in zip(rows, schedule):
        check_measurement(row, query, order, query.family in enabled_families)

    with ExitStack() as stack:
        cursors = {}
        for (arm, explicit) in ((BASELINE, False), (GATED, False), (GATED, True)):
            conn = stack.enter_context(closing(connect(TEST_TIMEOUT, explicit=explicit)))
            cursors[arm, explicit] = stack.enter_context(conn.cursor())
        base = cursors[BASELINE, False]
        base.execute("SELECT version(), current_setting('join_collapse_limit')")
        server, default_collapse = base.fetchone()
        for query, order in schedule[len(rows):]:
            row = measure_pair(query, order, choices, cursors)
            check_measurement(row, query, order, query.family in enabled_families)
            record_line(log_path, row)
            rows.append(row)
            if len(rows) % 25 == 0 or len(rows) == len(schedule):
                tell(f"Measured {len(rows)}/{len(schedule)} fresh pairs")

    result = {
        **manifest, "server": server, "geqo_threshold": 12,
        "join_collapse_limit": {"default": int(default_collapse), "explicit": 1},
        "summary": summarize(rows),
        "enabled_only": summarize([row for row in rows if row["family"] in enabled_families]),
        "disabled_only": summarize([row for row in rows if row["family"] not in enabled_families]),
        "non_null_baseline": summarize([row for row in rows if row["baseline_all_null"] is False]),
        "all_null_baseline": summarize([row for row in rows if row["baseline_all_null"] is True]),
        "per_template": {
            f"{family:02}": summarize([row for row in rows if row["family"] == family])
            for family in sorted(FAMILIES)
        },
    }
    atomic_json(ROOT / "results.json", result)
    print(json.dumps(result["summary"], indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
