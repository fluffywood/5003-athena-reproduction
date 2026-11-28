#!/usr/bin/env python3
"""Test whether explicit JOIN syntax can cheaply enforce one frozen IMDb join tree."""

from contextlib import ExitStack, closing
import json
from pathlib import Path
import random
import re
from statistics import median, quantiles
import sys
from time import perf_counter

sys.path.insert(0, "/prior")
from benchmark import connection
from src.Athena.ridge_router import _parse_hint, _read_plan_tree


FROM_WHERE = re.compile(r"\bFROM\b(?P<relations>.*?)\bWHERE\b", re.IGNORECASE | re.DOTALL)
RELATION = re.compile(r"\s*[a-z_]\w*\s+AS\s+([a-z_]\w*)\s*", re.IGNORECASE)
REPEATS = 3
ARMS = ("postgres_default", "leading_geqo20", "explicit_join_geqo12")


def rendering(sql, tree, aliases):
    match = FROM_WHERE.search(sql)
    if match is None:
        raise ValueError("Expected the JOB template's FROM and WHERE clauses")
    relations = {}
    for reference in match["relations"].split(","):
        alias = RELATION.fullmatch(reference)
        if alias is None or alias[1] in relations:
            raise ValueError(f"Not a simple unique table reference: {reference}")
        relations[alias[1]] = reference.strip()
    if relations.keys() != aliases:
        raise ValueError("Explicit tree and query reference different table aliases")

    def render(node):
        if isinstance(node, str):
            return relations[node]
        return "(" + " CROSS JOIN ".join(render(child) for child in node) + ")"

    return sql[:match.start("relations")] + " " + render(tree) + "\n" + sql[match.end("relations"):]


def unordered(node):
    if isinstance(node, str):
        return node
    return tuple(sorted((unordered(child) for child in node), key=repr))


def measure(cursor, name, arm, sql, repeat, tree):
    started = perf_counter()
    cursor.execute("EXPLAIN (ANALYZE, TIMING OFF, SUMMARY, FORMAT JSON) " + sql)
    plan = cursor.fetchone()[0][0]
    wall_ms = (perf_counter() - started) * 1000
    actual = _read_plan_tree(plan)
    return {
        "query": name,
        "arm": arm,
        "repeat": repeat,
        "wall_ms": wall_ms,
        "planning_ms": plan["Planning Time"],
        "execution_ms": plan["Execution Time"],
        "directed_tree_matches": actual == tree,
        "unordered_tree_matches": unordered(actual) == unordered(tree),
    }


def summarize(rows, names):
    medians = {}
    for arm in ARMS:
        medians[arm] = {}
        for name in names:
            values = [row for row in rows if row["query"] == name and row["arm"] == arm]
            if len(values) != REPEATS:
                raise RuntimeError(f"Missing benchmark repeats for {name} in {arm}")
            medians[arm][name] = {
                metric: median(row[metric] for row in values)
                for metric in ("wall_ms", "planning_ms", "execution_ms")
            }
    baseline = medians["postgres_default"]
    return {
        arm: {
            **{metric: sum(row[metric] for row in values.values()) for metric in ("wall_ms", "planning_ms", "execution_ms")},
            "p95_wall_ms": quantiles([row["wall_ms"] for row in values.values()], n=20, method="inclusive")[-1],
            "queries_faster_than_default": sum(row["wall_ms"] < baseline[name]["wall_ms"] for name, row in values.items()),
            "directed_matches": sum(row["directed_tree_matches"] for row in rows if row["arm"] == arm),
            "unordered_matches": sum(row["unordered_tree_matches"] for row in rows if row["arm"] == arm),
        }
        for arm, values in medians.items()
    }


def main():
    prior = json.loads(Path("/prior/results.json").read_text(encoding="utf-8"))["templates"][0]
    hint = prior["policies"]["penalty_guarded"]
    tree, aliases = _parse_hint(hint)
    if sys.argv[1:] == ["--original"]:
        workload = "JOB"
        names = [*prior["training_queries"], prior["validation_query"]]
    elif not sys.argv[1:]:
        workload = "JOB-sample"
        names = prior["test_queries"]
    else:
        raise SystemExit("Usage: compare_explicit_join.py [--original]")
    queries = {
        name: (Path("workloads") / workload / f"{name}.sql").read_text(encoding="utf-8")
        for name in names
    }
    prepared = {
        name: dict(zip(ARMS, (sql, f"/*+ Leading({hint}) */ {sql}", rendering(sql, tree, aliases))))
        for name, sql in queries.items()
    }
    rows = []
    rng = random.Random(3407)
    with ExitStack() as stack:
        cursors = {
            arm: stack.enter_context(stack.enter_context(closing(connection(threshold))).cursor())
            for arm, threshold in zip(ARMS, (12, 20, 12))
        }
        cursors["explicit_join_geqo12"].execute("SET join_collapse_limit = 1")
        for index, (name, sqls) in enumerate(prepared.items(), start=1):
            order = list(ARMS)
            rng.shuffle(order)
            for rep in range(REPEATS):
                for arm in order[rep:] + order[:rep]:
                    rows.append(measure(cursors[arm], name, arm, sqls[arm], rep, tree))
            if index % 5 == 0:
                print(f"Measured {index}/{len(queries)} queries", file=sys.stderr, flush=True)

        result_checks = []
        for name, sqls in prepared.items():
            cursors["postgres_default"].execute(sqls["postgres_default"])
            expected = cursors["postgres_default"].fetchall()
            cursors["explicit_join_geqo12"].execute(sqls["explicit_join_geqo12"])
            observed = cursors["explicit_join_geqo12"].fetchall()
            result_checks.append({
                "query": name,
                "equal": expected == observed,
                "nonempty_min": any(value is not None for row in expected for value in row),
            })
        if not all(check["equal"] for check in result_checks):
            raise RuntimeError("Explicit JOIN rewrite changed one or more query results")

    print(json.dumps({
        "workload": workload,
        "queries": list(queries),
        "frozen_hint": hint,
        "repeats": REPEATS,
        "summary": summarize(rows, queries),
        "result_checks": result_checks,
        "measurements": rows,
    }, indent=2))


if __name__ == "__main__":
    main()
