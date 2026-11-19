#!/usr/bin/env bash
set -euo pipefail

usage() {
    cat <<'EOF'
Usage: bash setup.sh [--cpu | --gpu]

Install the Athena JOB/IMDb environment. The default is --cpu on macOS
and --gpu on Linux. Run on the host that runs Docker.

GPU mode needs NVIDIA drivers and NVIDIA Container Toolkit configured for
Docker. ATHENA_PYTORCH_IMAGE can override the default CUDA PyTorch image.
EOF
}

fail() {
    printf 'Error: %s\n' "$*" >&2
    exit 1
}

host_os=$(uname -s)
case "${1:-}" in
    --help|-h) usage; exit 0 ;;
    --cpu) mode=cpu ;;
    --gpu) mode=gpu ;;
    '')
        case "$host_os" in
            Darwin) mode=cpu ;;
            Linux) mode=gpu ;;
            *) fail "Unsupported host: $host_os" ;;
        esac ;;
    *) usage >&2; exit 2 ;;
esac
[[ $# -le 1 ]] || { usage >&2; exit 2; }

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
[[ -f datasets/imdb/JOB/Athena/names.json && -f datasets/imdb/JOB-sample/Athena/names.json ]] \
    || fail 'Run setup from a complete Athena checkout.'

if [[ "$mode" == gpu && "$host_os" != Linux ]]; then
    fail 'GPU mode requires a Linux host with NVIDIA CUDA. Use --cpu on this Mac.'
fi

command -v docker >/dev/null || fail 'Install Docker before running setup.'
docker compose version >/dev/null || fail 'Install the Docker Compose v2 plugin.'
docker info >/dev/null || fail 'Start Docker and make sure your account can access it.'

compose=(docker compose -f docker-compose.yml)
if [[ "$mode" == cpu ]]; then
    compose+=(-f compose.mac.yml)
    client=replay
else
    client=athena
    if [[ $(docker version --format '{{.Server.Arch}}') != amd64 && -z ${ATHENA_PYTORCH_IMAGE:-} ]]; then
        fail 'The default CUDA image needs an amd64 Docker host. Set ATHENA_PYTORCH_IMAGE to a compatible image for your host.'
    fi
    printf '%s\n' 'Checking NVIDIA access from Docker...'
    docker run --rm --gpus all ubuntu:24.04 nvidia-smi \
        || fail 'Docker cannot access the GPU. Check the NVIDIA driver and NVIDIA Container Toolkit.'
fi

archive=postgres_service/imdb.tgz
archive_url=https://event.cwi.nl/da/job/imdb.tgz
archive_sha256=25f9d893c54f903366e0c263f88db0d429dbc2b159d4987ebc1e203242a7e988
if command -v sha256sum >/dev/null; then
    sha256=(sha256sum)
elif command -v shasum >/dev/null; then
    sha256=(shasum -a 256)
else
    fail 'Install sha256sum or shasum to verify the IMDb archive.'
fi

verify_archive() {
    local checksum
    checksum=$("${sha256[@]}" "$1") || return 1
    [[ "${checksum%% *}" == "$archive_sha256" ]]
}

if [[ -e "$archive" ]]; then
    printf '%s\n' 'Checking the existing IMDb archive...'
    verify_archive "$archive" || fail "Unexpected checksum for $archive. Move it aside and rerun to download the official archive."
else
    command -v curl >/dev/null || fail 'Install curl to download the IMDb archive.'
    printf '%s\n' 'Downloading the official IMDb archive (about 1.2 GB)...'
    (
        partial=$(mktemp "$archive.part.XXXXXX")
        trap 'rm -f -- "$partial"' EXIT
        curl --fail --location --retry 3 --connect-timeout 20 --output "$partial" "$archive_url"
        verify_archive "$partial" || fail 'The downloaded IMDb archive failed its SHA-256 check.'
        chmod 644 "$partial"
        mv -f -- "$partial" "$archive"
    )
fi

printf '%s\n' 'Building the PostgreSQL and Athena client images...'
"${compose[@]}" build postgres "$client"
printf '%s\n' 'Starting PostgreSQL and waiting for the IMDb import...'
if ! "${compose[@]}" up -d --no-build --wait --wait-timeout 900 postgres; then
    "${compose[@]}" logs --tail 50 postgres >&2
    fail 'PostgreSQL did not become ready. Fix the issue shown above and rerun setup. The database volume was retained.'
fi

printf '%s\n' 'Checking the database and the shared candidate file...'
"${compose[@]}" run --rm --no-deps -T --user "$(id -u):$(id -g)" "$client" python - "$mode" <<'PY'
import os
from pathlib import Path
import subprocess
import sys

import psycopg2

plans = Path(os.environ['ATHENA_PLANS_FILE'])
original_mtime = plans.stat().st_mtime_ns
with psycopg2.connect(dbname='imdb', host='localhost') as connection, connection.cursor() as cursor:
    cursor.execute("SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public'")
    tables = cursor.fetchone()[0]
    cursor.execute('SELECT count(*) FROM public.title')
    titles = cursor.fetchone()[0]
    if (tables, titles) != (21, 2528312):
        raise SystemExit(f'Unexpected IMDb contents: {tables} tables, {titles} titles')
    cursor.execute('SHOW pg_hint_plan.enable_hint')
    if cursor.fetchone()[0] != 'on':
        raise SystemExit('pg_hint_plan is disabled')
    cursor.execute('SET enable_join_order_plans = on')
    cursor.execute('SET geqo_threshold = 20')
    cursor.execute('EXPLAIN ' + Path('workloads/JOB/1a.sql').read_text())

if plans.stat().st_mtime_ns == original_mtime or not plans.read_text().strip():
    raise SystemExit('PostgreSQL did not update the shared candidate file')
print(f'IMDb ready: {tables} tables, {titles:,} titles, and candidate plans are visible.', flush=True)

if sys.argv[1] == 'gpu':
    import torch

    if not torch.cuda.is_available():
        raise SystemExit('PyTorch cannot access CUDA in the training container')
    values = torch.ones((8, 8), device='cuda')
    if (values @ values)[0, 0].item() != 8:
        raise SystemExit('PyTorch CUDA calculation failed')
    for entry in ('src/Athena/train.py', 'src/Athena/test.py'):
        subprocess.run([sys.executable, entry, '--help'], stdout=subprocess.DEVNULL, check=True)
    print(f'PyTorch {torch.__version__}, CUDA {torch.version.cuda}, GPU {torch.cuda.get_device_name(0)}')
    print('Athena training and inference entry points loaded successfully.')
PY

if [[ "$mode" == gpu ]]; then
    printf '%s\n' 'Setup complete. To train JOB from this directory:'
    printf '%s\n' '  docker compose run --rm --user "$(id -u):$(id -g)" athena'
else
    printf '%s\n' 'CPU setup complete. To replay the author-provided JOB results:'
    printf '%s\n' '  docker compose -f docker-compose.yml -f compose.mac.yml run --rm replay'
fi
