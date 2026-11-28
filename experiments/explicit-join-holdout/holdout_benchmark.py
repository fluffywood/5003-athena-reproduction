#!/usr/bin/env python3
"""Freeze a nonempty JOB-29b workload, then measure plain SELECT latency on CPU."""

from collections import defaultdict
from contextlib import closing
import hashlib
import json
from pathlib import Path
import random
from statistics import median, quantiles
import sys
from time import perf_counter

import psycopg2

sys.path.insert(0, "/prior")
from compare_explicit_join import connection, rendering, unordered
from src.Athena.ridge_router import _parse_hint, _read_plan_tree


WORKLOAD_FILE = Path("/holdout/holdout.json")
ARMS = ("postgres_default", "explicit_join")
REPEATS = 4
TARGET_PER_BAND = 30
YEAR_BANDS = ((1900, 1989), (1990, 1999))
WITNESSES = """
WITH eligible AS MATERIALIZED (
    SELECT DISTINCT t.id, t.title, t.production_year, md5('holdout-3407/' || t.id::text) AS sampling_key
    FROM complete_cast cc
    JOIN comp_cast_type subject ON subject.id = cc.subject_id
    JOIN comp_cast_type status ON status.id = cc.status_id
    JOIN title t ON t.id = cc.movie_id
    WHERE t.production_year BETWEEN %s AND %s
      AND t.title IS NOT NULL AND t.title <> 'Shrek 2'
      AND subject.kind = 'cast' AND status.kind = 'complete+verified'
    ORDER BY sampling_key, t.id
    LIMIT 6000
), actors AS MATERIALIZED (
    SELECT ci.movie_id, ci.person_id, ci.id, chn.name AS character, left(n.name, 3) AS name_prefix
    FROM eligible t JOIN cast_info ci ON ci.movie_id = t.id
    JOIN name n ON n.id = ci.person_id
    JOIN char_name chn ON chn.id = ci.person_role_id
    JOIN role_type rt ON rt.id = ci.role_id
    WHERE rt.role = 'actress' AND n.gender = 'f'
      AND char_length(n.name) >= 3 AND chn.name IS NOT NULL
      AND ci.note IN ('(voice)', '(voice) (uncredited)', '(voice: English version)')
), people AS MATERIALIZED (
    SELECT DISTINCT person_id FROM actors
), has_alias AS MATERIALIZED (
    SELECT DISTINCT p.person_id FROM people p JOIN aka_name an ON an.person_id = p.person_id
), has_height AS MATERIALIZED (
    SELECT DISTINCT p.person_id
    FROM people p JOIN person_info pi ON pi.person_id = p.person_id
    JOIN info_type it3 ON it3.id = pi.info_type_id
    WHERE it3.info = 'height'
), actor AS (
    SELECT DISTINCT ON (a.movie_id) a.movie_id, a.character, a.name_prefix
    FROM actors a JOIN has_alias USING (person_id) JOIN has_height USING (person_id)
    ORDER BY a.movie_id, a.id
), company AS (
    SELECT DISTINCT ON (mc.movie_id) mc.movie_id, cn.country_code
    FROM eligible t JOIN movie_companies mc ON mc.movie_id = t.id
    JOIN company_name cn ON cn.id = mc.company_id
    WHERE cn.country_code IS NOT NULL AND cn.country_code <> ''
    ORDER BY mc.movie_id, mc.id
), kw AS (
    SELECT DISTINCT ON (mk.movie_id) mk.movie_id, k.keyword
    FROM eligible t JOIN movie_keyword mk ON mk.movie_id = t.id
    JOIN keyword k ON k.id = mk.keyword_id
    WHERE k.keyword IS NOT NULL AND k.keyword <> ''
    ORDER BY mk.movie_id, mk.id
), release AS (
    SELECT DISTINCT ON (mi.movie_id) mi.movie_id, split_part(mi.info, ':', 1) AS release_region,
           substring(split_part(mi.info, ':', 2) FROM '(18[0-9]|19[0-9]|20[0-9])[0-9]') AS release_decade
    FROM eligible t JOIN movie_info mi ON mi.movie_id = t.id
    JOIN info_type it ON it.id = mi.info_type_id
    WHERE it.info = 'release dates'
      AND split_part(mi.info, ':', 1) <> ''
      AND split_part(mi.info, ':', 2) ~ '(18[0-9]|19[0-9]|20[0-9])[0-9]'
    ORDER BY mi.movie_id, mi.id
)
SELECT t.id, t.title, t.production_year,
       actor.character, actor.name_prefix, company.country_code, kw.keyword,
       release.release_region, release.release_decade
FROM eligible t
JOIN actor ON actor.movie_id = t.id
JOIN company ON company.movie_id = t.id
JOIN kw ON kw.movie_id = t.id
JOIN release ON release.movie_id = t.id
ORDER BY t.sampling_key, t.id
"""


