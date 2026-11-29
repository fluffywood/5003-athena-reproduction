#!/usr/bin/env python3
"""Build a new, IMDb-witnessed JOB workload before collecting any benchmark latencies."""

from collections import defaultdict
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import random
import re
import sys

import psycopg2

sys.path[:0] = ["/frozen", "/full"]
from full_job import FROM_WHERE, LITERAL, TEST, TRAIN, atomic_json, connect, load_queries, tell
from training_gate import comparable_sql
from predicate_slots import parse_slot, split_where
from recovery_values import domain_values
from special_witnesses import witnesses as special_witnesses


EXPERIMENT = Path("/experiment")
FROZEN = Path("/frozen")
PREVIOUS_HOLDOUT = Path("/old_holdout/holdout.json")
SEED = 4832719
PER_TEMPLATE = 12
SOURCE_PREF = (0, 7, 14, 21, 1, 8)
POLICY_DIGEST = "3178af92f5115db406667abbc6964d757c77135e9c5dc9c27f69559f06867793"
# Favor changing typical query parameters while keeping lookup/type/filter literals intact.
FIELD_PRIORITY = (
    "k.keyword", "t.production_year", "t2.production_year", "cn.country_code",
    "cn1.country_code", "n.name", "chn.name", "cn.name", "mc.note", "ci.note",
    "mi.note", "mi.info", "mi_idx.info", "mi_idx2.info",
    "an.name", "n.name_pcode_cf", "pi.note", "lt.link",
)
MIN_COLUMNS = re.compile(r"\bMIN\s*\(\s*([a-z_][\w]*\.[a-z_][\w]*)\s*\)", re.I)
DATE_INFO = re.compile(r"^([^:]+):(.*?)(?:\b)((?:18|19|20)\d)\d(?:\b)")
GOOD_OPS = {"=", ">=", ">", "<=", "<", "BETWEEN", "LIKE", "IN"}


def digest(data):
    return sha256(data).hexdigest()


def frozen_policy():
    manifest = json.loads((FROZEN / "workload_manifest.json").read_bytes())
    raw = (FROZEN / "policy.json").read_bytes()
    if digest(raw) != manifest["policy_sha256"] or digest(raw) != POLICY_DIGEST:
        raise RuntimeError("The frozen policy differs from the previous run")
    policy = json.loads(raw)
    if len(policy["families"]) != 33 or sum(row["enabled"] for row in policy["families"].values()) != 12:
        raise RuntimeError("Unexpected policy coverage")
    return policy


def predicate_key(sql):
    _, clauses = split_where(sql.rstrip().removesuffix(";"))
    tokens = []
    for clause in clauses:
        slot = parse_slot(clause)
        if slot is not None and slot.op == "IN":
            tokens.append((slot.column.lower(), "in", *sorted({repr(value) for value in slot.values})))
        else:
            tokens.append(comparable_sql(clause))
    return tuple(sorted(tokens))


def novel_sql(sql, family, seen_sql, seen_predicates):
    key = comparable_sql(sql)
    predicate = (family, predicate_key(sql))
    return key not in seen_sql and predicate not in seen_predicates


def remember_sql(sql, family, seen_sql, seen_predicates):
    seen_sql.add(comparable_sql(sql))
    seen_predicates.add((family, predicate_key(sql)))


def where_shape(sql):
    prefix, clauses = split_where(sql.rstrip().removesuffix(";"))
    masked = LITERAL.sub(lambda match: " " * len(match[0]), prefix)
    match = FROM_WHERE.search(masked)
    columns = tuple(dict.fromkeys(MIN_COLUMNS.findall(prefix[:match.start()])))
    if not columns:
        raise ValueError("Expected MIN outputs in JOB")
    return prefix, prefix[match.start():match.end("relations")], clauses, columns


def escape_like(value):
    return re.sub(r"([\\%_])", r"\\\1", value)


