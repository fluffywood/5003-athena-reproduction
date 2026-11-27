"""Measure fixed Athena candidate budgets on the same JOB-sample workload."""

import argparse
from contextlib import ExitStack, closing
import csv
import hashlib
import json
import os
from pathlib import Path
from statistics import fsum, median, quantiles
from time import perf_counter

from reproduce import OUTPUT, ROOT, now, write_json

DEFAULT_BUDGETS = {'k5': 5, 'k10': 10, 'k20': 20}
DEFAULT_ARMS = ('postgres', *DEFAULT_BUDGETS)
REFERENCES = ('online', 'online-repeat-2', 'online-repeat-3')
DATASET = OUTPUT / 'datasets/imdb/JOB-sample/Athena'
SMOKE = ('01_0000', '04_0000', '10_0000', '17_0000', '28_0001', '32_0029')
DEFAULT_ORDERS = (DEFAULT_ARMS, ('k5', 'k20', 'postgres', 'k10'),
              ('k10', 'postgres', 'k20', 'k5'), ('k20', 'k10', 'k5', 'postgres'))


def load(path):
    return json.loads(path.read_bytes())


def controls(output, smoke, budgets, orders):
    names = load(DATASET / 'names.json')
    selection = load(OUTPUT / 'results/imdb/JOB-sample/Athena/Athena.json')
    if len(names) != 983 or len(set(names)) != len(names) or len(selection) != len(names):
        raise ValueError('Invalid JOB-sample workload or selection')
    indexes = sorted(names.index(name) for name in SMOKE) if smoke else list(range(len(names)))
    marker = load(OUTPUT / 'training-complete.json')
    model_path = OUTPUT / marker['checkpoint']
    sha = hashlib.sha256(model_path.read_bytes()).hexdigest()
    if sha != marker['checkpoint_sha256']:
        raise ValueError('Checkpoint hash mismatch')
    protocol = dict(query_count=len(indexes), query_indexes=indexes, checkpoint_sha256=sha,
                    budgets=budgets, policy='first K unique Leading hints in original seeded order',
                    python_hash_seed='3407', baseline_rounds=REFERENCES, arm_orders=orders,
                    timeout_ms=1800000)
    protocol = json.loads(json.dumps(protocol))
    for directory in REFERENCES:
        reference = load(ROOT / directory / 'manifest.json')
        for key in ('checkpoint_sha256', 'python_hash_seed', 'timeout_ms'):
            if reference[key] != protocol[key]:
                raise ValueError(f'Reference protocol differs in {directory}: {key}')
        if reference['query_count'] != len(names):
            raise ValueError(f'Reference query count differs in {directory}')
    manifest_path = output / 'manifest.json'
    if manifest_path.is_file():
        manifest = load(manifest_path)
        if any(manifest.get(key) != value for key, value in protocol.items()):
            raise ValueError('Output already belongs to a different benchmark configuration')
    else:
        write_json(manifest_path, dict(protocol, started_utc=now()))
    return names, selection, indexes, model_path


def validate(rows, index, name, audit, selection, budgets):
    if set(rows) != {'postgres', *budgets}:
        raise ValueError(f'Incomplete live arms for {name}')
    full_hints = audit['hints']
    for arm, row in rows.items():
        if (row['index'], row['name']) != (index, name):
            raise ValueError(f'Record identity mismatch for {name}/{arm}')
        if arm == 'postgres' or 'candidate_hints' not in row:
            if arm != 'postgres' and row['status'] != 'timeout':
                raise ValueError(f'Missing candidates for {name}/{arm}')
            continue
        limit = budgets[arm]
        hints = row['candidate_hints']
        if hints != full_hints[:limit + 1] or row['candidate_count'] != len(hints):
            raise ValueError(f'Candidate prefix or count mismatch for {name}/{arm}')
        if [call['stage'] for call in row['calls']] != ['enumeration', 'default'] + ['hinted'] * (len(hints) - 1):
            raise ValueError(f'Unexpected planner calls for {name}/{arm}')
        if row['hint'] != hints[row['candidate_index']]:
            raise ValueError(f'Selected index mismatch for {name}/{arm}')
        if row['status'] == 'ok' and not row['plan_matches_candidate']:
            raise ValueError(f'Executed plan differs from selected candidate for {name}/{arm}')
        if len(full_hints) <= limit + 1 and row['hint'] != full_hints[selection]:
            raise ValueError(f'Uncapped selection differs from full Athena for {name}/{arm}')


