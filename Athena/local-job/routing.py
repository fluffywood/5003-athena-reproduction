"""Build a training-only Leading library and evaluate fixed and learned routing."""
from collections import Counter, defaultdict
from contextlib import closing
from itertools import combinations
from pathlib import Path
import argparse
import json
import math
import re
from time import perf_counter

import numpy as np
from psycopg2.errors import QueryCanceled

from benchmark import connect, explain, fingerprint, read_workload
from src.utils.dataset_utils import read_dataset
from src.utils.plan_utils import JOIN_TYPES, SCAN_TYPES, plan_to_leading_hint


ROUTER_VERSION = 2


def template(name):
    # Original JOB numbers templates 1–33. JOB-sample numbers the same templates 0–32.
    number = int(re.match(r'\d+', name)[0])
    return str(number + ('_' in name))


def walk(node):
    yield node
    for child in node.get('Plans', []):
        yield from walk(child)


def aliases(plan):
    return {n['Alias'] for n in walk(plan['Plan']) if n['Node Type'] in SCAN_TYPES}


def hint_aliases(hint):
    return re.findall(r'\w+', hint)


def usable(hint, plan):
    names = hint_aliases(hint)
    return len(names) == len(aliases(plan)) and set(names) == aliases(plan)


def leading(plan):
    if not any(node['Node Type'] in JOIN_TYPES for node in walk(plan['Plan'])):
        return None
    try:
        hint = plan_to_leading_hint(plan)
    except (IndexError, KeyError, TypeError):
        return None
    return hint if re.fullmatch(r'[\w ()]+', hint) and usable(hint, plan) else None


def build_library():
    names, plan_lists = read_dataset('datasets/imdb/JOB/Athena')
    grouped = defaultdict(list)
    for name, plans in zip(names, plan_lists):
        grouped[template(name)].append((name, plans))
    library = {}
    training = {}
    calibration = {}
    for key, queries in grouped.items():
        training[key] = [name for name, _ in queries[:-1]]
        calibration[key] = queries[-1][0]
        votes = Counter()
        for _, plans in queries[:-1]:
            best_by_hint = {}
            for plan in plans:
                if 'Execution Time' not in plan:
                    continue
                hint = leading(plan)
                if hint:
                    best_by_hint[hint] = min(best_by_hint.get(hint, math.inf), plan['Execution Time'])
            ranked = sorted(best_by_hint, key=lambda hint: (best_by_hint[hint], hint))
            for position, hint in enumerate(ranked[:5]):
                votes[hint] += 5 - position
        library[key] = sorted(votes, key=lambda hint: (-votes[hint], hint))[:5]
    return library, training, calibration


def features(default, hint):
    nodes = list(walk(default['Plan']))
    scan_rows = {n['Alias']: math.log1p(n['Plan Rows']) for n in nodes if n['Node Type'] in SCAN_TYPES}
    join_rows = [math.log1p(n['Plan Rows']) for n in nodes if n['Node Type'] in JOIN_TYPES]
    order = hint_aliases(hint)
    rows = [scan_rows[key] for key in order]
    depths = []
    depth = 0
    for char in re.findall(r'\(|\)|\w+', hint):
        if char == '(':
            depth += 1
        elif char == ')':
            depth -= 1
        else:
            depths.append(depth)
    return [len(rows), min(rows), max(rows), np.mean(rows), np.std(rows),
            rows[0], rows[1], rows[-1], np.mean(rows[:min(3, len(rows))]),
            np.mean(depths), max(depths), np.mean(np.array(rows) * depths),
            float(np.dot(np.array(rows), np.linspace(0, 1, len(rows))) / len(rows)),
            math.log1p(default['Plan']['Total Cost']), max(join_rows, default=0.0)]


def choose(router, key, default, mode):
    hints = [hint for hint in router['library'].get(key, []) if usable(hint, default)]
    if len(hints) < 2:
        return []
    if mode == 'fixed-top2':
        return sorted(hints, key=lambda hint: (router['fixed'][key][hint], hint))[:2]
    x = (np.asarray([features(default, h) for h in hints]) - router['center']) / router['scale']
    return [hints[i] for i in np.argsort(x @ router['weights'], kind='stable')[:2]]


def timed_plan(cursor, sql, hint, timeout_ms):
    start = perf_counter()
    try:
        result = explain(cursor, sql, hint, analyze=True)
        return {'execution_ms': result['Execution Time'], 'status': 'ok',
                'fingerprint': fingerprint(result['Plan']), 'applied_hint': leading(result)}
    except QueryCanceled:
        return {'execution_ms': max(timeout_ms, (perf_counter() - start) * 1000), 'status': 'timeout'}


def local_labels(cursor, sql, hints, timeout_ms):
    default = explain(cursor, sql)
    labels = [{'hint': None, **timed_plan(cursor, sql, None, timeout_ms)}]
    cursor.execute('SET geqo_threshold = 20')
    try:
        for hint in hints:
            if usable(hint, default):
                labels.append({'hint': hint, 'features': features(default, hint),
                               **timed_plan(cursor, sql, hint, timeout_ms)})
    finally:
        cursor.execute('SET geqo_threshold = 12')
    return labels


