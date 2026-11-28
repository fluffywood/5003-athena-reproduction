import argparse
from contextlib import ExitStack, closing
import hashlib
import json
from pathlib import Path
import random
import re
import sys
from time import perf_counter

import psycopg2
from psycopg2.errors import QueryCanceled
import torch

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / 'src' / 'Athena')]
from athena import Athena
from src.utils.workload_utils import read_workload

HINTS = Path('/tmp/Athena_join_order_plans.txt')
ARMS = ('postgres', 'athena')
PLAN_KEYS = ('Node Type', 'Alias', 'Relation Name', 'Index Name', 'Join Type',
             'Index Cond', 'Hash Cond', 'Merge Cond', 'Filter', 'Join Filter', 'Sort Key',
             'Parent Relationship', 'Parallel Aware')


def fingerprint(node):
    def shape(child):
        return ([child.get(key) for key in PLAN_KEYS], [shape(p) for p in child.get('Plans', [])])
    data = json.dumps(shape(node), separators=(',', ':')).encode()
    return hashlib.sha256(data).hexdigest()


def connect(host, timeout_ms):
    db = psycopg2.connect(host=host, dbname='imdb', user='postgres', connect_timeout=15)
    db.autocommit = True
    with db.cursor() as cursor:
        cursor.execute('SET statement_timeout = %s', (timeout_ms,))
        cursor.execute('SET default_transaction_read_only = on')
    return db


def explain(cursor, sql, leading=None, analyze=False):
    prefix = f'/*+ Leading({leading}) */ ' if leading is not None else ''
    options = 'ANALYZE, TIMING OFF, SUMMARY, FORMAT JSON' if analyze else 'SUMMARY, FORMAT JSON'
    cursor.execute(f'{prefix}EXPLAIN ({options}) {sql}')
    return cursor.fetchone()[0][0]


def join_candidates(cursor, sql, row=None):
    HINTS.unlink(missing_ok=True)
    cursor.execute('SET enable_join_order_plans = on')
    cursor.execute('SET geqo_threshold = 20')
    try:
        explain(cursor, sql)
        hints = list(dict.fromkeys(line.strip() for line in HINTS.read_text().splitlines() if line.strip()))
    finally:
        cursor.execute('SET enable_join_order_plans = off')
        cursor.execute('SET geqo_threshold = 12')
    if not hints or any(not re.fullmatch(r'[\w\s()."]+', hint) for hint in hints):
        raise RuntimeError('Athena_PG returned no usable Leading hints')
    if row is not None:
        row['candidate_explain_calls'] = row.get('candidate_explain_calls', 0) + len(hints) + 2
    candidates = [(None, explain(cursor, sql))]
    seen = {fingerprint(candidates[0][1]['Plan'])}
    cursor.execute('SET geqo_threshold = 20')
    try:
        for hint in hints:
            plan = explain(cursor, sql, hint)
            key = fingerprint(plan['Plan'])
            if key not in seen:
                candidates.append((hint, plan))
                seen.add(key)
    finally:
        cursor.execute('SET geqo_threshold = 12')
    return candidates


def select_model(checkpoint, state_file):
    state = torch.load(state_file, map_location='cpu', weights_only=False)
    model = Athena(state['table_map'])
    model.load(str(checkpoint))
    model.model.eval().cuda()
    return model


def score(model, candidates):
    with torch.inference_mode():
        samples = model.transform([plan for _, plan in candidates])
        trees, _, _ = model._transform_samples(samples)
        return int(model.model(trees.to('cuda')).argmin().item())


def routed_candidates(cursor, sql, name, arm, router, row):
    from routing import choose, leading, template

    default = explain(cursor, sql)
    route_start = perf_counter()
    selected = choose(router, template(name), default, arm)
    row['routing_ms'] = (perf_counter() - route_start) * 1000
    row['fallback'] = not selected
    row['requested_hints'] = selected
    row['applied_hints'] = []
    if not selected:
        row['candidate_explain_calls'] = 1
        return join_candidates(cursor, sql, row)
    candidates = [(None, default)]
    seen = {fingerprint(default['Plan'])}
    cursor.execute('SET geqo_threshold = 20')
    try:
        for hint in selected:
            plan = explain(cursor, sql, hint)
            row['applied_hints'].append(leading(plan))
            key = fingerprint(plan['Plan'])
            if key not in seen:
                candidates.append((hint, plan))
                seen.add(key)
    finally:
        cursor.execute('SET geqo_threshold = 12')
    row['candidate_explain_calls'] = 1 + len(selected)
    if row['requested_hints'] != row['applied_hints']:
        row['fallback'] = True
        return join_candidates(cursor, sql, row)
    return candidates


