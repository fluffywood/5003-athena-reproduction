import argparse
from contextlib import ExitStack, closing
import csv
import hashlib
import json
from pathlib import Path
import statistics
import sys
from time import perf_counter

import torch
from psycopg2.errors import QueryCanceled

from reproduce import OUTPUT, UPSTREAM, now, write_json

sys.path[:0] = [str(UPSTREAM), str(UPSTREAM / 'src/Athena')]
from evaluate import connect, execute, fingerprint, TIMEOUT_MS
from src.Athena.athena import Athena
from src.utils.db_utils import DBConn
from src.utils.workload_utils import read_workload

HINTS = Path('/tmp/Athena_join_order_plans.txt')


def explain(cursor, sql, stage, calls):
    started = perf_counter()
    try:
        cursor.execute(f'EXPLAIN (SUMMARY, FORMAT JSON) {sql}')
        value = cursor.fetchone()[0][0]
    except QueryCanceled:
        calls.append({'stage': stage, 'wall_ms': (perf_counter() - started) * 1000, 'status': 'timeout'})
        raise
    calls.append({'stage': stage, 'wall_ms': (perf_counter() - started) * 1000,
                  'db_planning_ms': value['Planning Time'], 'status': 'ok'})
    return value


def online_athena(db, model, index, name, sql, offline_hint, *, max_extra_candidates=None):
    calls = []
    started = perf_counter()
    try:
        with db.cursor() as cur:
            HINTS.unlink(missing_ok=True)
            cur.execute('SET enable_join_order_plans = on')
            cur.execute('SET geqo_threshold = 20')
            try:
                explain(cur, sql, 'enumeration', calls)
                hints = list(set(HINTS.read_text().splitlines(keepends=True)))
                if not hints:
                    raise RuntimeError(f'No connection-order hints for {name}')
                if max_extra_candidates is not None:
                    hints = hints[:max_extra_candidates]
            finally:
                cur.execute('SET enable_join_order_plans = off')
            enumerated = perf_counter()
            cur.execute('SET geqo_threshold = 12')
            plans = [explain(cur, sql, 'default', calls)]
            cur.execute('SET geqo_threshold = 20')
            for hint in hints:
                plans.append(explain(cur, f'/*+ Leading({hint}) */ {sql}', 'hinted', calls))
        planned = perf_counter()
        with torch.inference_mode():
            samples = model.transform(plans)
            trees, _, _ = model._transform_samples(samples)
            chosen = int(model.model(trees.to('cuda')).argmin().item())
        ranked = perf_counter()
        # Keep plan hashing outside the measured interval.
        all_hints = [None, *[hint.strip() for hint in hints]]
        row = execute(db, 'athena', index, name, sql, chosen, all_hints[chosen])
        finished = perf_counter()
        expected = fingerprint(plans[chosen]['Plan'])
        row.update(online_wall_ms=(finished - started) * 1000,
                   enumeration_wall_ms=(enumerated - started) * 1000,
                   materialization_wall_ms=(planned - enumerated) * 1000,
                   ranking_wall_ms=(ranked - planned) * 1000,
                   final_request_stage_wall_ms=(finished - ranked) * 1000,
                   candidate_count=len(plans), calls=calls, candidate_hints=all_hints,
                   expected_fingerprint=expected, offline_hint=offline_hint,
                   same_hint_as_offline=(all_hints[chosen] == offline_hint),
                   plan_matches_candidate=None if row['status'] != 'ok' else row['actual_fingerprint'] == expected)
        return row
    except QueryCanceled:
        return {'index': index, 'name': name, 'arm': 'athena', 'status': 'timeout',
                'timeout_stage': calls[-1]['stage'], 'timeout_ms': TIMEOUT_MS,
                'online_wall_ms': (perf_counter() - started) * 1000, 'calls': calls}


def sum_seconds(rows, key):
    return sum(row.get(key, 0) for row in rows) / 1000


