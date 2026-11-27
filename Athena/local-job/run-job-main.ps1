param([switch]$SkipDownload)
$ErrorActionPreference='Stop'
$PSNativeCommandUseErrorActionPreference=$false
Set-Location (Split-Path $PSScriptRoot)
$docker='C:\Program Files\Docker\Docker\resources\bin\docker.exe'
$composeArgs=@('compose','--env-file','local-job/.env','-f','local-job/compose.yaml')
$runDir=Join-Path $PSScriptRoot 'weighted-batch256'
$runState=Join-Path $PSScriptRoot 'pipeline-status.json'

function Set-Stage([string]$name, [string]$detail='') {
  [ordered]@{ stage=$name; update=(Get-Date).ToString('o'); detail=$detail } | ConvertTo-Json | Set-Content -LiteralPath $runState -Encoding utf8
  Write-Output "$(Get-Date -Format s) $name $detail"
}

function Wait-Training {
  while (!(Test-Path -LiteralPath "$runDir\metrics.json")) {
    $trainingStatus=& $docker inspect athena-job-weighted-256 --format '{{.State.Status}}'
    if ($LASTEXITCODE -ne 0 -or $trainingStatus -ne 'running') {
      throw 'Training stopped before saving final metrics'
    }
    Start-Sleep -Seconds 30
  }
  $result=Get-Content -Raw -LiteralPath "$runDir\metrics.json" | ConvertFrom-Json
  if ($result.status -ne 'completed' -or !(Test-Path -LiteralPath "$runDir\models\199.pt")) {
    throw 'Training did not produce a completed epoch 200 checkpoint'
  }
}

try {
  if (!$SkipDownload) {
    Set-Stage 'downloading-imdb'
    & 'D:\Anaconda3\python.exe' -u local-job/download-imdb.py
    if ($LASTEXITCODE -ne 0) { throw 'IMDB download failed' }
  }
  if (!(Test-Path -PathType Leaf -LiteralPath 'local-job/downloads/imdb.tgz')) { throw 'IMDB archive not found' }
  Set-Stage 'importing-imdb'
  & $docker @composeArgs up -d --wait --wait-timeout 3600 baseline athena-pg
  if ($LASTEXITCODE -ne 0) { throw 'Database initialization failed; see Docker logs' }
  foreach ($service in 'baseline','athena-pg') {
    & $docker @composeArgs exec -T $service psql -U postgres -d imdb -v ON_ERROR_STOP=1 -Atc "SELECT version(), (SELECT count(*) FROM information_schema.tables WHERE table_schema='public'), (SELECT count(*) FROM pg_indexes WHERE schemaname='public'), pg_database_size(current_database())"
    if ($LASTEXITCODE -ne 0) { throw "Failed to validate $service" }
  }
  Set-Stage 'waiting-for-training'
  Wait-Training
  $benchmark=@('run','--rm','benchmark','python','-u','local-job/benchmark.py','--checkpoint','local-job/weighted-batch256/models/199.pt','--training-state','local-job/weighted-batch256/training_state.pt')
  Set-Stage 'pilot' '24 queries, 3 repeats per arm'
  & $docker @composeArgs @benchmark --limit 24 --repeats 3 --output /benchmark/pilot.jsonl
  if ($LASTEXITCODE -ne 0) { throw 'Pilot run failed' }
  & 'D:\Anaconda3\python.exe' local-job/summarize.py local-job/results/pilot.jsonl
  if ($LASTEXITCODE -ne 0) { throw 'Pilot summary failed' }
  Set-Stage 'full-benchmark' '983 queries, 3 repeats per arm'
  & $docker @composeArgs @benchmark --repeats 3 --output /benchmark/job-main.jsonl
  if ($LASTEXITCODE -ne 0) { throw 'Full JOB benchmark failed' }
  & 'D:\Anaconda3\python.exe' local-job/summarize.py local-job/results/job-main.jsonl
  if ($LASTEXITCODE -ne 0) { throw 'JOB main summary failed' }
  Set-Stage 'completed' 'JOB main experiment'
} catch {
  Set-Stage 'failed' $_.Exception.Message
  throw
}