def like_value(column, old, value):
    if column == "mi.info" and ":" in old:
        match = DATE_INFO.search(value)
        if not match:
            return None
        region, tail, decade = match.groups()
        return escape_like(region) + ":%" + (" " if " " in tail else "") + decade + "%"
    flank_left = old.startswith("%")
    flank_right = old.endswith("%")
    paren = re.search(r"\([^()]+\)", value)
    if "(" in old and paren:
        fragment = paren.group(0)
    elif not flank_right and flank_left:
        fragment = value[-min(len(value), max(3, len(old.strip("%")))):]
    else:
        size = max(3, min(10, len(old.strip("%"))))
        fragment = value[:size]
    if not fragment:
        return None
    return ("%" if flank_left else "") + escape_like(fragment) + ("%" if flank_right else "")


def replacement(slot, value):
    if slot.op == "=":
        return (value,)
    if slot.op == "IN":
        chosen = value if value not in slot.values[:-1] else slot.values[-1]
        return (*slot.values[:-1], chosen)
    if slot.op == "LIKE":
        fragment = like_value(slot.column.lower(), slot.values[0], value)
        return (fragment,) if fragment is not None else None
    if isinstance(value, int):
        if slot.op == "BETWEEN":
            lo, hi = slot.values
            span = hi - lo
            start = min(max(value - span // 2, 1870), 2030 - span)
            return (start, start + span)
        return (value + int(slot.op == "<") - int(slot.op == ">"),)
    return None


def source_slots(clauses):
    choices = []
    for idx, clause in enumerate(clauses):
        slot = parse_slot(clause)
        if slot is None or slot.op not in GOOD_OPS or slot.column.lower() not in FIELD_PRIORITY:
            continue
        if slot.op in {"BETWEEN", "<", "<=", ">", ">="} and not all(isinstance(v, int) for v in slot.values):
            continue
        rank = FIELD_PRIORITY.index(slot.column.lower())
        choices.append((rank, idx, slot))
    return [(idx, slot) for _, idx, slot in sorted(choices, key=lambda item: item[:2])]


def read_witnesses(cursor, from_clause, clauses, columns, chosen):
    selected = tuple(dict.fromkeys(slot.column for _, slot in chosen))
    omitted = {idx for idx, _ in chosen}
    conditions = [c for idx, c in enumerate(clauses) if idx not in omitted]
    conditions.extend(f"{col} IS NOT NULL" for col in selected)
    conditions.append("(" + " OR ".join(f"{col} IS NOT NULL" for col in columns) + ")")
    attrs = ", ".join(selected)
    query = f"SELECT DISTINCT {attrs} {from_clause} WHERE " + " AND ".join(conditions)
    query += f" ORDER BY {attrs} LIMIT 800"
    try:
        cursor.execute(query)
        return [dict(zip(selected, row)) for row in cursor.fetchall()]
    except psycopg2.errors.QueryCanceled:
        return None


def render(query, shape, chosen, witness, quote, method):
    prefix, _, clauses, _ = shape
    edited = list(clauses)
    bounds = []
    for idx, slot in chosen:
        value = witness[slot.column]
        new = replacement(slot, value)
        if new is None:
            return None
        if new != slot.values:
            edited[idx] = slot.render(new, quote)
            bounds.append({"column": slot.column, "operator": slot.op, "old": slot.values, "new": new})
    if not bounds:
        return None
    return {
        "family": query.family, "sql": prefix + " AND ".join(edited) + ";\n",
        "source": query.name, "source_sha256": digest(query.sql.encode()),
        "sampling": method, "bindings": bounds, "witness": witness,
    }


def verify_exists(cursor, shape, case):
    """Check for a joined row contributing a non-null result."""
    _, from_clause, _, columns = shape
    _, clauses = split_where(case["sql"].rstrip().removesuffix(";"))
    ids = [f"{key} = {int(value)}" for key, value in case["witness"].items()
           if re.fullmatch(r"[a-z][a-z0-9]*\.id", key) and isinstance(value, int)]
    criteria = " AND ".join([*clauses, *ids,
                             "(" + " OR ".join(f"{col} IS NOT NULL" for col in columns) + ")"])
    cursor.execute(f"SELECT EXISTS (SELECT 1 {from_clause} WHERE {criteria})")
    return cursor.fetchone()[0]


def fill_family(family, source_queries, cursor, seen_sql, seen_predicates, existing):
    quote = lambda value: cursor.mogrify("%s", (value,)).decode("utf-8")
    records, attempts = list(existing), []
    rng = random.Random(SEED + family)

    def save(case):
        if case is None or not novel_sql(case["sql"], family, seen_sql, seen_predicates):
            return False
        case["query"] = f"{family:02d}_fresh_{len(records) + 1:02d}"
        remember_sql(case["sql"], family, seen_sql, seen_predicates)
        records.append(case)
        return True

    ordered = sorted(source_queries, key=lambda query: query.name)
    by_index = {int(q.name.rsplit("_", 1)[1]): q for q in ordered}
    if family in {23, 28}:
        source = by_index[0]
        shape = where_shape(source.sql)
        try:
            cursor.execute("SET statement_timeout = '120s'")
            correlated = list(special_witnesses(family, cursor))
        except psycopg2.errors.QueryCanceled:
            correlated = []
        finally:
            cursor.execute("SET statement_timeout = '18s'")
        rng.shuffle(correlated)
        special_checks = 0
        for witness in correlated:
            chosen = []
            for idx, clause in enumerate(shape[2]):
                slot = parse_slot(clause)
                if slot is not None and slot.column in witness and slot.op in GOOD_OPS:
                    chosen.append((idx, slot))
            case = render(source, shape, chosen, witness, quote, "same_title_correlated_witness")
            if case is None or not novel_sql(case["sql"], family, seen_sql, seen_predicates):
                continue
            special_checks += 1
            try:
                verified = verify_exists(cursor, shape, case)
            except psycopg2.errors.QueryCanceled:
                verified = False
            if verified:
                save(case)
            if len(records) == PER_TEMPLATE:
                break
        attempts.append({"source": source.name, "correlated_rows": len(correlated),
                         "proposed": special_checks, "accepted": len(records)})

    if len(records) < PER_TEMPLATE:
        source_indices = (1, 2, 17, *SOURCE_PREF) if family == 6 else SOURCE_PREF
        for index in dict.fromkeys(source_indices):
            source = by_index.get(index)
            if source is None:
                continue
            shape = where_shape(source.sql)
            options = source_slots(shape[2])
            if family == 6:
                options.sort(key=lambda item: (item[1].column not in {"an.name", "n.name_pcode_cf"}, item[0]))
            # Try keeping all other predicates first. If support is scarce,
            # jointly replace the two strongest pivots from the same joined row.
            configurations = [[candidate] for candidate in options[:4]]
            if len(options) > 1:
                configurations.append(options[:2])
            for chosen in configurations:
                if len(records) == PER_TEMPLATE:
                    return records, attempts
                values = read_witnesses(cursor, *shape[1:], chosen)
                before = len(records)
                if values:
                    rng.shuffle(values)
                    for witness in values:
                        save(render(source, shape, chosen, witness, quote, "same_join_witness"))
                        if len(records) == PER_TEMPLATE:
                            break
                attempts.append({
                    "source": source.name, "columns": [slot.column for _, slot in chosen],
                    "witness_rows": len(values) if values is not None else None,
                    "timed_out": values is None, "accepted": len(records) - before,
                })
    # Bounded domain recovery is admitted only after verifying actual join membership.
    if len(records) < PER_TEMPLATE:
        for index in (1, 7, 0):
            source = by_index.get(index)
            if source is None:
                continue
            shape = where_shape(source.sql)
            for choice in source_slots(shape[2])[:3]:
                _, slot = choice
                tested, accepted, timeout = 0, 0, 0
                for value in domain_values(cursor, slot.column, shape[1], SEED + family + index)[:24]:
                    case = render(source, shape, [choice], {slot.column: value}, quote, "domain_value_with_join_exists")
                    if case is None or not novel_sql(case["sql"], family, seen_sql, seen_predicates):
                        continue
                    tested += 1
                    try:
                        verified = verify_exists(cursor, shape, case)
                    except psycopg2.errors.QueryCanceled:
                        verified = False
                        timeout += 1
                    if verified and save(case):
                        accepted += 1
                    if len(records) == PER_TEMPLATE or timeout >= 2:
                        break
                attempts.append({"source": source.name, "domain_column": slot.column,
                                 "proposed": tested, "accepted": accepted, "timed_out": timeout})
                if len(records) == PER_TEMPLATE:
                    return records, attempts
    return records, attempts


def generate():
    policy = frozen_policy()
    originals = load_queries(TRAIN, original=True)
    old = load_queries(TEST, original=False)
    old_holdout = json.loads(PREVIOUS_HOLDOUT.read_bytes())["items"]
    seen_sql, seen_predicates = set(), set()
    for query in [*originals, *old]:
        remember_sql(query.sql, query.family, seen_sql, seen_predicates)
    for query in old_holdout:
        remember_sql(query["original_sql"], 28, seen_sql, seen_predicates)
    families = defaultdict(list)
    for query in old:
        families[query.family].append(query)
    output = EXPERIMENT / "workload.json"
    if output.exists():
        raise RuntimeError("A frozen workload already exists")
    provenance = {
        "policy_sha256": POLICY_DIGEST, "generator_seed": SEED, "target_per_template": PER_TEMPLATE,
        "exclude_corpus": {"training_JOB": len(originals), "previous_JOB_sample": len(old),
                           "prior_custom_holdout": len(old_holdout)},
        "novelty": "Reject exact token SQL, and per-family predicate tuples with sorted conjunctions and IN values.",
        "sampling": "Prefer real joined witnesses while retaining unrelated predicates. Verify at least one non-null projected value. Use source SQL shapes only; no prior benchmark timings or fresh benchmark timings are used.",
        "policy_enabled_templates": [f"{int(key):02d}" for key, record in policy["families"].items()
                                     if record["enabled"]],
        "generator_files": {name: digest(Path(__file__).with_name(name).read_bytes()) for name in (
            "generate_fresh.py", "predicate_slots.py", "special_witnesses.py", "recovery_values.py")},
    }
    results, attempts_by_family = [], {}
    progress_path = EXPERIMENT / "generation-progress.json"
    if progress_path.exists():
        previous = json.loads(progress_path.read_bytes())
        if any(previous[key] != value for key, value in provenance.items() if key != "generator_files"):
            raise RuntimeError("Generation input differs from existing progress")
        attempts_by_family = previous["generation_attempts"]
        provenance["preceding_generator_files"] = previous.get("preceding_generator_files", previous["generator_files"])
        for case in previous["cases"]:
            if not novel_sql(case["sql"], case["family"], seen_sql, seen_predicates):
                raise RuntimeError(f"Saved generated query is no longer novel: {case['query']}")
            remember_sql(case["sql"], case["family"], seen_sql, seen_predicates)
            results.append(case)
    with closing(connect("18s")) as conn, conn.cursor() as cursor:
        cursor.execute("SET max_parallel_workers_per_gather = 0")
        for family, candidates in sorted(families.items()):
            existing = [row for row in results if row["family"] == family]
            if len(existing) == PER_TEMPLATE:
                continue
            rows, attempts = fill_family(family, candidates, cursor, seen_sql, seen_predicates, existing)
            results = [row for row in results if row["family"] != family] + rows
            attempts_by_family.setdefault(str(family), []).extend(attempts)
            atomic_json(progress_path, {**provenance, "cases": results, "generation_attempts": attempts_by_family})
            tell(f"Generated family {family:02d}: {len(rows)}/{PER_TEMPLATE} new queries ({len(results)} total)")
    per_family = {family: sum(case["family"] == family for case in results) for family in range(33)}
    if any(count != PER_TEMPLATE for count in per_family.values()):
        raise RuntimeError(f"Incomplete workload: {per_family}")
    atomic_json(output, {**provenance, "case_count": len(results), "case_count_by_family": per_family,
                        "cases": sorted(results, key=lambda row: row["query"]),
                        "generation_attempts": attempts_by_family})
    tell(f"Frozen {len(results)} SQLs across 33 templates. Workload SHA-256: {digest(output.read_bytes())}")


if __name__ == "__main__":
    generate()