def measure(output, names, selection, indexes, model_path, budgets, orders):
    if os.environ.get('PYTHONHASHSEED') != '3407':
        raise ValueError('Start with PYTHONHASHSEED=3407')
    from online_benchmark import (Athena, DBConn, connect, execute, online_athena,
                                  read_workload, torch)

    workload_names, statements = read_workload('JOB-sample')
    if workload_names != names:
        raise ValueError('SQL workload order differs from audited dataset')
    with ExitStack() as stack:
        pg = stack.enter_context(closing(connect('baseline')))
        db = stack.enter_context(closing(connect('athena-pg')))
        info = DBConn('imdb')
        info.conn_str = 'dbname=imdb'
        with info as conn:
            model = Athena(conn.get_db_info().table_map)
        model.load(str(model_path))
        model.model.cuda().eval()
        with torch.inference_mode():
            samples = model.transform(load(DATASET / 'query_0000.json'))
            trees, _, _ = model._transform_samples(samples)
            model.model(trees.to('cuda')).argmin().item()
        for ordinal, index in enumerate(indexes):
            name, sql = names[index], statements[index]
            audit = load(DATASET / 'audit' / f'{index:04d}.json')
            path = output / 'records' / f'{index:04d}.json'
            if path.is_file():
                validate(load(path), index, name, audit, selection[index], budgets)
                continue
            rows = {}
            for arm in orders[ordinal % len(orders)]:
                if arm == 'postgres':
                    start = perf_counter()
                    row = execute(pg, arm, index, name, sql)
                    row['online_wall_ms'] = (perf_counter() - start) * 1000
                else:
                    row = online_athena(db, model, index, name, sql, audit['hints'][selection[index]],
                                        max_extra_candidates=budgets[arm])
                rows[arm] = row
            validate(rows, index, name, audit, selection[index], budgets)
            write_json(path, rows)
            stats = ', '.join(f'{arm} {rows[arm]["status"]} {rows[arm]["online_wall_ms"]:.1f} ms'
                              for arm in ('postgres', *budgets))
            print(f'{ordinal+1}/{len(indexes)} {name}: {stats}', flush=True)


def sum_seconds(rows, key):
    return fsum(row.get(key, 0) for row in rows) / 1000


def totals(rows):
    times = [row['online_wall_ms'] / 1000 for row in rows]
    valid = [row for row in rows if row['status'] == 'ok']
    plans = [row['candidate_count'] for row in rows if 'candidate_count' in row]
    result = {'completed': len(valid), 'online_s': fsum(times),
              'p95_online_s': quantiles(times, n=100, method='inclusive')[94] if len(times) > 1 else times[0],
              'sql_execution_s_successful': sum_seconds(valid, 'execution_ms'),
              'timeouts': [r['name'] for r in rows if r['status'] == 'timeout']}
    if plans:
        result.update(candidates=sum(plans), max_candidates=max(plans),
                      candidate_generation_s=sum_seconds(rows, 'enumeration_wall_ms') +
                      sum_seconds(rows, 'materialization_wall_ms'), ranking_s=sum_seconds(rows, 'ranking_wall_ms'),
                      template_28_candidate_s=sum_seconds([r for r in rows if r['name'].startswith('28_')],
                                                          'enumeration_wall_ms') +
                      sum_seconds([r for r in rows if r['name'].startswith('28_')], 'materialization_wall_ms'))
    return result


