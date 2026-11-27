import concurrent.futures
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import time

SOURCE = 'https://event.cwi.nl/da/job/imdb.tgz'
BYTES = 1_263_193_115
CHUNK_SIZE = 16 * 2**20
DIR = Path(__file__).parent / 'downloads'
PARTS = DIR / 'imdb-ranges'
FINAL = DIR / 'imdb.tgz'


def download(index):
    start = index * CHUNK_SIZE
    stop = min(BYTES, start + CHUNK_SIZE) - 1
    target = PARTS / f'{index:03}.part'
    if target.is_file() and target.stat().st_size == stop - start + 1:
        return target
    scratch = target.with_suffix('.partial')
    received = target.with_suffix('.received')
    headers = target.with_suffix('.headers')
    size = stop - start + 1
    stalled = 0
    while stalled < 6:
        saved = scratch.stat().st_size if scratch.exists() else 0
        if saved == size:
            os.replace(scratch, target)
            return target
        first = start + saved
        headers.unlink(missing_ok=True)
        received.unlink(missing_ok=True)
        completed = subprocess.run([
            'curl.exe', '-4', '-fLsS', '--connect-timeout', '15', '--max-time', '100',
            '--range', f'{first}-{stop}', '--dump-header', str(headers),
            '--output', str(received), f'{SOURCE}?athena_job_range={first}',
        ], capture_output=True, text=True)
        match = re.findall(r'(?im)^Content-Range:\s*bytes\s+(\d+)-(\d+)/(\d+)\s*$',
                           headers.read_text() if headers.exists() else '')
        if (completed.returncode in (0, 18, 28, 56) and match
                and tuple(map(int, match[-1])) == (first, stop, BYTES)
                and received.exists() and 0 < received.stat().st_size <= size - saved):
            with scratch.open('ab') as output, received.open('rb') as source:
                shutil.copyfileobj(source, output, 2**20)
            received.unlink()
            stalled = 0
        else:
            stalled += 1
            received.unlink(missing_ok=True)
            print(f'Range {index} retry {stalled}: {completed.stderr.strip()}', flush=True)
            time.sleep(stalled * 2)
    raise RuntimeError(f'Failed to get validated range {start}-{stop}')


def main():
    if FINAL.exists():
        if FINAL.stat().st_size != BYTES:
            raise RuntimeError('The existing IMDB archive has an unexpected size')
        return
    PARTS.mkdir(parents=True, exist_ok=True)
    count = (BYTES + CHUNK_SIZE - 1) // CHUNK_SIZE
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
        jobs = [executor.submit(download, index) for index in range(count)]
        for number, job in enumerate(concurrent.futures.as_completed(jobs), 1):
            job.result()
            if number % 4 == 0 or number == count:
                print(f'{number}/{count} validated ranges', flush=True)
    staging = FINAL.with_suffix('.assembling')
    with staging.open('wb') as output:
        for index in range(count):
            with jobs[index].result().open('rb') as source:
                shutil.copyfileobj(source, output, 2**20)
    if staging.stat().st_size != BYTES:
        raise RuntimeError('Invalid assembled archive size')
    with staging.open('rb') as source:
        digest = hashlib.file_digest(source, 'sha256').hexdigest()
    print(f'SHA-256 {digest}', flush=True)
    FINAL.with_suffix('.sha256').write_text(f'{digest}  imdb.tgz\n', encoding='ascii')
    os.replace(staging, FINAL)


if __name__ == '__main__':
    main()
