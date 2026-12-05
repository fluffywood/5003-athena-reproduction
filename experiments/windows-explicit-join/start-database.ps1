param(
    [Parameter(Mandatory = $true)][string]$ImdbArchive,
    [string]$Database = 'athena-explicit-windows-db',
    [string]$Volume = 'athena-explicit-windows-imdb-20261205',
    [string]$PostgresImage = 'athena-job-pg:16.1'
)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$archive = (Resolve-Path -LiteralPath $ImdbArchive).Path
$sha = (Get-FileHash -Algorithm SHA256 -LiteralPath $archive).Hash.ToLowerInvariant()
if ($sha -ne '25f9d893c54f903366e0c263f88db0d429dbc2b159d4987ebc1e203242a7e988') {
    throw "IMDb archive does not match the published SHA-256: $sha"
}
$postgres = Join-Path $root 'Athena/postgres_service'
$entry = Join-Path $postgres 'docker-entrypoint.sh'
$settings = @(Get-Content (Join-Path $postgres 'postgresql.conf') | ForEach-Object {
    if ($_ -match '^\s*([a-z_]+)\s*=\s*(.*?)\s*$') { '-c'; "$($Matches[1])=$($Matches[2])" }
})

docker run -d --name $Database --network none --shm-size 1gb `
    -e POSTGRES_USER=postgres -e POSTGRES_PASSWORD=postgres -e LANG=en_US.utf8 `
    --mount "type=volume,source=$Volume,target=/var/lib/postgresql/data" `
    --mount "type=bind,source=$archive,target=/imdb.tgz,readonly" `
    --mount "type=bind,source=$entry,target=/athena-entrypoint.sh,readonly" `
    --entrypoint bash $PostgresImage /athena-entrypoint.sh postgres `
    -c 'listen_addresses=*' -c 'shared_preload_libraries=pg_hint_plan,pg_prewarm' @settings
if ($LASTEXITCODE -ne 0) { throw "Docker exited with code $LASTEXITCODE" }
