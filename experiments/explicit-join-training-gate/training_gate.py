#!/usr/bin/env python3
"""Fit a per-template JOIN gate on original JOB, then time three JOB-sample arms."""

from collections import Counter, defaultdict
from contextlib import ExitStack, closing
from itertools import permutations
import json
from pathlib import Path
import random
import re
import sys
from time import perf_counter

import psycopg2

sys.path.insert(0, "/full")
from full_job import (
    ARCHIVE, SEED, TEST, TEST_TIMEOUT, TOLERANCE, TRAIN, TRAIN_TIMEOUT,
    _format_tree, _parse_hint, _read_plan_tree, alias_map, archive_shortlist,
    atomic_json, connect, digest, load_queries, p95, query_digest, read_log,
    record_line, remap, rewrite, tell, timed, unordered,
)

ROOT = Path("/experiment")
ARMS = ("postgres_default", "all_explicit", "training_gated")
MIN_GAIN = 0.05
RULE = {
    "validation": "Leave-one-original-JOB-query-out within each template",
    "minimum_validation_total_reduction": MIN_GAIN,
    "maximum_single_validation_slowdown": TOLERANCE,
    "training_measurements_per_query_and_candidate": 1,
    "selection": "Archive shortlist from each fit split only, then lowest measured training regret and wall total",
    "deployment": "Refit the same selector on all original variants after cross-validation",
}
SQL_TOKENS = re.compile(
    r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|--[^\n]*|/\*.*?\*/|[a-z_0-9]+|\S", re.S | re.I
)


def artifact_hash(path):
    return digest(path.read_bytes())


def groups(queries):
    grouped = defaultdict(list)
    for query in queries:
        grouped[query.family].append(query)
    return grouped


def split_candidates(fit, canonical, indices):
    source = fit[0].relations
    mapping = alias_map(source, canonical)
    labels = []
    for record in archive_shortlist(fit, source, indices):
        tree, aliases = _parse_hint(record["tree"])
        if aliases == source.keys():
            labels.append(_format_tree(remap(tree, mapping)))
    return list(dict.fromkeys(labels))


def collect_training(queries, labels, canonical, cursors, family):
    measurements = {}
    trees = {label: _parse_hint(label)[0] for label in labels}
    rng = random.Random(SEED + family)
    for query in queries:
        arms = [None, *labels]
        rng.shuffle(arms)
        observations, rows, expected_trees = {}, {}, {}
        for label in arms:
            if label is None:
                observations[label], rows[label] = timed(cursors["default"], query.sql)
                continue
            started = perf_counter()
            sql, expected = rewrite(query, trees[label], canonical)
            observations[label], rows[label] = timed(cursors["explicit"], sql, started)
            expected_trees[label] = (sql, expected)
        baseline = observations.pop(None)
        for label, metric in observations.items():
            if metric["status"] != "ok":
                continue
            if baseline["status"] != "ok":
                metric["status"] = "baseline_failed"
                continue
            if rows[label] != rows[None]:
                metric["status"] = "result_mismatch"
                continue
            sql, expected = expected_trees[label]
            try:
                cursors["explicit"].execute("EXPLAIN (FORMAT JSON) " + sql)
                plan = cursors["explicit"].fetchone()[0][0]
                matched = unordered(_read_plan_tree(plan)) == unordered(expected)
            except (ValueError, psycopg2.errors.QueryCanceled):
                matched = False
            if not matched:
                metric["status"] = "plan_grouping_mismatch"
        measurements[query.name] = {"baseline": baseline, "candidates": observations}
    return measurements


def select(fit, labels, measurements):
    rows = [measurements[query.name] for query in fit]
    if any(row["baseline"]["status"] != "ok" for row in rows):
        return None
    valid = [label for label in labels if all(row["candidates"][label]["status"] == "ok" for row in rows)]
    # Compare valid candidates to the fastest measured choice on each fitting query.
    fastest = [
        min([row["baseline"]["wall_ms"], *(row["candidates"][label]["wall_ms"] for label in valid)])
        for row in rows
    ]

    def score(label):
        times = [row["candidates"][label]["wall_ms"] for row in rows]
        regret = sum(t - best for t, best in zip(times, fastest) if t > (1 + TOLERANCE) * best)
        return regret, sum(times), label

    return min(valid, key=score, default=None)