def collect(path, tasks, library, timeout_ms):
    completed = {}
    if path.exists():
        with path.open('rb+') as source:
            while line := source.readline():
                if not line.endswith(b'\n'):
                    source.seek(-len(line), 1)
                    source.truncate()
                    break
                row = json.loads(line)
                completed[row['name']] = row
    if set(completed) - set(tasks):
        raise ValueError(f'Unexpected queries in {path}')
    with closing(connect('athena-pg', timeout_ms)) as db, db.cursor() as cursor, path.open('a', encoding='utf-8', buffering=1) as output:
        for name, sql in tasks.items():
            if name in completed:
                continue
            row = {'name': name, 'template': template(name),
                   'labels': local_labels(cursor, sql, library.get(template(name), []), timeout_ms)}
            output.write(json.dumps(row) + '\n')
            print(f'library timing {name} {len(row["labels"])} plans', flush=True)
            completed[name] = row
    return completed


def fit_router(library, train_rows):
    examples = []
    fixed = defaultdict(lambda: defaultdict(list))
    pair_features, differences = [], []
    for row in train_rows.values():
        default = max(row['labels'][0]['execution_ms'], 0.001)
        candidate_features, costs = [], []
        for item in row['labels'][1:]:
            cost = math.log(max(item['execution_ms'], 0.001) / default)
            x = np.array(item['features'])
            examples.append(x)
            candidate_features.append(x)
            costs.append(cost)
            fixed[row['template']][item['hint']].append(cost)
        for first, second in combinations(range(len(costs)), 2):
            pair_features.append(candidate_features[first] - candidate_features[second])
            differences.append(costs[first] - costs[second])
    center = np.mean(examples, axis=0)
    scale = np.maximum(np.std(examples, axis=0), 0.01)
    matrix = np.asarray(pair_features) / scale
    weights = np.linalg.solve(matrix.T @ matrix + 10 * np.eye(matrix.shape[1]), matrix.T @ differences)
    fitted_library = {key: [hi for hi in hints if hi in fixed[key]] for key, hints in library.items()}
    return {'library': fitted_library, 'center': center.tolist(), 'scale': scale.tolist(),
            'weights': weights.tolist(), 'fixed': {key: {h: float(np.median(costs))
            for h, costs in ranks.items()} for key, ranks in fixed.items()}}


def label_issues(row):
    labels = row['labels']
    if len(labels) < 3:
        return 'fewer_than_two_hints'
    if any(item['status'] != 'ok' for item in labels):
        return 'timeout'
    if any(item['hint'] != item['applied_hint'] for item in labels[1:]):
        return 'hint_mismatch'
    return None


def regret(rows, router):
    summary = {mode: [] for mode in ('fixed-top2', 'learned-top2')}
    for row in rows.values():
        labels = row['labels']
        if label_issues(row):
            continue
        costs = {item['hint']: item['execution_ms'] for item in labels}
        oracle = max(min(costs.values()), 0.001)
        key = row['template']
        x = (np.asarray([item['features'] for item in labels[1:]]) - router['center']) / router['scale']
        candidates = [item['hint'] for item in labels[1:]]
        fixed = sorted(candidates, key=lambda hint: (router['fixed'][key][hint], hint))[:2]
        learned = [candidates[i] for i in np.argsort(x @ router['weights'], kind='stable')[:2]]
        for mode, selected in zip(summary, (fixed, learned)):
            retained = min(costs[hint] for hint in [None, *selected])
            summary[mode].append((retained - oracle, retained / oracle))
    return {mode: {'queries': len(values), 'missed_oracle': sum(delta > 1e-9 for delta, _ in values),
                   'total_added_execution_ms': sum(max(delta, 0) for delta, _ in values),
                   'median_best_over_oracle': float(np.median([value for _, value in values])) if values else None}
            for mode, values in summary.items()}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--timeout-ms', type=int, default=120000)
    args = parser.parse_args()
    library, split, held = build_library()
    job = dict(zip(*read_workload('JOB')))
    sample = dict(zip(*read_workload('JOB-sample')))
    train = {name: job[name] for names in split.values() for name in names}
    calibration = {name: job[name] for name in held.values()}
    train_rows = collect(args.output_dir / 'router-train.jsonl', train, library, args.timeout_ms)
    router = fit_router(library, train_rows)
    router['version'] = ROUTER_VERSION
    router['training_queries'] = list(train)
    router['calibration_queries'] = list(calibration)
    covered = router['library']
    calibration_rows = collect(args.output_dir / 'router-calibration.jsonl', calibration, covered, args.timeout_ms)
    first_by_template = {}
    for name, sql in sample.items():
        if len(covered.get(template(name), [])) >= 2:
            first_by_template.setdefault(template(name), (name, sql))
    pilot = dict(first_by_template.values())
    pilot_rows = collect(args.output_dir / 'router-pilot-oracle-v2.jsonl', pilot, covered, args.timeout_ms)
    pilot_report = regret(pilot_rows, router)
    exclusions = {split_name: {name: issue for name, row in rows.items() if (issue := label_issues(row))}
                  for split_name, rows in [('calibration', calibration_rows), ('held_out_test_pilot', pilot_rows)]}
    if not pilot_report['fixed-top2']['queries']:
        raise RuntimeError('Top-2 label collection found no JOB-sample queries with two usable hints')
    report = {'router_version': ROUTER_VERSION, 'calibration': regret(calibration_rows, router),
              'held_out_test_pilot': pilot_report,
              'oracle_comparison_exclusions': exclusions,
              'covered_templates': sum(len(hints) >= 2 for hints in covered.values()),
              'train_count': len(train), 'calibration_count': len(calibration), 'pilot_count': len(pilot)}
    for filename, data in [('router.summary.json', report), ('router.json', router)]:
        target = args.output_dir / filename
        pending = target.with_suffix('.new')
        pending.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')
        pending.replace(target)
    print(json.dumps(report, indent=2), flush=True)


if __name__ == '__main__':
    main()
