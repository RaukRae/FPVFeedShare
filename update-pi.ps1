<#
.SYNOPSIS
  Push a fast in-place FPVFeedShare update to your Raspberry Pi 4B without reflashing.
  Preserves your Pi's settings, admin password, logo, and custom frame.
  Needs SSH access: use an SSH key, or set an SSH password in /admin first.
  Without SSH, upload the update in /admin instead.
.EXAMPLE
  .\update-pi.ps1
  .\update-pi.ps1 fpvpi.local
  .\update-pi.ps1 192.168.1.50
#>
param(
    [string]$PiHost = "10.42.0.1",
    [string]$PiUser = "pi"
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

$TmpArchive = Join-Path ([System.IO.Path]::GetTempPath()) "fpvfeed-update.tar.gz"
if (Test-Path $TmpArchive) { Remove-Item $TmpArchive -Force }

Write-Host "Packaging FPVFeedShare update (excluding data/, .tools/, .git/)..." -ForegroundColor Cyan
tar -czf $TmpArchive `
    --exclude=".git" `
    --exclude=".tools" `
    --exclude="data" `
    --exclude="dist" `
    --exclude=".venv" `
    --exclude="__pycache__" `
    --exclude=".pytest_cache" `
    src web pi requirements.txt config.default.json README.md

try {
    Write-Host "Uploading to ${PiUser}@${PiHost}..." -ForegroundColor Cyan
    scp $TmpArchive "${PiUser}@${PiHost}:/tmp/fpvfeed-update.tar.gz"
    scp (Join-Path $Root "pi\apply-update.sh") "${PiUser}@${PiHost}:/tmp/fpvfeed-apply-update.sh"

    Write-Host "Applying update and restarting services (keeps all your settings)..." -ForegroundColor Cyan
    ssh "${PiUser}@${PiHost}" "sudo bash /tmp/fpvfeed-apply-update.sh /tmp/fpvfeed-update.tar.gz && rm -f /tmp/fpvfeed-update.tar.gz /tmp/fpvfeed-apply-update.sh"

    Write-Host ""
    Write-Host "Update complete! Refresh http://${PiHost}:8080/admin" -ForegroundColor Green
}
finally {
    if (Test-Path $TmpArchive) { Remove-Item $TmpArchive -Force }
}
