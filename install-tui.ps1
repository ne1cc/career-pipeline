<#
.SYNOPSIS
  Install the cockpit TUI and ingest commands on Windows, without the scrapers.
.PARAMETER NoBrowser
  Skip the Playwright Chromium download (needed for autofill and PDF export).
.PARAMETER NoShortcut
  Skip the "Cockpit Inbox" desktop shortcut.
#>
[CmdletBinding()]
param(
    [string]$BinDir,
    [switch]$NoBrowser,
    [switch]$NoShortcut
)
$ErrorActionPreference = 'Stop'

function Invoke-Checked([string]$Exe) {
    & $Exe @args
    if ($LASTEXITCODE -ne 0) { throw "$Exe $args failed (exit $LASTEXITCODE)" }
}

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    throw 'uv is required: winget install astral-sh.uv'
}

$repo = $PSScriptRoot
$python = Join-Path $repo '.venv\Scripts\python.exe'
Set-Location $repo

Invoke-Checked uv venv --python 3.12 .venv --allow-existing
Invoke-Checked uv pip install --python $python -r cockpit\requirements-tui.txt
if (-not $NoBrowser) { Invoke-Checked $python -m playwright install chromium }

# Makes `python -m cockpit.cli` work from any directory, so relative file arguments still resolve.
Set-Content (Join-Path $repo '.venv\Lib\site-packages\career_pipeline.pth') $repo -Encoding utf8NoBOM

$env:PYTHONUTF8 = '1'
Invoke-Checked $python -m cockpit.cli init
if (-not (Test-Path config\evidence)) {
    Invoke-Checked $python -m cockpit.cli onboard --seed-defaults
}

if (-not $BinDir) {
    # An older `cockpit` earlier on PATH would shadow the new one; a .cmd beside it takes precedence.
    $existing = Get-Command cockpit -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    $BinDir = if ($existing) { Split-Path $existing.Source } else { Join-Path $HOME '.local\bin' }
}
New-Item -ItemType Directory -Force $BinDir, (Join-Path $repo 'data\inbox') | Out-Null
$shim = Join-Path $BinDir 'cockpit.cmd'
Set-Content $shim "@echo off`r`nsetlocal`r`nset PYTHONUTF8=1`r`n`"$python`" -m cockpit.cli %*" -Encoding oem

if (-not $NoShortcut) {
    $link = (New-Object -ComObject WScript.Shell).CreateShortcut(
        (Join-Path ([Environment]::GetFolderPath('Desktop')) 'Cockpit Inbox.lnk'))
    $link.TargetPath = Join-Path $repo 'data\inbox'
    $link.Save()
}

if ($BinDir -notin ($env:Path -split ';')) { Write-Warning "Add $BinDir to your PATH." }
Write-Host "Installed $shim"
Write-Host 'Drop .xlsx/.csv files into data\inbox, run `cockpit ingest --inbox`, then `cockpit`.'
