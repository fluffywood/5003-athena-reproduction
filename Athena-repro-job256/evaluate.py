import csv
import hashlib
import json
import statistics
from time import perf_counter

import psycopg2
from psycopg2.errors import QueryCanceled

from progress import workload_stats
from reproduce import OUTPUT, now, write_json
from src.utils.workload_utils import read_workload

TIMEOUT_MS = 1_800_000
FIELDS = ('Node Type', 'Alias', 'Relation Name', 'Index Name', 'Join Type',
          'Index Cond', 'Hash Cond', 'Merge Cond', 'Filter', 'Join Filter', 'Sort Key',
          'Parent Relationship', 'Parallel Aware')


def fingerprint(node):
    def structure(plan):
        return [[plan.get(k) for k in FIELDS], [structure(child) for child in plan.get('Plans', [])]]

    return hashlib.sha256(json.dumps(structure(node), separators=(',', ':')).encode()).hexdigest()


def connect(host):
    db = psycopg2.connect(dbname='imdb', host=host, connect_timeout=30)
    db.autocommit = True
    with db.cursor() as cur:
        cur.execute('SET default_transaction_read_only = on')
        cur.execute('SET statement_timeout = %s', (TIMEOUT_MS,))
        cur.execute("""SELECT pg_prewarm(oid) FROM pg_class WHERE
                    relnamespace = 'public'::regnamespace AND relkind IN ('r', 'i')""")
        cur.fetchall()
        if host == 'athena-pg':
            cur.execute('SET enable_join_order_plans = off')
    return db


def execute(db, arm, index, name, sql, candidate_index=0, hint=None, expected=None):
    row = {'index': index, 'name': name, 'arm': arm, 'candidate_index': candidate_index,
           'hint': hint, 'timeout_ms': TIMEOUT_MS, 'started_utc': now()}
    if expected is not None:
        row['expected_fingerprint'] = fingerprint(expected['Plan'])
    with db.cursor() as cur:
        if arm == 'athena':
            cur.execute('SET geqo_threshold = %s', (12 if hint is None else 20,))
        statement = sql if hint is None else f'/*+ Leading({hint}) */ {sql}'
        started = perf_counter()
        try:
            cur.execute(f'EXPLAIN (ANALYZE ON, TIMING OFF, SUMMARY ON, FORMAT JSON) {statement}')
            plan = cur.fetchone()[0][0]
        except QueryCanceled:
            row.update(status='timeout', wall_ms=(perf_counter() - started) * 1000)
        else:
            row.update(status='ok', wall_ms=(perf_counter() - started) * 1000,
                       planning_ms=plan['Planning Time'], execution_ms=plan['Execution Time'],
                       actual_fingerprint=fingerprint(plan['Plan']), explain=plan)
            if expected is not None:
                row['plan_matches_candidate'] = row['actual_fingerprint'] == row['expected_fingerprint']
    return row


