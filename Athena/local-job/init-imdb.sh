#!/usr/bin/env bash
(
set -Eeuo pipefail
stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT

tar -xzf /imdb-input/imdb.tgz -C "$stage" --no-same-owner
export PGUSER="$POSTGRES_USER" PGDATABASE="$POSTGRES_DB"
schema=$(find "$stage" -type f -name schematext.sql -print -quit)
test -n "$schema"
psql -v ON_ERROR_STOP=1 -f "$schema"
while IFS= read -r csv; do
    table=$(basename "$csv" .csv)
    [[ "$table" =~ ^[a-z_]+$ ]]
    psql -v ON_ERROR_STOP=1 -c "COPY public.$table FROM STDIN CSV ESCAPE '\';" < "$csv"
done < <(find "$stage" -type f -name '*.csv' | sort)
psql -v ON_ERROR_STOP=1 -c 'CREATE EXTENSION pg_prewarm' -c 'VACUUM (ANALYZE)'
psql -v ON_ERROR_STOP=1 <<'SQL'
DO $$
BEGIN
  IF (SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public') <> 21
     OR (SELECT count(*) FROM public.title) <> 2528312 THEN
    RAISE EXCEPTION 'IMDB has an unexpected table or title row count';
  END IF;
END;
$$;
SQL
touch "$PGDATA/imdb-import.ready"
)
