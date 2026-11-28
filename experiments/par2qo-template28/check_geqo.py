"""Check which planner settings honor the frozen template 28 hint."""

from contextlib import closing
import json
from pathlib import Path

from benchmark import connection, join_order_matches, query_text


experiment = json.loads(Path("/experiment/results.json").read_text(encoding="utf-8"))["templates"][0]
hint = experiment["policies"]["penalty_guarded"]
if hint is None:
    raise RuntimeError("The frozen policy does not contain a hint")

rows = []
for threshold in (12, 20):
    with closing(connection(threshold)) as conn, conn.cursor() as cursor:
        for name in (*experiment["training_queries"], experiment["validation_query"]):
            sql = query_text("JOB", name)
            cursor.execute(f"EXPLAIN (SUMMARY, FORMAT JSON) /*+ Leading({hint}) */ {sql}")
            plan = cursor.fetchone()[0][0]
            rows.append({
                "query": name,
                "geqo_threshold": threshold,
                "planning_ms": plan["Planning Time"],
                "hint_matched": join_order_matches(plan, hint),
            })

print(json.dumps(rows, indent=2))