def pattern(value):
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def replace_predicates(cursor, template, bindings):
    quote = lambda value: cursor.mogrify("%s", (value,)).decode("utf-8")
    replacements = {
        "chn.name = 'Queen'": "chn.name = " + quote(bindings["character"]),
        "cn.country_code ='[us]'": "cn.country_code = " + quote(bindings["country_code"]),
        "k.keyword = 'computer-animation'": "k.keyword = " + quote(bindings["keyword"]),
        "mi.info LIKE 'USA:%200%'": "mi.info LIKE " + quote(bindings["release_pattern"]),
        "n.name LIKE '%An%'": "n.name LIKE " + quote(bindings["name_pattern"]),
        "t.title = 'Shrek 2'": "t.title = " + quote(bindings["title"]),
        "t.production_year BETWEEN 2000 AND 2005": f"t.production_year BETWEEN {bindings['year_start']} AND {bindings['year_end']}",
    }
    for old, new in replacements.items():
        if template.count(old) != 1:
            raise ValueError(f"Unexpected 29b predicate: {old}")
        template = template.replace(old, new, 1)
    return template


def frozen_tree():
    source = json.loads(Path("/prior/results.json").read_text(encoding="utf-8"))
    return source["templates"][0]["policies"]["penalty_guarded"]


def generate():
    base = Path("workloads/JOB/29b.sql").read_text(encoding="utf-8")
    originals = [*Path("workloads/JOB").glob("29?.sql"), *Path("workloads/JOB-sample").glob("28_*.sql")]
    prior_sql = {" ".join(path.read_text(encoding="utf-8").split()) for path in originals}
    rows, titles, counts = [], set(), {}
    with closing(connection(12)) as conn, conn.cursor() as cursor:
        cursor.execute("SET statement_timeout = '120s'")
        for year_start, year_end in YEAR_BANDS:
            cursor.execute(WITNESSES, (year_start, year_end))
            selected = 0
            for movie_id, title, year, character, prefix, country, keyword, region, decade in cursor.fetchall():
                if title in titles:
                    continue
                bindings = {
                    "title": title, "character": character, "country_code": country, "keyword": keyword,
                    "name_pattern": "%" + pattern(prefix) + "%",
                    "release_pattern": pattern(region) + ":%" + decade + "%",
                    "year_start": year_start, "year_end": year_end,
                }
                sql = replace_predicates(cursor, base, bindings)
                if " ".join(sql.split()) in prior_sql:
                    raise ValueError("A generated query duplicates a previously measured SQL")
                rows.append({
                    "id": f"holdout_{len(rows) + 1:03d}",
                    "witness_movie_id": movie_id,
                    "witness_movie_year": year,
                    "bindings": bindings,
                    "original_sql": sql,
                })
                titles.add(title)
                selected += 1
                if selected == TARGET_PER_BAND:
                    break
            counts[f"{year_start}-{year_end}"] = selected
    print(json.dumps({
        "template": "JOB 29b; corresponding JOB-sample family 28",
        "selection": "One same-join witness per distinct title, fixed hash order, no timing used.",
        "witness_counts_by_band": counts,
        "frozen_join_hint": frozen_tree(),
        "items": rows,
    }, indent=2, ensure_ascii=False))


def execute(cursor, sql):
    started = perf_counter()
    try:
        cursor.execute(sql)
        result = cursor.fetchall()
    except psycopg2.errors.QueryCanceled:
        return None, (perf_counter() - started) * 1000
    return result, (perf_counter() - started) * 1000


def check_pair(first, second, query_id):
    if first is not None and second is not None:
        if first != second:
            raise RuntimeError(f"Query results differ on {query_id}")
        if len(first) != 1 or not all(value is not None for value in first[0]):
            raise RuntimeError(f"Expected three non-NULL aggregates on {query_id}")


def benchmark(cursors, queries):
    ids = list(queries)
    rng = random.Random(3407)
    rng.shuffle(ids)
    first_arms = dict(zip(ids, (ARMS[i % 2] for i in range(len(ids)))))
    note = lambda message: print(message, file=sys.stderr, flush=True)
    for query_id in ids:
        order = ARMS if first_arms[query_id] == ARMS[0] else ARMS[::-1]
        values = {}
        for arm in order:
            values[arm], _ = execute(cursors[arm], queries[query_id][arm])
        if any(value is None for value in values.values()):
            raise RuntimeError(f"A warmup timed out on {query_id}")
        check_pair(*values.values(), query_id)
    note(f"Verified nonempty equivalent results for {len(ids)} queries")

    measurements = []
    for repeat in range(REPEATS):
        rng.shuffle(ids)
        for query_id in ids:
            flip = (first_arms[query_id] != ARMS[0]) ^ bool(repeat in (1, 2))
            order = ARMS[::-1] if flip else ARMS
            values = {}
            for arm in order:
                result, wall_ms = execute(cursors[arm], queries[query_id][arm])
                values[arm] = result
                measurements.append({
                    "id": query_id, "arm": arm, "repeat": repeat + 1, "wall_ms": wall_ms,
                    "status": "timeout" if result is None else "ok",
                })
            check_pair(*values.values(), query_id)
        note(f"Completed paired SELECT round {repeat + 1}/{REPEATS}")
    return measurements


