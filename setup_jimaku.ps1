[CmdletBinding()]
param(
    [ValidateSet('local', 'api')]
    [string]$Mode = 'local',
    [switch]$WithPreprocess
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

if ($WithPreprocess -and $Mode -ne 'local') {
    Write-Error '-WithPreprocess is only supported with local mode.'
    exit 2
}

$BackendDir = Join-Path $PSScriptRoot 'backend'
$PythonVersion = if ($env:JIMAKU_PYTHON_VERSION) { $env:JIMAKU_PYTHON_VERSION } else { '3.11' }

if ($Mode -eq 'local') {
    $VenvDir = Join-Path $BackendDir 'venv'
    $Requirements = 'requirements-ai.txt'
    $Template = '.env.ai.example'
} else {
    $VenvDir = Join-Path $BackendDir '.venv-cloud'
    $Requirements = 'requirements-core.txt'
    $Template = '.env.example'
}

$PythonExe = Join-Path $VenvDir 'Scripts\python.exe'
$HasUv = $null -ne (Get-Command uv -ErrorAction SilentlyContinue)

if (-not (Test-Path -LiteralPath $PythonExe)) {
    if ($HasUv) {
        & uv venv --python $PythonVersion $VenvDir
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    } elseif (Get-Command py -ErrorAction SilentlyContinue) {
        & py "-$PythonVersion" -m venv $VenvDir
        if ($LASTEXITCODE -ne 0) {
            & py -3 -m venv $VenvDir
            if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        }
    } elseif (Get-Command python -ErrorAction SilentlyContinue) {
        & python -m venv $VenvDir
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    } else {
        Write-Error 'Install Python 3.11 or uv and try again.'
        exit 1
    }
}

$ReqPath = Join-Path $BackendDir $Requirements
if ($HasUv) {
    & uv pip install --python $PythonExe -r $ReqPath
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    if ($WithPreprocess) {
        $PreprocessPath = Join-Path $BackendDir 'requirements-preprocess.txt'
        & uv pip install --python $PythonExe -r $PreprocessPath
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }
} else {
    & $PythonExe -m pip install -r $ReqPath
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    if ($WithPreprocess) {
        $PreprocessPath = Join-Path $BackendDir 'requirements-preprocess.txt'
        & $PythonExe -m pip install -r $PreprocessPath
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }
}

# Keep existing credentials and preferences. Never overwrite an existing .env.
$EnvPath = Join-Path $BackendDir '.env'
$TemplatePath = Join-Path $BackendDir $Template
if (-not (Test-Path -LiteralPath $EnvPath)) {
    Copy-Item -LiteralPath $TemplatePath -Destination $EnvPath
} else {
    Write-Host 'Kept your existing backend\.env. Check JIMAKU_MODE before starting.'
}

Write-Host "Selected installation: $Mode"
Write-Host 'Start: .\start_jimaku.ps1'
Write-Host 'Studio: http://127.0.0.1:8000/video'
