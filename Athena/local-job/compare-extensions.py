import hashlib
import json
from pathlib import Path
import statistics
import sys
from collections import defaultdict


def main(root):
    source_names = ('job-main', 'top2-full', 'bce-full')
    inputs = {name: json.loads((root / f'{name}.summary.json').read_text(encoding='utf-8')) for name in source_names}
    configs = {name: json.loads((root / f'{name}.config.json').read_text(encoding='utf-8')) for name in source_names}
    weighted = configs['job-main']
    for name in source_names[1:]:
        if any(configs[name][key] != weighted[key] for key in ('queries', 'repeats', 'timeout_ms', 'workload', 'prewarm')):
            raise ValueError(f'{name} used an incompatible benchmark configuration')
    if configs['top2-full']['checkpoint_sha256'] != weighted['checkpoint_sha256']:
        raise ValueError('Top-2 did not use the main experiment checkpoint')
    if configs['bce-full']['checkpoint_sha256'] == weighted['checkpoint_sha256']:
        raise ValueError('BCE accidentally used the weighted checkpoint')
    pilot_config = json.loads((root / 'top2-pilot.config.json').read_text(encoding='utf-8'))
    router_hash = hashlib.sha256((root / 'router.json').read_bytes()).hexdigest()
    if pilot_config['router_sha256'] != router_hash or configs['top2-full']['router_sha256'] != router_hash:
        raise ValueError('Top-2 pilot and full measurements must use the same router')
    arms = {arm: metrics for result in inputs.values() for arm, metrics in result['arms'].items()}
    reference = arms['athena']
    times = defaultdict(list)
    execution_times = defaultdict(list)
    for name in source_names:
        with (root / f'{name}.jsonl').open(encoding='utf-8') as source:
            for line in source:
                row = json.loads(line)
                key = row['arm'], row['name']
                times[key].append(row['wall_ms'])
                if 'execution_ms' in row:
                    execution_times[key].append(row['execution_ms'])
    for arm, metrics in arms.items():
        observed = [execution_times[arm, name] for name in weighted['queries']]
        complete = [runs for runs in observed if len(runs) == weighted['repeats']]
        metrics['sql_execution_seconds_sum_of_query_medians'] = sum(
            statistics.median(runs) for runs in complete) / 1000
        metrics['queries_with_all_sql_execution_times'] = len(complete)
    for variant in ('bce', 'fixed-top2', 'learned-top2'):
        metrics = arms[variant]
        for baseline in ('postgres', 'athena'):
            deltas = [statistics.median(times[variant, name]) - statistics.median(times[baseline, name])
                      for name in weighted['queries']]
            metrics[f'slower_queries_vs_{baseline}'] = sum(delta > 0 for delta in deltas)
            metrics[f'over_one_second_slower_vs_{baseline}'] = sum(delta > 1000 for delta in deltas)
        metrics['speedup_vs_full_athena'] = (reference['sum_of_query_medians_seconds'] /
                                              metrics['sum_of_query_medians_seconds'])
        metrics['p95_ratio_vs_full_athena'] = (metrics['p95_query_median_seconds'] /
                                                reference['p95_query_median_seconds'])
    fixed, learned = arms['fixed-top2'], arms['learned-top2']
    learned_vs_fixed = {
        'wall_clock_speedup': (fixed['sum_of_query_medians_seconds'] /
                               learned['sum_of_query_medians_seconds']),
        'p95_ratio': learned['p95_query_median_seconds'] / fixed['p95_query_median_seconds'],
        'learned_faster_queries': sum(
            statistics.median(times['learned-top2', name]) < statistics.median(times['fixed-top2', name])
            for name in weighted['queries']),
    }
    results = {'method': 'Same workload and timing protocol. Main, Top-2 and BCE full measurements are separate runs.',
               'query_count': len(weighted['queries']), 'repeats': weighted['repeats'], 'arms': arms,
               'learned_vs_fixed_top2': learned_vs_fixed,
               'router': json.loads((root / 'router.summary.json').read_text(encoding='utf-8')),
               'interleaved_four_arm_pilot': json.loads((root / 'top2-pilot.summary.json').read_text(encoding='utf-8'))}
    (root / 'extensions.summary.json').write_text(json.dumps(results, indent=2) + '\n', encoding='utf-8')


if __name__ == '__main__':
    main(Path(sys.argv[1]))
