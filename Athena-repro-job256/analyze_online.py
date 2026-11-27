"""Recompute the complete JOB online benchmark from the saved per-query records."""

import argparse
from collections import defaultdict
import csv
import hashlib
import json
from math import fsum, isclose
from pathlib import Path
from statistics import median, quantiles


ROOT = Path(__file__).resolve().parent
RUN = ROOT / 'run'
ONLINE = ROOT / 'online'
DATASET = Path('datasets/imdb/JOB-sample/Athena')
SELECTION = Path('results/imdb/JOB-sample/Athena/Athena.json')
ARMS = ('postgres', 'athena')
STAGES = ('enumeration_wall_ms', 'materialization_wall_ms', 'ranking_wall_ms', 'final_request_stage_wall_ms')


def load(path):
    return json.loads(path.read_bytes())


def check(condition, description):
    if not condition:
        raise ValueError(description)


def seconds(rows, field):
    return fsum(row[field] for row in rows) / 1000


def breakdown(pairs):
    pg, athena = ([pair[arm] for pair in pairs] for arm in ARMS)
    result = {'queries': len(pairs), 'candidates': sum(row['candidate_count'] for row in athena)}
    for key, rows in zip(ARMS, (pg, athena)):
        result[f'{key}_online_s'] = seconds(rows, 'online_wall_ms')
        result[f'{key}_sql_execution_s'] = seconds(rows, 'execution_ms')
        result[f'{key}_final_db_planning_s'] = seconds(rows, 'planning_ms')
    result.update({key.replace('_ms', '_s'): seconds(athena, key) for key in STAGES})
    result['candidate_generation_s'] = result['enumeration_wall_s'] + result['materialization_wall_s']
    result['candidate_plans_db_s'] = seconds(
        [c for row in athena for c in row['calls'] if c['stage'] == 'hinted'], 'db_planning_ms')
    result['online_extra_s'] = result['athena_online_s'] - result['postgres_online_s']
    result['sql_execution_saved_s'] = result['postgres_sql_execution_s'] - result['athena_sql_execution_s']
    for field in ('online_wall_ms', 'execution_ms'):
        result[f'{field}_athena_faster_queries'] = sum(a[field] < p[field] for p, a in zip(pg, athena))
        result[f'{field}_ties'] = sum(a[field] == p[field] for p, a in zip(pg, athena))
    return result


def analyze(directory):
    manifest = load(directory / 'manifest.json')
    summary = load(directory / 'summary.json')
    marker = load(RUN / 'training-complete.json')
    sha256 = hashlib.sha256((RUN / marker['checkpoint']).read_bytes()).hexdigest()
    check(sha256 == marker['checkpoint_sha256'] == manifest['checkpoint_sha256'], 'Weight mismatch')
    names = load(RUN / DATASET / 'names.json')
    selections = load(RUN / SELECTION)
    files = sorted((directory / 'records').glob('*.json'))
    check(len(files) == len(set(names)) == len(names) == len(selections) == manifest['query_count'] == 983,
          'Expected 983 unique JOB-sample queries')
    with (directory / 'per-query.csv').open(encoding='utf-8-sig', newline='') as stream:
        csv_rows = list(csv.DictReader(stream))
    check(len(csv_rows) == 983, 'Expected 983 rows in per-query.csv')
    pairs = []
    templates = defaultdict(list)
    selection_index_changes = 0
    for index, (name, selected, file, csv_row) in enumerate(zip(names, selections, files, csv_rows)):
        pair = load(file)
        check(file.stem == f'{index:04d}' and set(pair) == set(ARMS) and csv_row['name'] == name, name)
        for arm in ARMS:
            row = pair[arm]
            check((row['index'], row['name'], row['arm'], row['status']) == (index, name, arm, 'ok'), name)
            for field, explain_field in [('execution_ms', 'Execution Time'), ('planning_ms', 'Planning Time')]:
                check(row[field] == row['explain'][explain_field] == float(csv_row[f'{arm}_{field}']), name)
            check(row['online_wall_ms'] == float(csv_row[f'{arm}_online_wall_ms']), name)
        row = pair['athena']
        audit = load(RUN / DATASET / 'audit' / f'{index:04d}.json')
        check(audit['name'] == name and row['hint'] == audit['hints'][selected] == row['offline_hint'], name)
        check(row['same_hint_as_offline'] and row['plan_matches_candidate'] and
              row['actual_fingerprint'] == row['expected_fingerprint'], name)
        check(row['hint'] == row['candidate_hints'][row['candidate_index']], name)
        check(row['candidate_count'] == len(row['candidate_hints']) == audit['candidate_count'], name)
        check([call['stage'] for call in row['calls']] ==
              ['enumeration', 'default'] + ['hinted'] * (row['candidate_count'] - 1), name)
        check(all(call['status'] == 'ok' for call in row['calls']), name)
        check(isclose(fsum(row[key] for key in STAGES), row['online_wall_ms'], abs_tol=1e-6), name)
        selection_index_changes += row['candidate_index'] != selected
        pairs.append(pair)
        templates[name.split('_', 1)[0]].append(pair)

    totals = breakdown(pairs)
    check(summary['query_count'] == summary['completed_pairs'] == len(pairs), 'Summary coverage mismatch')
    for arm in ARMS:
        check(isclose(totals[f'{arm}_online_s'], summary[f'{arm}_online_seconds']), arm)
        check(isclose(totals[f'{arm}_sql_execution_s'], summary[f'{arm}_execution_seconds_completed_pairs']), arm)
        for field, label in [('online_wall_ms', 'online'), ('execution_ms', 'sql_execution')]:
            p95 = quantiles([pair[arm][field] / 1000 for pair in pairs], n=100, method='inclusive')[94]
            totals[f'{arm}_{label}_p95_s'] = p95
        check(isclose(totals[f'{arm}_online_p95_s'], summary[f'{arm}_online_p95_seconds_completed_pairs']), arm)
    calls = defaultdict(list)
    for pair in pairs:
        for call in pair['athena']['calls']:
            calls[call['stage']].append(call)
    for stage, stage_calls in calls.items():
        reported = summary['candidate_calls'][stage]
        check(len(stage_calls) == reported['count'] and
              isclose(seconds(stage_calls, 'db_planning_ms'), reported['db_planning_seconds']) and
              isclose(seconds(stage_calls, 'wall_ms'), reported['wall_seconds']), stage)

    archive = ROOT.parent / 'Athena'
    published_records = load(archive / 'records/imdb/JOB-sample/Athena.json')
    published_selection = load(archive / SELECTION)
    check(load(archive / DATASET / 'names.json') == names, 'Published workload order mismatch')
    check(len(published_records) == len(published_selection) == len(names), 'Published archive size mismatch')
    published_times = [row[str(selected)] for row, selected in zip(published_records, published_selection)]
    check(all(len(times) == 1 for times in published_times), 'Unexpected published timing repetitions')
    result = {'checkpoint_sha256': sha256, 'online_selection_index_changes': selection_index_changes,
              'published_selected_execution_s': fsum(times[0] for times in published_times) / 1000,
              'published_athena_archive_default_record_count': sum('0' in row for row in published_records),
              'totals': totals, 'by_template': {key: breakdown(value) for key, value in templates.items()},
              'without_template_28': breakdown([pair for key, group in templates.items() if key != '28' for pair in group]),
              'largest_candidate_generation_queries': [
                  {'name': row['name'], 'candidates': row['candidate_count'],
                   'candidate_generation_s': (row['enumeration_wall_ms'] + row['materialization_wall_ms']) / 1000}
                  for row in sorted((p['athena'] for p in pairs),
                                    key=lambda r: r['enumeration_wall_ms'] + r['materialization_wall_ms'], reverse=True)[:5]]}
    path = directory / 'diagnostics.json'
    path.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    print(path)
    plans = {pair['postgres']['name']: tuple(pair[arm]['actual_fingerprint'] for arm in ARMS) for pair in pairs}
    return manifest, summary, result, plans



