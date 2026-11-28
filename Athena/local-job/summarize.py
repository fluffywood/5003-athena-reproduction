from collections import Counter, defaultdict
import json
import math
from pathlib import Path
import statistics
import sys


def main(path):
    raw = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
    config = json.loads(path.with_suffix('.config.json').read_text(encoding='utf-8'))
    records = {(r['name'], r['arm'], r['repeat']): r for r in raw}
    arms = config.get('arms', ('postgres', 'athena'))
    expected = {(name, arm, repeat) for name in config['queries'] for arm in arms for repeat in range(config['repeats'])}
    if set(records) != expected or len(raw) != len(records):
        raise ValueError('The JSONL does not contain exactly the configured query repetitions')
    grouped = defaultdict(list)
    for row in raw:
        grouped[row['arm'], row['name']].append(row)
    query_medians = {key: statistics.median(r['wall_ms'] for r in rows) for key, rows in grouped.items()}
    summary = {'query_count': len(config['queries']), 'repeats': config['repeats'],
               'timeout_ms_per_statement': config['timeout_ms'],
               'timeout_handling': 'Observed capped durations are included in wall-clock aggregates.', 'arms': {}}
    for arm in arms:
        rows = [r for r in raw if r['arm'] == arm]
        durations = sorted(query_medians[arm, name] for name in config['queries'])
        summary['arms'][arm] = {
            'sum_of_query_medians_seconds': sum(durations) / 1000,
            'p95_query_median_seconds': durations[math.ceil(0.95 * len(durations)) - 1] / 1000,
            'observed_total_seconds_all_runs': sum(r['wall_ms'] for r in rows) / 1000,
            'sql_execution_seconds_sum_of_query_medians': sum(
                statistics.median(r['execution_ms'] for r in grouped[arm, name])
                for name in config['queries']
                if all('execution_ms' in r for r in grouped[arm, name])) / 1000,
            'fallback_count': sum(r.get('fallback', False) for r in rows),
            'top2_hint_mismatches': sum(requested != applied for r in rows
                                        for requested, applied in zip(r.get('requested_hints', ()),
                                                                      r.get('applied_hints', ()))),
            'candidate_explain_calls': (sum(r.get('candidate_explain_calls', 0) for r in rows)
                                        if any('candidate_explain_calls' in r for r in rows) else None),
            'timeout_count': sum(r['status'] == 'timeout' for r in rows),
            'timeouts_by_stage': dict(Counter(r['timeout_stage'] for r in rows if r['status'] == 'timeout')),
            'stage_seconds_all_runs': {key: sum(r.get(key, 0) for r in rows) / 1000
                                       for key in ('candidate_planning_ms', 'ranking_ms', 'routing_ms', 'planning_ms', 'execution_ms')},
        }
    if 'postgres' in arms:
        baseline = summary['arms']['postgres']['sum_of_query_medians_seconds']
        for arm in arms:
            if arm == 'postgres':
                continue
            deltas = [query_medians[arm, name] - query_medians['postgres', name] for name in config['queries']]
            total = summary['arms'][arm]['sum_of_query_medians_seconds']
            summary['arms'][arm]['baseline_over_arm_wall_clock'] = baseline / total
            summary['arms'][arm]['slower_queries_vs_postgres'] = sum(delta > 0 for delta in deltas)
            summary['arms'][arm]['over_one_second_slower_vs_postgres'] = sum(delta > 1000 for delta in deltas)
        if 'athena' in arms:
            summary['wall_clock_speedup'] = summary['arms']['athena']['baseline_over_arm_wall_clock']
            summary['athena_slower_query_count'] = summary['arms']['athena']['slower_queries_vs_postgres']
            summary['athena_over_one_second_slower_query_count'] = summary['arms']['athena']['over_one_second_slower_vs_postgres']
    if len(config['queries']) < 983:
        per_query_seconds = sum(item['observed_total_seconds_all_runs'] for item in summary['arms'].values()) / len(config['queries'])
        summary['rough_983_query_extrapolation_hours'] = per_query_seconds * 983 / 3600
    content = json.dumps(summary, indent=2)
    path.with_suffix('.summary.json').write_text(content + '\n', encoding='utf-8')
    print(content)


if __name__ == '__main__':
    main(Path(sys.argv[1]))
