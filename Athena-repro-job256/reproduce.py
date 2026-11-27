import argparse
import difflib
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
from time import perf_counter
from datetime import datetime, timezone
import traceback

ROOT = Path(__file__).resolve().parent
UPSTREAM = ROOT / 'upstream'
OUTPUT = ROOT / 'run'
PATCHED = OUTPUT / 'instrumented'


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    temporary.replace(path)


def record_query(query_idx, query_name, dataset_path, plans, hints, started, calls):
    path = Path(dataset_path)
    plan_path = path / f'query_{query_idx:04d}.json'
    write_json(plan_path, plans)
    write_json(path / 'audit' / f'{query_idx:04d}.json', {
        'name': query_name, 'index': query_idx, 'wall_seconds': perf_counter() - started,
        'candidate_count': len(plans), 'hints': [None, *[h.strip() for h in hints]],
        'plan_sha256': hashlib.sha256(plan_path.read_bytes()).hexdigest(),
        'calls': calls,
    })


def replace_once(text, original, replacement):
    if text.count(original) != 1:
        raise RuntimeError(f'Pinned source does not contain exactly one {original!r}')
    return text.replace(original, replacement)


def instrument_generator():
    original = (UPSTREAM / 'src/Athena/generate_dataset.py').read_text(encoding='utf-8')
    text = replace_once(original, 'from tqdm import tqdm',
                        'from tqdm import tqdm\nfrom time import perf_counter\nfrom reproduce import record_query')
    text = replace_once(text, '            timeout = 0',
                        '            original_query = query\n            query_started = perf_counter()\n            db.calls = []\n            timeout = 0')
    text = replace_once(text, '            db.get_plan(query,',
                        '            if os.path.exists(Athena_plans_filepath):\n                os.unlink(Athena_plans_filepath)\n            db.get_plan(query,')
    text = replace_once(text, "f'/*+ Leading({join_order_hints[i-1]}) */ {query}'",
                        "f'/*+ Leading({join_order_hints[i-1]}) */ {original_query}'")
    text = replace_once(text, "            with open(query_path, 'w') as f:\n                json.dump(samples, f)",
                        '            record_query(query_idx, name, dataset_path, samples, join_order_hints, query_started, db.calls)')
    path = PATCHED / 'generate_dataset.py'
    path.write_text(text, encoding='utf-8')
    diff = difflib.unified_diff(original.splitlines(keepends=True), text.splitlines(keepends=True),
                                'upstream/src/Athena/generate_dataset.py', 'run/instrumented/generate_dataset.py')
    (PATCHED / 'generate_dataset.diff').write_text(''.join(diff), encoding='utf-8')
    return path


def instrument_ranking():
    original = (UPSTREAM / 'src/Athena/test.py').read_text(encoding='utf-8')
    text = replace_once(original, 'from time import time',
                        'from time import time, perf_counter\nfrom reproduce import OUTPUT, write_json')
    text = replace_once(text, '    overhead = 0',
                        '    overhead = 0\n    ranking_records = []\n    previous = perf_counter()')
    text = replace_once(text, '        start = time()',
                        '        ready = perf_counter()\n        start = time()')
    text = replace_once(text, '    print(overhead)',
                        "        complete = perf_counter()\n"
                        "        ranking_records.append({'index': len(ranking_records), "
                        "'batch_preparation_ms': (ready - previous) * 1000, "
                        "'ranking_ms': (complete - ready) * 1000, 'selected_index': selected[-1]})\n"
                        "        previous = complete\n"
                        "    write_json(OUTPUT / 'ranking-per-query.json', ranking_records)\n"
                        "    print(overhead)")
    path = PATCHED / 'test.py'
    path.write_text(text, encoding='utf-8')
    diff = difflib.unified_diff(original.splitlines(keepends=True), text.splitlines(keepends=True),
                                'upstream/src/Athena/test.py', 'run/instrumented/test.py')
    (PATCHED / 'test.diff').write_text(''.join(diff), encoding='utf-8')
    return path


