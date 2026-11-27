$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
Set-Location (Split-Path $PSScriptRoot)
$docker = 'C:\Program Files\Docker\Docker\resources\bin\docker.exe'
$python = 'D:\Anaconda3\python.exe'
$compose = @('compose','--env-file','local-job/.env','-f','local-job/compose.yaml')
$results = 'local-job/results'

function Write-Stage([string]$stage, [string]$detail = '') {
    [ordered]@{stage=$stage; update=(Get-Date).ToString('o'); detail=$detail} |
        ConvertTo-Json | Set-Content -Encoding utf8NoBOM -LiteralPath 'local-job/extensions-status.json'
    Write-Output "$(Get-Date -Format s) $stage $detail"
}

function Wait-Container([string]$name) {
    do {
        $state = & $docker inspect $name --format '{{.State.Status}} {{.State.ExitCode}}'
        if ($LASTEXITCODE -ne 0) { throw "Could not inspect $name" }
        if ($state -eq 'exited 0') { return }
        if ($state -ne 'running 0') { throw "$name stopped ($state)" }
        Start-Sleep -Seconds 30
    } while ($true)
}

function Invoke-Benchmark([string]$label, [string]$model, [string[]]$options) {
    Write-Stage $label
    $state = "local-job/$model/training_state.pt"
    $checkpoint = "local-job/$model/models/199.pt"
    & $docker @compose run --rm --no-deps -T benchmark python -u local-job/benchmark.py `
        --checkpoint $checkpoint --training-state $state --repeats 3 --timeout-ms 120000 `
        --output "/benchmark/$label.jsonl" @options
    if ($LASTEXITCODE -ne 0) { throw "$label benchmark failed" }
    & $python local-job/summarize.py "$results/$label.jsonl"
    if ($LASTEXITCODE -ne 0) { throw "$label summary failed" }
}

try {
    Write-Stage 'router-fit' 'Recording live execution labels for training, calibration, and pilot'
    Wait-Container 'athena-job-router-v2'
    if (!(Test-Path -PathType Leaf "$results/router.summary.json") -or !(Test-Path -PathType Leaf "$results/router.json")) {
        throw 'Router finished without producing results'
    }
    $router = Get-Content -Raw -LiteralPath "$results/router.summary.json" | ConvertFrom-Json
    if ($router.router_version -ne 2 -or $router.held_out_test_pilot.'fixed-top2'.queries -le 0) {
        throw 'Router did not produce a valid JOB-sample pilot'
    }
    Write-Stage 'waiting-for-bce-training' 'Top-2 latency measurement starts after training releases GPU'
    Wait-Container 'athena-job-bce-256'
    $bce = Get-Content -Raw -LiteralPath 'local-job/bce-batch256/metrics.json' | ConvertFrom-Json
    if ($bce.status -ne 'completed' -or !(Test-Path -PathType Leaf 'local-job/bce-batch256/models/199.pt')) {
        throw 'BCE training did not complete'
    }
    Invoke-Benchmark 'top2-pilot' 'weighted-batch256' @('--router','/benchmark/router.json','--limit','24','--arms','postgres','athena','fixed-top2','learned-top2')
    Invoke-Benchmark 'top2-full' 'weighted-batch256' @('--router','/benchmark/router.json','--arms','fixed-top2','learned-top2')
    Invoke-Benchmark 'bce-full' 'bce-batch256' @('--arms','bce')
    & $python local-job/compare-extensions.py $results
    if ($LASTEXITCODE -ne 0) { throw 'Final extension comparison failed' }
    Write-Stage 'completed' 'BCE and Top-2 extensions'
} catch {
    Write-Stage 'failed' $_.Exception.Message
    throw
}