def fit_family(family, variants, indices, cursors):
    canonical = variants[0].relations
    splits = {
        query.name: [other for other in variants if other.name != query.name]
        for query in variants
    }
    full_labels = split_candidates(variants, canonical, indices)
    fold_labels = {name: split_candidates(fit, canonical, indices) for name, fit in splits.items()}
    union = sorted(set(full_labels).union(*fold_labels.values()))
    measurements = collect_training(variants, union, canonical, cursors, family)
    final_tree = select(variants, full_labels, measurements)
    validations = []
    for name, fit in splits.items():
        chosen = select(fit, fold_labels[name], measurements)
        row = measurements[name]
        candidate = row["candidates"].get(chosen, {"status": "no_verified_tree"})
        baseline = row["baseline"]
        ratio = candidate["wall_ms"] / baseline["wall_ms"] if candidate["status"] == baseline["status"] == "ok" else None
        validations.append({
            "held_out": name, "fit_queries": [query.name for query in fit], "fold_candidates": fold_labels[name],
            "selected_tree": chosen, "baseline": baseline, "explicit": candidate, "ratio": ratio,
        })
    complete = all(row["ratio"] is not None for row in validations)
    gain = None
    worst = None
    if complete:
        gain = 1 - sum(row["explicit"]["wall_ms"] for row in validations) / sum(
            row["baseline"]["wall_ms"] for row in validations
        )
        worst = max(row["ratio"] for row in validations)

    reasons = []
    if not final_tree:
        reasons.append("no_final_verified_tree")
    if not complete:
        reasons.append("incomplete_holdout_validation")
    else:
        if gain < MIN_GAIN:
            reasons.append("validation_total_gain_below_5_percent")
        if worst > 1 + TOLERANCE:
            reasons.append("validation_query_over_20_percent_slower")
    return {
        "family": family, "canonical_relations": canonical, "final_tree": final_tree,
        "final_shortlist": full_labels, "enabled": not reasons, "reasons": reasons,
        "holdout_total_reduction": gain, "holdout_worst_ratio": worst, "folds": validations,
        "training_measurements": measurements,
    }


def train():
    queries = load_queries(TRAIN, original=True)
    archive_names = ARCHIVE / "names.json"
    names = json.loads(archive_names.read_text())
    indices = {name: idx for idx, name in enumerate(names)}
    if len(indices) != len(queries) or indices.keys() != {query.name for query in queries}:
        raise RuntimeError("The training archive does not match original JOB")
    training_manifest = {
        "rule": RULE, "count": len(queries), "training_sql_sha256": query_digest(queries),
        "training_archive_sha256": digest(archive_names.read_bytes() + b"".join(
            (ARCHIVE / f"query_{idx:04d}.json").read_bytes() for idx in range(len(names))
        )),
        "script_sha256": artifact_hash(Path(__file__)),
        "shared_harness_sha256": artifact_hash(Path("/full/full_job.py")),
    }
    manifest_path = ROOT / "training_manifest.json"
    log = ROOT / "training.jsonl"
    if manifest_path.exists():
        if json.loads(manifest_path.read_text()) != training_manifest:
            raise RuntimeError("Training inputs differ from saved run")
    elif log.exists():
        raise RuntimeError("Training progress exists without its manifest")
    else:
        atomic_json(manifest_path, training_manifest)
    records = read_log(log)
    results = {row["family"]: row for row in records}
    if len(results) != len(records) or not results.keys() <= groups(queries).keys():
        raise RuntimeError("Training progress has invalid template IDs")
    with ExitStack() as stack:
        cursors = {}
        for role in ("default", "explicit"):
            conn = stack.enter_context(closing(connect(TRAIN_TIMEOUT, explicit=role == "explicit")))
            cursors[role] = stack.enter_context(conn.cursor())
        for family, variants in sorted(groups(queries).items()):
            if family in results:
                continue
            result = fit_family(family, variants, indices, cursors)
            record_line(log, result)
            results[family] = result
            tell(f"Training {len(results)}/33, template {family:02}: "
                 f"{'enabled' if result['enabled'] else ', '.join(result['reasons'])}")
    atomic_json(ROOT / "policy.json", {
        **training_manifest,
        "families": {str(key): results[key] for key in sorted(results)},
    })
    tell("Frozen policy enables templates " + ", ".join(f"{key:02}" for key in sorted(results) if results[key]["enabled"]))


