param(
    [string]$Database = 'athena-explicit-windows-db',
    [string]$ReplayImage = 'athena-job-smoke:torch2.5',
    [string[]]$Suite = @('fresh-imdb', 'training-gate', 'full-job')
)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$experiments = Join-Path $root 'experiments'
$cases = @{
    'fresh-imdb' = @('explicit-join-fresh-imdb/workload.json', '/fresh/scripts/measure_fresh.py');
    'training-gate' = @('explicit-join-training-gate/policy.json', '/frozen/training_gate.py', 'benchmark');
    'full-job' = @('explicit-join-full-job/policy.json', '/full/full_job.py', 'benchmark');
}

function Invoke-Docker {
    docker @args
    if ($LASTEXITCODE -ne 0) { throw "Docker exited with code $LASTEXITCODE" }
}

function Bind([string]$Path, [string]$Target, [switch]$Writable) {
    $mount = "type=bind,source=$Path,target=$Target"
    if (!$Writable) { $mount += ',readonly' }
    @('--mount', $mount)
}

$ready = $false
for ($attempt = 0; $attempt -lt 180; $attempt++) {
    docker exec $Database pg_isready -h 127.0.0.1 -U postgres -d imdb -q
    if ($LASTEXITCODE -eq 0) { $ready = $true; break }
    Start-Sleep -Seconds 5
}
if (!$ready) { throw 'The IMDb database did not become ready within 15 minutes.' }

$common = @('run', '--rm', '--network', "container:$Database", '--entrypoint', 'python',
    '-e', 'PGUSER=postgres', '-e', 'PGPASSWORD=postgres', '-e', 'PYTHONDONTWRITEBYTECODE=1', '-w', '/workspace')
$common += Bind (Join-Path $root 'Athena') '/workspace'
$common += Bind (Join-Path $experiments 'par2qo-template28') '/prior'
$common += Bind (Join-Path $experiments 'explicit-join-full-job') '/full'
$common += Bind (Join-Path $experiments 'explicit-join-training-gate') '/frozen'
$common += Bind (Join-Path $experiments 'explicit-join-fresh-imdb') '/fresh'
$common += Bind (Join-Path $experiments 'explicit-join-holdout') '/old_holdout'

foreach ($name in $Suite) {
    if (!$cases.ContainsKey($name)) { throw "Unknown benchmark suite: $name" }
    $input, $command = $cases[$name]
    $destination = Join-Path $PSScriptRoot $name
    New-Item -ItemType Directory -Force -Path $destination | Out-Null
    $source = Join-Path $experiments $input
    $copy = Join-Path $destination (Split-Path -Leaf $input)
    if (!(Test-Path -LiteralPath $copy)) { Copy-Item -LiteralPath $source -Destination $copy }
    if ((Get-FileHash -LiteralPath $source).Hash -ne (Get-FileHash -LiteralPath $copy).Hash) {
        throw "Published and local inputs differ for $name"
    }
    $mount = Bind $destination '/experiment' -Writable
    $runArgs = $common + $mount + @($ReplayImage, '-u') + $command
    if ($name -eq 'fresh-imdb') { Invoke-Docker @runArgs --check }
    Write-Host "[$([DateTimeOffset]::UtcNow.ToString('o'))] $name"
    Invoke-Docker @runArgs
}