def measure(cursor, name, sql, arm, model, repetition, router=None):
    row = {'name': name, 'arm': arm, 'repeat': repetition, 'status': 'ok'}
    start = perf_counter()
    stage = 'enumeration'
    try:
        expected = None
        if arm != 'postgres':
            if arm in ('fixed-top2', 'learned-top2'):
                candidates = routed_candidates(cursor, sql, name, arm, router, row)
            else:
                candidates = join_candidates(cursor, sql, row)
            row['candidate_count'] = len(candidates)
            after_planning = perf_counter()
            row['candidate_planning_ms'] = (after_planning - start) * 1000
            stage = 'ranking'
            index = score(model, candidates)
            row['ranking_ms'] = (perf_counter() - after_planning) * 1000
            leading, expected = candidates[index]
            row['selected_index'] = index
            row['leading'] = leading
            row['candidate_fingerprints'] = [fingerprint(plan['Plan']) for _, plan in candidates]
            if leading is not None:
                cursor.execute('SET geqo_threshold = 20')
        else:
            leading = None
        stage = 'execution'
        try:
            plan = explain(cursor, sql, leading, analyze=True)
            finished = perf_counter()
        finally:
            if leading is not None:
                cursor.execute('SET geqo_threshold = 12')
        row['planning_ms'] = plan['Planning Time']
        row['execution_ms'] = plan['Execution Time']
        row['plan_fingerprint'] = fingerprint(plan['Plan'])
        row['plan'] = plan['Plan']
        if expected is not None and row['plan_fingerprint'] != fingerprint(expected['Plan']):
            raise RuntimeError(f'Selected plan changed before execution for {name}')
    except QueryCanceled:
        finished = perf_counter()
        row['status'] = 'timeout'
        row['timeout_stage'] = stage
    row['wall_ms'] = (finished - start) * 1000
    return row


def prewarm(connection):
    with connection.cursor() as cursor:
        cursor.execute("""SELECT pg_prewarm(oid::regclass) FROM pg_class
            WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r','m','i')""")
        cursor.fetchall()


def load_previous(path, manifest):
    config_path = path.with_suffix('.config.json')
    if config_path.is_file() and json.loads(config_path.read_text()) != manifest:
        raise RuntimeError('Benchmark parameters differ from the existing results')
    if not config_path.is_file():
        if path.exists():
            raise RuntimeError('Results exist without a configuration file')
        config_path.write_text(json.dumps(manifest, indent=2) + '\n')
    if not path.is_file():
        return set()
    with path.open('rb+') as output:
        completed = set()
        while line := output.readline():
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                if output.read(1):
                    raise
                output.seek(-len(line), 2)
                output.truncate()
                break
            completed.add((row['name'], row['arm'], row['repeat']))
    return completed


def distributed_sample(queries, size):
    # Spread the pilot across query sizes and templates without using latency labels.
    ordered = sorted(queries, key=lambda item: (len(re.findall(r'\bAS\b', item[1], re.I)), item[0]))
    return [ordered[(2 * i + 1) * len(ordered) // (2 * size)] for i in range(size)]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--checkpoint', type=Path, required=True)
    parser.add_argument('--training-state', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--limit', type=int)
    parser.add_argument('--repeats', type=int, default=3)
    parser.add_argument('--timeout-ms', type=int, default=120000)
    parser.add_argument('--workload', choices=['JOB', 'JOB-sample'], default='JOB-sample')
    parser.add_argument('--query')
    parser.add_argument('--skip-prewarm', action='store_true')
    parser.add_argument('--arms', nargs='+', choices=(*ARMS, 'bce', 'fixed-top2', 'learned-top2'), default=ARMS)
    parser.add_argument('--router', type=Path)
    args = parser.parse_args()
    queries = list(zip(*read_workload(args.workload)))
    if args.query:
        queries = [(name, sql) for name, sql in queries if name == args.query]
    if args.limit is not None:
        if not 0 < args.limit <= len(queries):
            parser.error('limit must be within the workload size')
        queries = distributed_sample(queries, args.limit)
    if not queries or args.repeats < 1 or args.timeout_ms < 1:
        parser.error('nonempty workload and positive repeats and timeout are required')
    manifest = {'checkpoint_sha256': hashlib.sha256(args.checkpoint.read_bytes()).hexdigest(),
                'queries': [name for name, _ in queries], 'repeats': args.repeats,
                'timeout_ms': args.timeout_ms, 'workload': args.workload, 'prewarm': not args.skip_prewarm}
    arms = tuple(args.arms)
    if len(set(arms)) != len(arms):
        parser.error('arms must be unique')
    router = None
    if any(arm.endswith('top2') for arm in arms):
        if args.router is None:
            parser.error('Top-2 arms require --router')
        from routing import ROUTER_VERSION
        router = json.loads(args.router.read_text(encoding='utf-8'))
        if router.get('version') != ROUTER_VERSION:
            parser.error('Top-2 routing must use a library validated against JOB-sample template numbering')
        manifest['router_sha256'] = hashlib.sha256(args.router.read_bytes()).hexdigest()
    if arms != ARMS:
        manifest['arms'] = arms = list(arms)
    completed = load_previous(args.output, manifest)
    model = select_model(args.checkpoint, args.training_state)
    with ExitStack() as stack:
        hosts = dict((arm, 'baseline' if arm == 'postgres' else 'athena-pg') for arm in arms)
        connections = {host: stack.enter_context(closing(connect(host, args.timeout_ms)))
                       for host in dict.fromkeys(hosts.values())}
        if not args.skip_prewarm:
            for connection in connections.values():
                prewarm(connection)
        cursors = {arm: stack.enter_context(connections[host].cursor()) for arm, host in hosts.items()}
        output = stack.enter_context(args.output.open('a', encoding='utf-8', buffering=1))
        for repeat in range(args.repeats):
            order = list(queries)
            random.Random(3407 + repeat).shuffle(order)
            for offset, (name, sql) in enumerate(order):
                ordered_arms = arms if (offset + repeat) % 2 == 0 else arms[::-1]
                for arm in ordered_arms:
                    if (name, arm, repeat) in completed:
                        continue
                    row = measure(cursors[arm], name, sql, arm, model, repeat, router)
                    output.write(json.dumps(row) + '\n')
                    print(f'{name} {arm} repeat={repeat + 1} {row["status"]} {row["wall_ms"]:.2f} ms', flush=True)


if __name__ == '__main__':
    main()