def summarize(destination, rows):
    pg = [pair['postgres'] for pair in rows]
    athena = [pair['athena'] for pair in rows]
    valid = [pair for pair in rows if pair['athena']['status'] == pair['postgres']['status'] == 'ok']
    call_rows = [call for row in athena for call in row['calls']]
    stages = ('enumeration', 'default', 'hinted')
    summary = {'query_count': len(rows), 'completed_pairs': len(valid), 'finished_utc': now(),
               'timeout_ms_per_statement': TIMEOUT_MS, 'repetitions': 1,
               'postgres_online_seconds': sum_seconds(pg, 'online_wall_ms'),
               'athena_online_seconds': sum_seconds(athena, 'online_wall_ms'),
               'postgres_execution_seconds_completed_pairs': sum_seconds([p['postgres'] for p in valid], 'execution_ms'),
               'athena_execution_seconds_completed_pairs': sum_seconds([p['athena'] for p in valid], 'execution_ms'),
               'athena_final_db_planning_seconds': sum_seconds(athena, 'planning_ms'),
               'postgres_db_planning_seconds': sum_seconds(pg, 'planning_ms'),
               'athena_stage_seconds': {key: sum_seconds(athena, key) for key in (
                   'enumeration_wall_ms', 'materialization_wall_ms', 'ranking_wall_ms', 'final_request_stage_wall_ms')},
               'candidate_calls': {stage: {'count': len(calls), 'wall_seconds': sum_seconds(calls, 'wall_ms'),
                                           'db_planning_seconds': sum_seconds(calls, 'db_planning_ms')}
                                   for stage in stages if (calls := [c for c in call_rows if c['stage'] == stage])},
               'timeouts': {arm: [pair[arm]['name'] for pair in rows if pair[arm]['status'] == 'timeout']
                            for arm in ('postgres', 'athena')},
               'plan_mismatches': [row['name'] for row in athena if row.get('plan_matches_candidate') is False],
               'offline_hint_mismatches': [row['name'] for row in athena if row.get('same_hint_as_offline') is False],
               'athena_template_28_online_seconds': sum_seconds([r for r in athena if r['name'].startswith('28_')], 'online_wall_ms')}
    summary['online_speedup'] = summary['postgres_online_seconds'] / summary['athena_online_seconds']
    if valid:
        summary['sql_execution_speedup'] = (summary['postgres_execution_seconds_completed_pairs'] /
                                            summary['athena_execution_seconds_completed_pairs'])
        for arm in ('postgres', 'athena'):
            times = [p[arm]['online_wall_ms'] / 1000 for p in valid]
            summary[f'{arm}_online_p95_seconds_completed_pairs'] = (
                statistics.quantiles(times, n=100, method='inclusive')[94] if len(times) > 1 else times[0])
    fields = ('status', 'online_wall_ms', 'execution_ms', 'planning_ms', 'enumeration_wall_ms',
              'materialization_wall_ms', 'ranking_wall_ms', 'final_request_stage_wall_ms',
              'candidate_count', 'candidate_index', 'plan_matches_candidate', 'same_hint_as_offline')
    with (destination / 'per-query.csv').open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=['name', *[f'{arm}_{key}' for arm in ('postgres', 'athena') for key in fields]])
        writer.writeheader()
        for pair in rows:
            writer.writerow({'name': pair['postgres']['name'], **{
                f'{arm}_{key}': pair[arm].get(key) for arm in ('postgres', 'athena') for key in fields}})
    write_json(destination / 'summary.json', summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--limit', type=int, default=983)
    parser.add_argument('--out', required=True, type=Path)
    args = parser.parse_args()
    if not 1 <= args.limit <= 983:
        parser.error('limit must be between 1 and 983')
    names, statements = read_workload('JOB-sample')
    marker = json.loads((OUTPUT / 'training-complete.json').read_bytes())
    model_path = OUTPUT / marker['checkpoint']
    if hashlib.sha256(model_path.read_bytes()).hexdigest() != marker['checkpoint_sha256']:
        raise RuntimeError('Final weights failed integrity check')
    original = json.loads((OUTPUT / 'results/imdb/JOB-sample/Athena/Athena.json').read_bytes())
    dataset = OUTPUT / 'datasets/imdb/JOB-sample/Athena'
    if names != json.loads((dataset / 'names.json').read_bytes()) or len(names) != len(original):
        raise RuntimeError('Offline model selection is not aligned to the full JOB workload')
    manifest = {'query_count': args.limit, 'source': 'JOB-sample, pinned upstream workload',
                'checkpoint_sha256': marker['checkpoint_sha256'], 'python_hash_seed': '3407',
                'timeout_ms': TIMEOUT_MS, 'started_utc': now()}
    manifest_path = args.out / 'manifest.json'
    if manifest_path.exists():
        saved = json.loads(manifest_path.read_bytes())
        if any(saved[key] != manifest[key] for key in manifest if key != 'started_utc'):
            raise RuntimeError('Saved run manifest does not match current configuration')
    else:
        write_json(manifest_path, manifest)
    with ExitStack() as stack:
        pg = stack.enter_context(closing(connect('baseline')))
        athena_db = stack.enter_context(closing(connect('athena-pg')))
        info_conn = DBConn('imdb')
        info_conn.conn_str = 'dbname=imdb'
        with info_conn as db:
            model = Athena(db.get_db_info().table_map)
        model.load(str(model_path))
        model.model.cuda().eval()
        # Warm up inference with the first query's stored plans before measuring.
        with torch.inference_mode():
            samples = model.transform(json.loads((dataset / 'query_0000.json').read_bytes()))
            trees, _, _ = model._transform_samples(samples)
            model.model(trees.to('cuda')).argmin().item()
        collected = []
        for index, (name, sql) in enumerate(zip(names[:args.limit], statements[:args.limit])):
            audit = json.loads((dataset / 'audit' / f'{index:04d}.json').read_bytes())
            path = args.out / 'records' / f'{index:04d}.json'
            if path.exists():
                pair = json.loads(path.read_bytes())
                if any(row['index'] != index or row['name'] != name for row in pair.values()):
                    raise RuntimeError(f'Unexpected identity in {path}')
            else:
                pair = {}
                arms = ('postgres', 'athena') if index % 2 == 0 else ('athena', 'postgres')
                for arm in arms:
                    if arm == 'postgres':
                        started = perf_counter()
                        row = execute(pg, arm, index, name, sql)
                        row['online_wall_ms'] = (perf_counter() - started) * 1000
                    else:
                        row = online_athena(athena_db, model, index, name, sql, audit['hints'][original[index]])
                    pair[arm] = row
                write_json(path, pair)
            collected.append(pair)
            print(f'{index+1}/{args.limit} {name}: ' + ', '.join(
                f'{arm} {r["status"]} {r["online_wall_ms"]:.1f} ms' for arm, r in pair.items()), flush=True)
        summarize(args.out, collected)


if __name__ == '__main__':
    main()