def ordered_test(queries):
    rng = random.Random(SEED)
    order = []
    for items in groups(queries).values():
        rng.shuffle(items)
        permutations_for_family = list(permutations(ARMS))
        rng.shuffle(permutations_for_family)
        for idx, query in enumerate(items):
            order.append((query, permutations_for_family[idx % len(permutations_for_family)]))
    rng.shuffle(order)
    return order


def measure_test(query, order, choices, cursors):
    stats, values, applied, fallback = {}, {}, {}, {}
    for arm in order:
        started = perf_counter()
        sql = query.sql
        explicit = False
        reason = None
        if arm != ARMS[0]:
            policy, tree = choices[query.family]
            if arm == ARMS[2] and not policy["enabled"]:
                reason = "gate_disabled"
            elif tree is None:
                reason = "no_final_verified_tree"
            else:
                try:
                    sql, _ = rewrite(query, tree, policy["canonical_relations"])
                    explicit = True
                except (ValueError, KeyError):
                    reason = "unsupported_test_shape"
        applied[arm], fallback[arm] = explicit, reason
        stats[arm], values[arm] = timed(cursors[arm, explicit], sql, started)
    baseline = values[ARMS[0]]
    return {
        "query": query.name, "family": query.family, "order": order, "arms": stats,
        "explicit_applied": applied, "fallback_reason": fallback,
        "matching_results": {
            arm: None if baseline is None or values[arm] is None else baseline == values[arm]
            for arm in ARMS
        },
        "baseline_all_null": bool(baseline) and all(value is None for row in baseline for value in row)
        if baseline is not None else None,
    }


def summarize(records):
    out = {}
    for arm in ARMS:
        times = [row["arms"][arm]["wall_ms"] for row in records]
        paired = []
        for row in records:
            if row["matching_results"][arm] is True:
                baseline = row["arms"][ARMS[0]]["wall_ms"]
                current = row["arms"][arm]["wall_ms"]
                paired.append({"query": row["query"], "baseline_ms": baseline, "wall_ms": current,
                               "ratio": current / baseline, "delta_ms": current - baseline})
        out[arm] = {
            "total_ms": sum(times), "p95_ms": p95(times),
            "queries_faster_than_default": sum(item["ratio"] < 1 for item in paired),
            "over_10_percent_slower": sum(item["ratio"] > 1.1 for item in paired),
            "over_20_percent_slower": sum(item["ratio"] > 1.2 for item in paired),
            "over_2x_slower": sum(item["ratio"] > 2 for item in paired),
            "p95_paired_ratio": p95([item["ratio"] for item in paired]),
            "worst_relative": sorted(paired, key=lambda item: -item["ratio"])[:5],
            "worst_absolute": sorted(paired, key=lambda item: -item["delta_ms"])[:5],
            "successful": sum(row["arms"][arm]["status"] == "ok" for row in records),
            "timeouts": sum(row["arms"][arm]["status"] == "timeout" for row in records),
            "results_verified": len(paired),
            "result_mismatches": sum(row["matching_results"][arm] is False for row in records),
            "explicit_applied": sum(row["explicit_applied"][arm] for row in records),
            "fallback_reasons": dict(Counter(
                row["fallback_reason"][arm] for row in records if row["fallback_reason"][arm]
            )),
        }
    return {"queries": len(records), "arms": out}


def comparable_sql(sql):
    return tuple(
        token if token[0] in "\"'" else token.lower() for token in SQL_TOKENS.findall(sql)
        if not token.startswith(("--", "/*"))
    )


