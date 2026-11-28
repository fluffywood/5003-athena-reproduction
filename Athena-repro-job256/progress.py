from collections import Counter
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent / 'run'


def workload_stats(workload):
    path = ROOT / 'datasets/imdb' / workload / 'Athena' / 'audit'
    records = [json.loads(file.read_bytes()) for file in sorted(path.glob('*.json'))]
    calls = [call for record in records for call in record['calls']]
    counts = Counter((call['call'], call['status']) for call in calls)
    label_calls = sum(count for (kind, _), count in counts.items() if kind == 'get_result')
    canceled_label_calls = counts['get_result', 'QueryCanceled']
    return {
        'finished_queries': len(records),
        'expected_queries': {'JOB': 113, 'JOB-sample': 983}[workload],
        'candidate_plans_including_defaults': sum(row['candidate_count'] for row in records),
        'statements_by_type_and_status': {f'{kind}:{status}': count for (kind, status), count in counts.items()},
        'get_result_calls': label_calls,
        'get_result_cancellations': canceled_label_calls,
        'sum_of_query_wall_seconds': round(sum(row['wall_seconds'] for row in records), 3),
        'sum_of_recorded_db_planning_seconds': round(sum(call['planning_ms'] or 0 for call in calls) / 1000, 3),
        'sum_of_recorded_db_execution_seconds': round(sum(call['execution_ms'] or 0 for call in calls) / 1000, 3),
        'last_finished_query': records[-1]['name'] if records else None,
    }


def main():
    status = ROOT / 'status.json'
    models = ROOT / 'models/athena/JOB/athena/3407-batch256/models'
    data = {
        'status': json.loads(status.read_bytes()) if status.exists() else {'stage': 'preparing'},
        'JOB': workload_stats('JOB'),
        'JOB-sample': workload_stats('JOB-sample'),
        'epoch_checkpoints': len(list(models.glob('*.pt'))),
        'execution_records': {arm: len(list((ROOT / 'execution' / arm).glob('*.json')))
                              for arm in ('postgres', 'athena')},
    }
    print(json.dumps(data, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