def diagnostic(cursors, queries, tree):
    rows = []
    for query_id, sqls in queries.items():
        for arm in ARMS:
            cursor = cursors[arm]
            cursor.execute("EXPLAIN (SUMMARY ON, FORMAT JSON) " + sqls[arm])
            plan = cursor.fetchone()[0][0]
            actual = _read_plan_tree(plan)
            rows.append({
                "id": query_id, "arm": arm, "planning_ms": plan["Planning Time"],
                "join_grouping_matched": unordered(tree) == unordered(actual),
            })
    return rows


def summarize(measurements):
    successful = defaultdict(list)
    for row in measurements:
        if row["status"] == "ok":
            successful[row["id"], row["arm"]].append(row["wall_ms"])
    pairs = []
    for query_id in sorted({row["id"] for row in measurements}):
        default, explicit = (successful[query_id, arm] for arm in ARMS)
        if len(default) == len(explicit) == REPEATS:
            base, candidate = median(default), median(explicit)
            pairs.append({
                "id": query_id, "postgres_ms": base, "explicit_ms": candidate,
                "delta_ms": candidate - base, "ratio_explicit_to_postgres": candidate / base,
            })
    if len(pairs) < 2:
        raise RuntimeError("Too few complete query pairs to calculate P95")
    baselines = [row["postgres_ms"] for row in pairs]
    candidates = [row["explicit_ms"] for row in pairs]
    return {
        "complete_pairs": len(pairs),
        "timeouts": {arm: sum(row["arm"] == arm and row["status"] == "timeout" for row in measurements) for arm in ARMS},
        "quantile_method": "inclusive linear interpolation across per-query medians",
        "total_postgres_ms": sum(baselines),
        "total_explicit_ms": sum(candidates),
        "p95_postgres_ms": quantiles(baselines, n=20, method="inclusive")[-1],
        "p95_explicit_ms": quantiles(candidates, n=20, method="inclusive")[-1],
        "explicit_faster": sum(row["delta_ms"] < 0 for row in pairs),
        "explicit_slower": sum(row["delta_ms"] > 0 for row in pairs),
        "explicit_over_10_percent_slower": sum(row["ratio_explicit_to_postgres"] > 1.1 for row in pairs),
        "explicit_over_20_percent_slower": sum(row["ratio_explicit_to_postgres"] > 1.2 for row in pairs),
        "worst_absolute_regression": max(pairs, key=lambda row: row["delta_ms"]),
        "worst_relative_regression": max(pairs, key=lambda row: row["ratio_explicit_to_postgres"]),
        "per_query_medians": pairs,
    }


def measure():
    frozen = WORKLOAD_FILE.read_bytes()
    workload = json.loads(frozen)
    hint = frozen_tree()
    if hint != workload["frozen_join_hint"]:
        raise RuntimeError("The frozen join tree changed after workload selection")
    tree, aliases = _parse_hint(hint)
    queries = {
        item["id"]: {
            "postgres_default": item["original_sql"],
            "explicit_join": rendering(item["original_sql"], tree, aliases),
        }
        for item in workload["items"]
    }
    if len(queries) < 30:
        raise RuntimeError("Expected at least 30 distinct, frozen nonempty queries")
    with closing(connection(12)) as default, closing(connection(12)) as explicit:
        with default.cursor() as base, explicit.cursor() as rewrite:
            base.execute("SHOW join_collapse_limit")
            default_collapse = int(base.fetchone()[0])
            base.execute("SELECT version()")
            version = base.fetchone()[0]
            rewrite.execute("SET join_collapse_limit = 1")
            cursors = dict(zip(ARMS, (base, rewrite)))
            rows = benchmark(cursors, queries)
            planning_rows = diagnostic(cursors, queries, tree)
    print(json.dumps({
        "database_version": version,
        "workload_sha256": hashlib.sha256(frozen).hexdigest(),
        "query_count": len(queries),
        "frozen_join_hint": hint,
        "geqo_threshold": 12,
        "join_collapse_limit": {"postgres_default": default_collapse, "explicit_join": 1},
        "timed_operation": "plain SELECT execute and fetchall via persistent sessions; pre-rendered SQL",
        "warmup_pairs": 1,
        "measured_pairs": REPEATS,
        "summary": summarize(rows),
        "measurements": rows,
        "untimed_explain_diagnostics": planning_rows,
    }, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    if sys.argv[1:] == ["generate"]:
        generate()
    elif sys.argv[1:] == ["measure"]:
        measure()
    else:
        raise SystemExit("Usage: holdout_benchmark.py generate|measure")