def benchmark():
    policy_path = ROOT / "policy.json"
    policy = json.loads(policy_path.read_text())
    originals = load_queries(TRAIN, original=True)
    if (policy["training_sql_sha256"] != query_digest(originals)
            or policy["script_sha256"] != artifact_hash(Path(__file__))
            or policy["shared_harness_sha256"] != artifact_hash(Path("/full/full_job.py"))
            or policy["rule"] != RULE
            or {int(key) for key in policy["families"]} != groups(originals).keys()):
        raise RuntimeError("The frozen training policy does not match this benchmark")
    queries = load_queries(TEST, original=False)
    known_originals = {(query.family, comparable_sql(query.sql)): query.name for query in originals}
    duplicate_originals = {
        query.name: known_originals[query.family, normalized]
        for query in queries
        if (query.family, normalized := comparable_sql(query.sql)) in known_originals
    }
    choices = {
        int(key): (row, _parse_hint(row["final_tree"])[0] if row["final_tree"] else None)
        for key, row in policy["families"].items()
    }
    manifest = {
        "query_count": len(queries), "test_sql_sha256": query_digest(queries),
        "policy_sha256": artifact_hash(policy_path), "arms": list(ARMS), "seed": SEED,
        "runs_per_query_per_arm": 1, "timeout": TEST_TIMEOUT,
        "timing": "Routing, rewrite (when enabled), plain SELECT, and complete result fetch",
        "timeout_accounting": "Observed elapsed time is included in workload totals; paired ratios require equal successful results",
        "test_queries_matching_original_sql_tokens": duplicate_originals,
    }
    manifest_path = ROOT / "workload_manifest.json"
    log = ROOT / "measurements.jsonl"
    if manifest_path.exists():
        if json.loads(manifest_path.read_text()) != manifest:
            raise RuntimeError("Benchmark progress belongs to a different run")
    elif log.exists():
        raise RuntimeError("Benchmark progress exists without its manifest")
    else:
        atomic_json(manifest_path, manifest)

    schedule = ordered_test(queries)
    existing = read_log(log)
    completed = {row["query"]: row for row in existing}
    plan = {query.name: (query.family, order) for query, order in schedule}
    if len(existing) != len(completed) or any(
        plan.get(row["query"]) != (row["family"], tuple(row["order"])) or set(row["arms"]) != set(ARMS)
        for row in existing
    ):
        raise RuntimeError("Benchmark progress does not match query schedule")
    with ExitStack() as stack:
        cursors = {}
        for arm, explicit in ((ARMS[0], False), (ARMS[1], True), (ARMS[1], False), (ARMS[2], True), (ARMS[2], False)):
            conn = stack.enter_context(closing(connect(TEST_TIMEOUT, explicit=explicit)))
            cursors[arm, explicit] = stack.enter_context(conn.cursor())
        cursors[ARMS[0], False].execute("SELECT version(), current_setting('join_collapse_limit')")
        server, default_collapse = cursors[ARMS[0], False].fetchone()
        for query, order in schedule:
            if query.name in completed:
                continue
            row = measure_test(query, order, choices, cursors)
            record_line(log, row)
            completed[query.name] = row
            if len(completed) % 50 == 0 or len(completed) == len(queries):
                stats = summarize(list(completed.values()))["arms"]
                tell(f"Benchmark {len(completed)}/{len(queries)} triplets, "
                     f"{stats[ARMS[2]]['explicit_applied']} gated explicit, "
                     f"{sum(s['timeouts'] for s in stats.values())} timeouts, "
                     f"{sum(s['result_mismatches'] for s in stats.values())} mismatches")

    rows = list(completed.values())
    atomic_json(ROOT / "results.json", {
        **manifest,
        "server": server, "geqo_threshold": 12,
        "join_collapse_limit": {"explicit": 1, "default": int(default_collapse)},
        "enabled_templates": [f"{key:02}" for key, (row, _) in sorted(choices.items()) if row["enabled"]],
        "summary": summarize(rows),
        "excluding_exact_training_sql_matches": summarize(
            [row for row in rows if row["query"] not in duplicate_originals]
        ),
        "excluding_previously_examined_template_28": summarize([row for row in rows if row["family"] != 28]),
        "non_null_baseline": summarize([row for row in rows if row["baseline_all_null"] is False]),
        "per_template": {f"{key:02}": summarize([row for row in rows if row["family"] == key]) for key in choices},
    })


if __name__ == "__main__":
    if sys.argv[1:] == ["train"]:
        train()
    elif sys.argv[1:] == ["benchmark"]:
        benchmark()
    else:
        raise SystemExit("Usage: training_gate.py train|benchmark")