def run_upstream(argv):
    sys.path[:0] = [str(UPSTREAM), str(UPSTREAM / 'src/Athena')]
    from src.utils.db_utils import DBConn

    original_init = DBConn.__init__

    def init(self, database):
        original_init(self, database)
        self.conn_str = f'dbname={database}'

    def trace(method):
        def call(self, sql, hints=(), **kwargs):
            if not hasattr(self, 'calls'):
                return method(self, sql, hints, **kwargs)
            started = perf_counter()
            result = None
            status = 'ok'
            try:
                result = method(self, sql, hints, **kwargs)
                return result
            except Exception as error:
                status = type(error).__name__
                raise
            finally:
                self.calls.append({
                    'call': method.__name__, 'status': status, 'wall_ms': (perf_counter() - started) * 1000,
                    'settings': hints, 'timeout_ms': kwargs.get('timeout'),
                    'planning_ms': None if result is None else result.get('Planning Time'),
                    'execution_ms': None if result is None else result.get('Execution Time'),
                })
        return call

    DBConn.__init__ = init
    DBConn.get_plan = trace(DBConn.get_plan)
    DBConn.get_result = trace(DBConn.get_result)
    script, *args = argv
    if script == str(UPSTREAM / 'src/Athena/test.py'):
        script = str(instrument_ranking())
    sys.argv = [script, *args]
    if Path(script).name == 'train.py':
        import torch
        try:
            runpy.run_path(script, run_name='__main__')
        finally:
            write_json(OUTPUT / 'training-gpu.json', {
                'gpu': torch.cuda.get_device_name(), 'torch': torch.__version__, 'cuda': torch.version.cuda,
                'peak_allocated_mib': torch.cuda.max_memory_allocated() / 2**20,
                'peak_reserved_mib': torch.cuda.max_memory_reserved() / 2**20,
            })
    else:
        runpy.run_path(script, run_name='__main__')


def verify_sources():
    manifest = json.loads((ROOT / 'upstream-files.json').read_text(encoding='utf-8-sig'))
    for entry in manifest:
        data = (UPSTREAM / entry['path']).read_bytes()
        digest = hashlib.sha1(f'blob {len(data)}\0'.encode() + data).hexdigest()
        if digest != entry['sha']:
            raise RuntimeError(f'Unexpected upstream file hash: {entry["path"]}')
    return len(manifest)


def verify_dataset(workload, verify_hashes=True):
    path = OUTPUT / 'datasets/imdb' / workload / 'Athena'
    sql_names = [p.stem for p in (UPSTREAM / 'workloads' / workload).glob('*.sql')]
    names_file = path / 'names.json'
    if not names_file.exists():
        return 0, len(sql_names)
    names = json.loads(names_file.read_bytes())
    if set(sql_names) != set(names) or len(names) != len(sql_names):
        raise RuntimeError(f'Unexpected workload in {names_file}')
    for idx, name in enumerate(names):
        plan_file = path / f'query_{idx:04d}.json'
        audit_file = path / 'audit' / f'{idx:04d}.json'
        if not plan_file.exists() or not audit_file.exists():
            return idx, len(names)
        if verify_hashes:
            audit = json.loads(audit_file.read_bytes())
            if audit['name'] != name or hashlib.sha256(plan_file.read_bytes()).hexdigest() != audit['plan_sha256']:
                return idx, len(names)
    return len(names), len(names)


def launch_stage(stage, cmd, journal):
    log = OUTPUT / f'{stage}.log'
    started = perf_counter()
    entry = {'stage': stage, 'status': 'running', 'started_utc': now(), 'command': cmd, 'log': log.name}
    journal.append(entry)
    write_json(OUTPUT / 'status.json', entry)
    write_json(OUTPUT / 'timeline.json', journal)
    print(f'{now()} {stage} started', flush=True)
    with log.open('a', encoding='utf-8') as stream:
        stream.write(f'\n{now()} {cmd!r}\n')
        stream.flush()
        code = subprocess.run(cmd, cwd=OUTPUT, stdout=stream, stderr=subprocess.STDOUT).returncode
    entry.update(status='completed' if code == 0 else 'failed', finished_utc=now(),
                 wall_seconds=round(perf_counter() - started, 3), exit_code=code)
    write_json(OUTPUT / 'status.json', entry)
    write_json(OUTPUT / 'timeline.json', journal)
    print(f'{now()} {stage} {entry["status"]}', flush=True)
    if code:
        raise RuntimeError(f'{stage} exited with code {code}. See {log}.')