def compare(directories):
    measurements = []
    protocol = keys = baseline_plans = None
    for directory in directories:
        manifest, summary, diagnostics, plans = analyze(directory)
        current_protocol = {key: value for key, value in manifest.items() if key != 'started_utc'}
        if protocol is None:
            protocol, keys, baseline_plans = current_protocol, set(plans), plans
        check(protocol == current_protocol and keys == set(plans), f'Run configuration or queries changed: {directory}')
        totals = diagnostics['totals']
        template_28 = diagnostics['by_template']['28']
        measurements.append({'directory': directory.name, 'started_utc': manifest['started_utc'],
                             'finished_utc': summary['finished_utc'], 'completed_pairs': summary['completed_pairs'],
                             'plan_changes_vs_round_1': {arm: sum(plans[name][index] != baseline_plans[name][index]
                                                                  for name in plans)
                                                        for index, arm in enumerate(ARMS)},
                             'metrics': {
                                 'postgres_online_s': totals['postgres_online_s'],
                                 'athena_online_s': totals['athena_online_s'],
                                 'online_slowdown': totals['athena_online_s'] / totals['postgres_online_s'],
                                 'postgres_sql_execution_s': totals['postgres_sql_execution_s'],
                                 'athena_sql_execution_s': totals['athena_sql_execution_s'],
                                 'sql_execution_speedup': totals['postgres_sql_execution_s'] / totals['athena_sql_execution_s'],
                                 'candidate_generation_s': totals['candidate_generation_s'],
                                 'candidate_plans_db_s': totals['candidate_plans_db_s'],
                                 'ranking_wall_s': totals['ranking_wall_s'],
                                 'template_28_candidate_generation_s': template_28['candidate_generation_s'],
                                 'template_28_share_of_candidate_generation': (template_28['candidate_generation_s'] /
                                                                                totals['candidate_generation_s']),
                                 'postgres_online_p95_s': totals['postgres_online_p95_s'],
                                 'athena_online_p95_s': totals['athena_online_p95_s'],
                             }})
    values = {key: [row['metrics'][key] for row in measurements] for key in measurements[0]['metrics']}
    result = {'protocol': protocol, 'round_count': len(measurements), 'rounds': measurements,
              'across_rounds': {key: {'min': min(series), 'median': median(series), 'max': max(series)}
                                for key, series in values.items()}}
    path = directories[0] / 'three-round-summary.json'
    path.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    print(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--compare', action='store_true', help='Compare the original run and both full repetitions')
    args = parser.parse_args()
    if args.compare:
        directories = [ONLINE, ROOT / 'online-repeat-2', ROOT / 'online-repeat-3']
        for directory in directories:
            check((directory / 'summary.json').is_file(), f'Round still missing full results: {directory}')
        compare(directories)
    else:
        analyze(ONLINE)


if __name__ == '__main__':
    main()
