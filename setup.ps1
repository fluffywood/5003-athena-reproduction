#Requires -Version 5.1
[CmdletBinding()]
param(
    [switch]$Gpu,
    [Alias('h')][switch]$Help
)

$ErrorActionPreference = 'Stop'

if ($Help) {
    Write-Host 'Usage: .\setup.cmd [-Gpu] (or .\setup.ps1 [-Gpu] from PowerShell)'
    Write-Host 'Default: start PostgreSQL and build the CPU replay and ridge-router client.'
    Write-Host '-Gpu: use an NVIDIA GPU through Docker Desktop with its WSL 2 Linux engine.'
    exit 0
}

function Invoke-Docker {
    param([string[]]$Arguments, [string]$Failure)

    & $script:DockerExecutable @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$Failure (Docker exit code $LASTEXITCODE)."
    }
}

function Save-ImdbArchive {
    param([string]$Archive)

    $url = 'https://event.cwi.nl/da/job/imdb.tgz'
    $sha256 = '25f9d893c54f903366e0c263f88db0d429dbc2b159d4987ebc1e203242a7e988'
    if (Test-Path -LiteralPath $Archive) {
        Write-Host 'Checking the existing IMDb archive...'
        if ((Get-FileHash -LiteralPath $Archive -Algorithm SHA256).Hash -ne $sha256) {
            throw "Unexpected checksum for $Archive. Move it aside and rerun setup."
        }
        return
    }

    $curl = Get-Command -Name curl.exe -CommandType Application -ErrorAction SilentlyContinue
    if (-not $curl) {
        throw 'curl.exe is needed to download IMDb. Use the Windows built-in curl or add curl.exe to PATH.'
    }

    Write-Host 'Downloading the official IMDb archive (about 1.2 GB)...'
    $partial = "$Archive.part.$([Guid]::NewGuid().ToString('N'))"
    [IO.File]::Open($partial, [IO.FileMode]::CreateNew).Dispose()
    try {
        $downloaded = $false
        for ($attempt = 1; $attempt -le 4; $attempt++) {
            $curlArgs = @('--fail', '--location', '--connect-timeout', '20',
                '--speed-limit', '1024', '--speed-time', '30', '--output', $partial)
            $resume = (Get-Item -LiteralPath $partial).Length -gt 0
            if ($resume) {
                $curlArgs += @('--continue-at', '-')
            }
            & $curl.Source @curlArgs $url
            $curlExit = $LASTEXITCODE
            if ($curlExit -eq 0) {
                $downloaded = $true
                break
            }
            if ($resume -and $curlExit -in @(22, 33, 36)) {
                # The server rejected the range request. Retry from the beginning.
                [IO.File]::Open($partial, [IO.FileMode]::Truncate).Dispose()
            }
            if ($attempt -lt 4) {
                Write-Host "Download attempt $attempt failed (curl exit code $curlExit). Retrying..."
                Start-Sleep -Seconds 2
            }
        }

        if (-not $downloaded) {
            throw "IMDb download failed after four attempts (curl exit code $curlExit)."
        }
        if ((Get-FileHash -LiteralPath $partial -Algorithm SHA256).Hash -ne $sha256) {
            throw 'The downloaded IMDb archive failed its SHA-256 check.'
        }

        try {
            [IO.File]::Move($partial, $Archive)
        } catch [IO.IOException] {
            # Another setup may have published a verified archive while we downloaded.
            if (-not (Test-Path -LiteralPath $Archive -PathType Leaf) -or
                (Get-FileHash -LiteralPath $Archive -Algorithm SHA256).Hash -ne $sha256) {
                throw
            }
        }
    } finally {
        Remove-Item -LiteralPath $partial -Force -ErrorAction SilentlyContinue
    }
}

try {
    $athenaRoot = Join-Path $PSScriptRoot 'Athena'
    $required = @('docker-compose.yml', 'datasets/imdb/JOB/Athena/names.json',
        'datasets/imdb/JOB-sample/Athena/names.json')
    foreach ($relativePath in $required) {
        if (-not (Test-Path -LiteralPath (Join-Path $athenaRoot $relativePath) -PathType Leaf)) {
            throw "Missing Athena/$relativePath. Run setup from a complete reproduction checkout."
        }
    }
    $docker = Get-Command -Name docker.exe -CommandType Application -ErrorAction SilentlyContinue
    if (-not $docker) {
        throw 'Install Docker Desktop for Windows before running setup.'
    }
    $script:DockerExecutable = $docker.Source

    Push-Location -LiteralPath $athenaRoot
    try {
        Write-Host 'Checking Docker Desktop and Docker Compose...'
        Invoke-Docker -Arguments @('compose', 'version') -Failure 'Docker Compose v2 is required'
        $platform = & $script:DockerExecutable version --format '{{.Server.Os}}/{{.Server.Arch}}'
        if ($LASTEXITCODE -ne 0) {
            throw 'Start Docker Desktop in Linux container mode and make sure this account can access it.'
        }
        if ($platform -notmatch '^linux/[a-z0-9_]+$') {
            throw "Docker reported platform '$platform'. Switch Docker Desktop to Linux containers."
        }

        $compose = @('compose', '-f', 'docker-compose.yml')
        if ($Gpu) {
            $mode = 'gpu'
            $client = 'athena'
            if ($platform -ne 'linux/amd64' -and [string]::IsNullOrWhiteSpace($env:ATHENA_PYTORCH_IMAGE)) {
                throw 'The default CUDA image needs a linux/amd64 Docker engine. Set ATHENA_PYTORCH_IMAGE to a compatible CUDA image or use CPU setup.'
            }
            Write-Host 'Checking NVIDIA access from Docker...'
            Invoke-Docker -Arguments @('run', '--rm', '--gpus', 'all', 'ubuntu:24.04', 'nvidia-smi') `
                -Failure 'Docker GPU check failed. Check the NVIDIA WSL driver and Docker Desktop WSL 2 backend'
        } else {
            $mode = 'cpu'
            $client = 'replay'
            $compose += @('-f', 'compose.mac.yml')
        }

        $archive = Join-Path (Join-Path $athenaRoot 'postgres_service') 'imdb.tgz'
        Save-ImdbArchive -Archive $archive

        Write-Host 'Building the PostgreSQL and Athena client images...'
        Invoke-Docker -Arguments ($compose + @('build', 'postgres', $client)) -Failure 'Image build failed'
        Write-Host 'Starting PostgreSQL and waiting for the IMDb import...'
        try {
            Invoke-Docker -Arguments ($compose + @('up', '-d', '--no-build', '--wait', '--wait-timeout', '900', 'postgres')) `
                -Failure 'PostgreSQL startup failed'
        } catch {
            & $script:DockerExecutable @compose logs --tail 50 postgres
            throw 'PostgreSQL did not become ready. Check the logs above and rerun setup after fixing the issue. Docker volumes were retained.'
        }

        Write-Host 'Checking IMDb and the shared candidate file...'
        Invoke-Docker -Arguments ($compose + @('run', '--rm', '--no-deps', '-T', $client,
                'python', 'scripts/check_setup.py', $mode)) -Failure 'Athena environment validation failed'

        Write-Host 'Setup complete. From the Athena directory run:'
        if ($Gpu) {
            Write-Host '  docker compose run --rm athena'
        } else {
            Write-Host '  docker compose -f docker-compose.yml -f compose.mac.yml run --rm replay'
        }
    } finally {
        Pop-Location
    }
} catch {
    [Console]::Error.WriteLine("Error: $($_.Exception.Message)")
    exit 1
}

exit 0