def orchestrate(until):
    OUTPUT.mkdir(exist_ok=True)
    PATCHED.mkdir(exist_ok=True)
    os.environ.update(PYTHONHASHSEED='3407', CUBLAS_WORKSPACE_CONFIG=':4096:8', PYTHONDONTWRITEBYTECODE='1',
                      PYTHONPATH=os.pathsep.join(map(str, (ROOT, UPSTREAM, UPSTREAM / 'src/Athena'))))
    workloads = OUTPUT / 'workloads'
    shutil.copytree(UPSTREAM / 'workloads', workloads, dirs_exist_ok=True)
    valset = OUTPUT / 'datasets/imdb/JOB/empty.json'
    valset.parent.mkdir(parents=True, exist_ok=True)
    valset.write_bytes((UPSTREAM / 'datasets/imdb/JOB/empty.json').read_bytes())
    imported_hashes = verify_sources()
    generator = instrument_generator()
    timeline = OUTPUT / 'timeline.json'
    journal = json.loads(timeline.read_bytes()) if timeline.exists() else []
    command = [sys.executable, '-u', str(Path(__file__).resolve())]
    if not (OUTPUT / 'environment.json').exists():
        launch_stage('preflight', [*command, '--environment'], journal)
    for workload, stage in [('JOB', 'training-candidates'), ('JOB-sample', 'test-candidates')]:
        begin, total = verify_dataset(workload)
        if begin < total:
            args = [*command, '--upstream', str(generator), '--database', 'imdb', '--workload', workload,
                    '--query_begin', str(begin)]
            if workload == 'JOB-sample':
                args.append('--generate_candidate_plans')
            launch_stage(stage, args, journal)
            if verify_dataset(workload)[0] != total:
                raise RuntimeError(f'{stage} exited without a complete dataset')
        if until == stage:
            return
    model_dir = 'models/athena/JOB/athena/3407-batch256'
    checkpoint = f'{model_dir}/models/199.pt'
    training_marker = OUTPUT / 'training-complete.json'
    if not training_marker.exists():
        model_path = OUTPUT / model_dir
        if model_path.exists():
            archived = model_path.with_name(f'{model_path.name}-partial-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}')
            model_path.rename(archived)
        launch_stage('training', [*command, '--upstream', str(UPSTREAM / 'src/Athena/train.py'),
            '--dataset', 'imdb/JOB/Athena', '--test', 'imdb/JOB-sample/Athena', '--valset=empty.json',
            '--seed', '3407', '--epoch', '200', '--batch_size', '256', '--lr=1e-5',
            '--alpha', '1', '--gamma', '0.9', '--cuda', '0', '--logdir', model_dir], journal)
        final = OUTPUT / checkpoint
        if not final.is_file():
            raise RuntimeError('Missing final training checkpoint')
        write_json(training_marker, {'utc': now(), 'checkpoint': checkpoint,
                                     'checkpoint_sha256': hashlib.sha256(final.read_bytes()).hexdigest()})
    if until == 'training':
        return
    selection = OUTPUT / 'results/imdb/JOB-sample/Athena/Athena.json'
    if not selection.exists():
        launch_stage('author-ranking', [*command, '--upstream', str(UPSTREAM / 'src/Athena/test.py'),
            '--dataset', 'imdb/JOB-sample/Athena', '--model', checkpoint], journal)
    launch_stage('execution-and-summary', [sys.executable, '-u', str(ROOT / 'evaluate.py')], journal)
    write_json(OUTPUT / 'status.json', {'stage': 'complete', 'status': 'completed', 'finished_utc': now(),
                                        'verified_author_files': imported_hashes})


def environment():
    import psycopg2
    import torch
    metadata = {'created_utc': now(), 'python': sys.version, 'torch': torch.__version__,
                'cuda': torch.version.cuda, 'gpu': torch.cuda.get_device_name(),
                'gpu_total_mib': torch.cuda.get_device_properties(0).total_memory / 2**20, 'databases': {}}
    for host in ('athena-pg', 'baseline'):
        with psycopg2.connect(dbname='imdb', host=host) as db, db.cursor() as cur:
            cur.execute("""SELECT version(), pg_database_size(current_database()),
                (SELECT count(*) FROM information_schema.tables WHERE table_schema='public'),
                (SELECT count(*) FROM pg_indexes WHERE schemaname='public'),
                (SELECT count(*) FROM title)""")
            version, size, tables, indexes, titles = cur.fetchone()
            if (tables, indexes, titles) != (21, 21, 2528312):
                raise RuntimeError(f'Unexpected IMDB schema or title count on {host}')
            cur.execute('SELECT name, setting, unit, source FROM pg_settings ORDER BY name')
            settings = {name: {'value': value, 'unit': unit, 'source': source}
                        for name, value, unit, source in cur.fetchall()
                        if name not in {'primary_conninfo', 'ssl_passphrase_command', 'archive_command', 'restore_command'}}
            cur.execute('SELECT extname, extversion FROM pg_extension ORDER BY extname')
            extensions = dict(cur.fetchall())
            metadata['databases'][host] = {'version': version, 'size_bytes': size, 'tables': tables,
                                          'indexes': indexes, 'title_rows': titles, 'settings': settings,
                                          'extensions': extensions}
    write_json(OUTPUT / 'environment.json', metadata)
    print('CUDA and both IMDB databases validated', flush=True)


if __name__ == '__main__':
    if sys.argv[1:2] == ['--upstream']:
        run_upstream(sys.argv[2:])
    elif sys.argv[1:] == ['--environment']:
        environment()
    else:
        parser = argparse.ArgumentParser()
        parser.add_argument('--until', choices=('training-candidates', 'test-candidates', 'training', 'complete'), default='complete')
        args = parser.parse_args()
        try:
            orchestrate(args.until)
        except Exception:
            traceback.print_exc()
            raise