def summarize(output, names, selection, indexes, budgets):
    measurements = {arm: [] for arm in ('postgres', *budgets)}
    references = {directory: [] for directory in REFERENCES}
    for index in indexes:
        path = output / 'records' / f'{index:04d}.json'
        if not path.is_file():
            continue
        rows = load(path)
        name = names[index]
        audit = load(DATASET / 'audit' / f'{index:04d}.json')
        validate(rows, index, name, audit, selection[index], budgets)
        for arm in ('postgres', *budgets):
            measurements[arm].append(rows[arm])
        for directory in REFERENCES:
            full = load(ROOT / directory / 'records' / f'{index:04d}.json')['athena']
            if full['name'] != name or full['candidate_hints'] != audit['hints']:
                raise ValueError(f'Full-run alignment failed for {name}/{directory}')
            references[directory].append(full)
    observed = len(measurements['postgres'])
    if not observed:
        print('No completed query groups yet.', flush=True)
        return
    results = {arm: totals(rows) for arm, rows in measurements.items()}
    full_results = {key: totals(rows) for key, rows in references.items()}
    postgres = measurements['postgres']
    first_full = references[REFERENCES[0]]
    for arm in budgets:
        rows = measurements[arm]
        current = results[arm]
        valid = [(p, a) for p, a in zip(postgres, rows) if p['status'] == a['status'] == 'ok']
        current['paired_success_vs_postgres'] = len(valid)
        if valid:
            pg, athena = zip(*valid)
            current['paired_sql_speedup_vs_postgres'] = sum_seconds(pg, 'execution_ms') / sum_seconds(athena, 'execution_ms')
        current['online_speedup_vs_postgres'] = results['postgres']['online_s'] / current['online_s']
        current['online_saving_vs_historical_full_median_pct'] = 100 * (1 - current['online_s'] /
            median(ref['online_s'] for ref in full_results.values()))
        current['candidate_generation_saving_vs_historical_full_median_pct'] = 100 * (1 -
            current.get('candidate_generation_s', 0) /
            median(ref['candidate_generation_s'] for ref in full_results.values()))
        current['online_slower_queries_vs_postgres'] = sum(a['online_wall_ms'] > p['online_wall_ms']
                                                           for p, a in zip(postgres, rows))
        current['different_plan_vs_full'] = sum(a.get('actual_fingerprint') != f['actual_fingerprint']
                                                for a, f in zip(rows, first_full) if a['status'] == 'ok')
        current['paired_success_vs_full'] = sum(a['status'] == 'ok' for a in rows)
        full_pairs = [(a, f) for a, f in zip(rows, first_full) if a['status'] == 'ok']
        if full_pairs:
            a, f = zip(*full_pairs)
            current['paired_sql_overhead_vs_first_full_pct'] = 100 * (sum_seconds(a, 'execution_ms') /
                                                                        sum_seconds(f, 'execution_ms') - 1)
    columns = ('status', 'online_wall_ms', 'execution_ms', 'enumeration_wall_ms', 'materialization_wall_ms',
               'ranking_wall_ms', 'candidate_count', 'actual_fingerprint')
    table = dict(measurements, **{f'full_{key}': rows for key, rows in references.items()})
    with (output / 'per-query.csv').open('w', newline='', encoding='utf-8-sig') as stream:
        writer = csv.writer(stream)
        writer.writerow(['name', *(f'{arm}_{column}' for arm in table for column in columns)])
        for i, row in enumerate(postgres):
            writer.writerow([row['name'], *(rows[i].get(column) for rows in table.values() for column in columns)])
    report = {'status': 'complete' if observed == len(indexes) else 'partial',
              'query_groups': observed, 'expected_groups': len(indexes), 'summarized_utc': now(),
              'measured': results, 'historical_full_athena': full_results,
              'timing_note': 'Online includes timeout wall time. Execution uses successful statements only; paired speedup uses matched successful cases. On planning timeouts the candidate-generation split may be unavailable.'}
    write_json(output / 'summary.json', report)
    print(output / 'summary.json', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--smoke', action='store_true')
    parser.add_argument('--summarize-only', action='store_true')
    parser.add_argument('--budget', type=int, help='Measure a single positive limit on extra candidates')
    args = parser.parse_args()
    if args.budget is not None and args.budget < 1:
        parser.error('--budget must be positive')
    budgets, orders = DEFAULT_BUDGETS, DEFAULT_ORDERS
    if args.budget is not None:
        arm = f'k{args.budget}'
        budgets = {arm: args.budget}
        orders = (('postgres', arm), (arm, 'postgres'))
    names, selection, indexes, model_path = controls(args.out, args.smoke, budgets, orders)
    if not args.summarize_only:
        measure(args.out, names, selection, indexes, model_path, budgets, orders)
    summarize(args.out, names, selection, indexes, budgets)


if __name__ == '__main__':
    main()