def summarize(names, measurements, generation_dir, ranking):
    rows = []
    for index, name in enumerate(names):
        pg, athena = [measurements[index, arm] for arm in ('postgres', 'athena')]
        audit = json.loads((generation_dir / 'audit' / f'{index:04d}.json').read_bytes())
        rank = ranking[index]
        if rank['index'] != index or rank['selected_index'] != athena['candidate_index'] or audit['name'] != name:
            raise RuntimeError(f'Candidate to execution mapping changed for {name}')
        ranking_ms = rank['batch_preparation_ms'] + rank['ranking_ms']
        rows.append({
            'name': name, 'candidate_count': audit['candidate_count'], 'selected_index': athena['candidate_index'],
            'candidate_planning_wall_ms': audit['wall_seconds'] * 1000, 'ranking_batch_preparation_ms': rank['batch_preparation_ms'],
            'ranking_wall_ms': rank['ranking_ms'], 'selected_plan_shape_matches': athena.get('plan_matches_candidate'),
            **{f'{row["arm"]}_{key}': row.get(key) for row in (pg, athena)
               for key in ('status', 'execution_ms', 'planning_ms', 'wall_ms')},
            'athena_sum_of_stages_wall_ms': audit['wall_seconds'] * 1000 + ranking_ms + athena['wall_ms'],
        })

    with (OUTPUT / 'per-query.csv').open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    complete = [r for r in rows if r['postgres_status'] == r['athena_status'] == 'ok']
    total = lambda key, data=rows: sum(r[key] for r in data) / 1000
    timings = {'query_count': len(rows), 'completed_pairs': len(complete), 'timeout_ms_per_query': TIMEOUT_MS,
               'measurement_repetitions': 1, 'athena_plan_shape_mismatches': [r['name'] for r in rows if r['selected_plan_shape_matches'] is False],
               'candidate_total': sum(r['candidate_count'] for r in rows),
               'candidate_median': statistics.median(r['candidate_count'] for r in rows),
               'candidate_planning_wall_seconds': total('candidate_planning_wall_ms'),
               'scoring_batch_preparation_wall_seconds': total('ranking_batch_preparation_ms'),
               'scoring_wall_seconds': total('ranking_wall_ms'),
               'ranking_scope': 'Per-query batch construction plus ranking through selected index readback. The ranking stage log also includes startup and workload-wide feature encoding.',
               'stage_wall_clock_scope': 'Athena sum of separately measured candidate, ranking and execution stages. It is an additive estimate, not an online query wall-clock measurement.'}
    for arm in ('postgres', 'athena'):
        timings[arm] = {'observed_execution_seconds_on_completed_pairs': total(f'{arm}_execution_ms', complete),
                        'final_planning_seconds_on_completed_pairs': total(f'{arm}_planning_ms', complete),
                        'execution_request_wall_seconds_including_timeouts': total(f'{arm}_wall_ms'),
                        'timeouts': [r['name'] for r in rows if r[f'{arm}_status'] == 'timeout']}
    timings['athena']['sum_of_stages_wall_seconds'] = total('athena_sum_of_stages_wall_ms')
    if complete and timings['athena']['observed_execution_seconds_on_completed_pairs'] > 0:
        timings['execution_speedup_on_completed_pairs'] = (
            timings['postgres']['observed_execution_seconds_on_completed_pairs'] /
            timings['athena']['observed_execution_seconds_on_completed_pairs'])
    timings['dataset_collection'] = {workload: workload_stats(workload) for workload in ('JOB', 'JOB-sample')}
    write_json(OUTPUT / 'summary.json', timings)
    print(json.dumps(timings, ensure_ascii=False, indent=2), flush=True)


def main():
    names, statements = read_workload('JOB-sample')
    dataset_dir = OUTPUT / 'datasets/imdb/JOB-sample/Athena'
    dataset_names = json.loads((dataset_dir / 'names.json').read_bytes())
    selections = json.loads((OUTPUT / 'results/imdb/JOB-sample/Athena/Athena.json').read_bytes())
    ranking = json.loads((OUTPUT / 'ranking-per-query.json').read_bytes())
    if names != dataset_names or len(names) != len(selections) or len(names) != len(ranking):
        raise RuntimeError('Candidate, query and ranking lists must have the same order and size')
    raw = OUTPUT / 'execution'
    results = {}
    postgres = connect('baseline')
    athena = connect('athena-pg')
    try:
        for index, (name, sql, selected) in enumerate(zip(names, statements, selections)):
            audit = json.loads((dataset_dir / 'audit' / f'{index:04d}.json').read_bytes())
            candidates = json.loads((dataset_dir / f'query_{index:04d}.json').read_bytes())
            if not 0 <= selected < len(candidates) or len(candidates) != len(audit['hints']):
                raise RuntimeError(f'Invalid candidate selection for {name}')
            arms = [('postgres', postgres), ('athena', athena)]
            if index % 2:
                arms.reverse()
            for arm, db in arms:
                path = raw / arm / f'{index:04d}.json'
                if path.exists():
                    row = json.loads(path.read_bytes())
                    if row['index'] != index or row['name'] != name or row['arm'] != arm or (
                        arm == 'athena' and (row['candidate_index'] != selected or row['hint'] != audit['hints'][selected])
                    ):
                        raise RuntimeError(f'Prior measurement has unexpected identity: {path}')
                elif arm == 'postgres':
                    row = execute(db, arm, index, name, sql)
                    write_json(path, row)
                else:
                    row = execute(db, arm, index, name, sql, selected, audit['hints'][selected], candidates[selected])
                    write_json(path, row)
                results[index, arm] = row
                print(f'{index + 1}/{len(names)} {name} {arm} {row["status"]} {row["wall_ms"]:.1f}ms', flush=True)
    finally:
        athena.close()
        postgres.close()
    summarize(names, results, dataset_dir, ranking)


if __name__ == '__main__':
    main()
