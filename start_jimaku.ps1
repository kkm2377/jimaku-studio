[CmdletBinding()]
param(
    [switch]$NoBrowser
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Read-JimakuEnvFile {
    param([string]$Path)
    $Map = @{}
    if (-not (Test-Path -LiteralPath $Path)) {
        return $Map
    }
    foreach ($RawLine in Get-Content -LiteralPath $Path -Encoding UTF8) {
        $Line = $RawLine.Trim()
        if ($Line.Length -eq 0 -or $Line.StartsWith('#')) {
            continue
        }
        if ($Line.StartsWith('export ')) {
            $Line = $Line.Substring(7).Trim()
        }
        $Sep = $Line.IndexOf('=')
        if ($Sep -le 0) {
            continue
        }
        $Key = $Line.Substring(0, $Sep).Trim()
        $Val = $Line.Substring($Sep + 1).Trim()
        if ($Val.Length -ge 2 -and (
            ($Val.StartsWith("'") -and $Val.EndsWith("'")) -or
            ($Val.StartsWith('"') -and $Val.EndsWith('"'))
        )) {
            $Val = $Val.Substring(1, $Val.Length - 2)
        } else {
            $HashIdx = $Val.IndexOf(' #')
            if ($HashIdx -ge 0) {
                $Val = $Val.Substring(0, $HashIdx).Trim()
            }
        }
        $Map[$Key] = $Val
    }
    return $Map
}

function Get-JimakuSetting {
    param(
        [hashtable]$FileValues,
        [string]$Name,
        [string]$DefaultValue
    )
    $EnvValue = [Environment]::GetEnvironmentVariable($Name)
    if (-not [string]::IsNullOrEmpty($EnvValue)) {
        return $EnvValue
    }
    if ($FileValues.ContainsKey($Name) -and -not [string]::IsNullOrEmpty($FileValues[$Name])) {
        return $FileValues[$Name]
    }
    return $DefaultValue
}

$BackendDir = Join-Path $PSScriptRoot 'backend'
$EnvValues = Read-JimakuEnvFile -Path (Join-Path $BackendDir '.env')

$Mode = Get-JimakuSetting -FileValues $EnvValues -Name 'JIMAKU_MODE' -DefaultValue 'local'
$SttEngine = Get-JimakuSetting -FileValues $EnvValues -Name 'STT_ENGINE' -DefaultValue 'auto'
$HostAddr = Get-JimakuSetting -FileValues $EnvValues -Name 'HOST' -DefaultValue '127.0.0.1'
$PortText = Get-JimakuSetting -FileValues $EnvValues -Name 'PORT' -DefaultValue '8000'

switch ($Mode) {
    'local' {
        $PythonExe = Join-Path $BackendDir 'venv\Scripts\python.exe'
    }
    'api' {
        if ($SttEngine -in @('auto', 'mlx', 'local')) {
            $PythonExe = Join-Path $BackendDir 'venv\Scripts\python.exe'
        } else {
            $PythonExe = Join-Path $BackendDir '.venv-cloud\Scripts\python.exe'
        }
    }
    default {
        Write-Error 'Invalid JIMAKU_MODE: choose local or api.'
        exit 1
    }
}

if (-not (Test-Path -LiteralPath $PythonExe)) {
    Write-Error 'Python environment missing. Run .\setup_jimaku.ps1 local for local Whisper, or .\setup_jimaku.ps1 api for API-only mode.'
    exit 1
}

[int]$PortNum = 0
if ($HostAddr -notmatch '^[A-Za-z0-9._:-]+$' -or
    $PortText -notmatch '^[0-9]{1,5}$' -or
    -not [int]::TryParse($PortText, [ref]$PortNum) -or
    $PortNum -lt 1 -or $PortNum -gt 65535) {
    Write-Error 'Invalid HOST or PORT.'
    exit 1
}

$env:JIMAKU_MODE = $Mode
$env:HOST = $HostAddr
$env:PORT = "$PortNum"

$BrowserHost = if ($HostAddr -in @('0.0.0.0', '::')) { '127.0.0.1' } elseif ($HostAddr.Contains(':') -and -not $HostAddr.StartsWith('[')) { "[$HostAddr]" } else { $HostAddr }
$StudioUrl = "http://${BrowserHost}:${PortNum}/video"
Write-Host "Jimaku Studio: $StudioUrl"

if (-not $NoBrowser) {
    try {
        Start-Job -ScriptBlock {
            param($Url)
            Start-Sleep -Seconds 2
            Start-Process $Url | Out-Null
        } -ArgumentList $StudioUrl | Out-Null
    } catch {
        # Headless environments simply open the printed URL manually.
    }
}

Push-Location -LiteralPath $BackendDir
try {
    & $PythonExe -m uvicorn app.main:app --no-proxy-headers --host $HostAddr --port $PortNum
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
