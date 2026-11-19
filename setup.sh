#!/usr/bin/env bash
set -euo pipefail

usage() {
    cat <<'EOF'
Usage: bash setup.sh [--cpu | --gpu | --prepare-only]

Fetch the pinned Athena checkout and apply the COMP5003 changes. The default
then sets up Docker for CPU on macOS or GPU on Linux. Use --prepare-only to
stop after preparing the source.
EOF
}

die() {
    printf 'Error: %s\n' "$*" >&2
    exit 1
}

[[ $# -le 1 ]] || { usage >&2; exit 2; }
case "${1:-}" in
    -h|--help) usage; exit 0 ;;
    --prepare-only|--cpu|--gpu|'') ;;
    *) usage >&2; exit 2 ;;
esac

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
project_dir=$(pwd)
source_dir="$project_dir/Athena"
patch="$project_dir/athena-repro.patch"
upstream=https://github.com/DBGroup-SUSTech/Athena.git
commit=d5d52e950a5d14c43c65227c82c1778acdb7454e

if [[ -e "$source_dir" ]]; then
    [[ -d "$source_dir/.git" || -f "$source_dir/.git" ]] \
        || die 'Athena exists but is not a Git checkout.'
    [[ $(git -C "$source_dir" rev-parse HEAD) == "$commit" ]] \
        || die 'The existing Athena checkout has a different revision. Use a fresh project clone to reproduce the pinned version.'
    if git -C "$source_dir" apply --reverse --check "$patch" 2>/dev/null; then
        printf '%s\n' 'Reusing the prepared Athena checkout.'
    else
        git -C "$source_dir" apply --check "$patch" \
            || die 'Local Athena changes conflict with the reproduction patch. Use a fresh project clone or review those changes before applying it.'
        git -C "$source_dir" apply "$patch"
    fi
else
    scratch=$(mktemp -d "$project_dir/.athena-bootstrap.XXXXXX")
    trap 'rm -rf -- "$scratch"' EXIT
    git clone --no-checkout "$upstream" "$scratch/Athena"
    git -C "$scratch/Athena" checkout --detach "$commit"
    git -C "$scratch/Athena" apply "$patch"
    [[ ! -e "$source_dir" ]] || die 'An Athena directory appeared during setup. Rerun setup to check it.'
    mv "$scratch/Athena" "$source_dir"
fi

if [[ ${1:-} == --prepare-only ]]; then
    printf 'Athena source ready at %s\n' "$source_dir"
else
    bash "$source_dir/setup.sh" "$@"
fi
