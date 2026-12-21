<#
.SYNOPSIS
  One-command Windows launcher for FPVFeedShare (downloads MediaMTX locally if missing,
  starts MediaMTX + FastAPI server, and stops MediaMTX cleanly on Ctrl+C).
#>
$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

$MtxVer = "v1.11.3"
$MtxDir = Join-Path $Root ".tools\mediamtx"
$MtxExe = Join-Path $MtxDir "mediamtx.exe"
$MtxCfg = Join-Path $Root "pi\mediamtx.yml"

if (-not (Test-Path $MtxExe)) {
    Write-Host "Downloading MediaMTX $MtxVer for Windows..." -ForegroundColor Cyan
    New-Item -ItemType Directory -Force -Path $MtxDir | Out-Null
    $ZipPath = Join-Path $MtxDir "mediamtx.zip"
    $Url = "https://github.com/bluenviron/mediamtx/releases/download/$MtxVer/mediamtx_${MtxVer}_windows_amd64.zip"
    Invoke-WebRequest -Uri $Url -OutFile $ZipPath -UseBasicParsing
    Expand-Archive -Path $ZipPath -DestinationPath $MtxDir -Force
    Remove-Item $ZipPath -Force
}

Write-Host "Starting MediaMTX..." -ForegroundColor Cyan
$MtxProc = Start-Process -FilePath $MtxExe -ArgumentList @($MtxCfg) -PassThru -NoNewWindow

try {
    # Wait up to ~5s for MediaMTX RTSP port 8554
    for ($i = 0; $i -lt 25; $i++) {
        $listening = $false
        try {
            $client = New-Object System.Net.Sockets.TcpClient
            $ar = $client.BeginConnect("127.0.0.1", 8554, $null, $null)
            if ($ar.AsyncWaitHandle.WaitOne(200)) {
                $client.EndConnect($ar)
                $listening = $true
            }
            $client.Close()
        } catch {}
        if ($listening) { break }
        Start-Sleep -Milliseconds 200
    }

    $LanIp = (Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object { $_.IPAddress -notlike "127.*" -and $_.IPAddress -notlike "169.254.*" } |
        Select-Object -First 1 -ExpandProperty IPAddress)

    Write-Host ""
    Write-Host "FPVFeedShare is running:" -ForegroundColor Green
    Write-Host "  Local       : http://127.0.0.1:8080/  (/hdmi, /admin)"
    if ($LanIp) {
        Write-Host "  LAN / Wi-Fi : http://${LanIp}:8080/  (/hdmi, /admin)" -ForegroundColor Yellow
    }
    Write-Host "  Note: If phones cannot connect on Windows, allow ports in an Admin PowerShell:"
    Write-Host "    New-NetFirewallRule -DisplayName 'FPVFeedShare' -Direction Inbound -Action Allow -Protocol TCP -LocalPort 8080,8189; New-NetFirewallRule -DisplayName 'FPVFeedShare UDP' -Direction Inbound -Action Allow -Protocol UDP -LocalPort 8189" -ForegroundColor DarkGray
    Write-Host "Press Ctrl+C to stop both MediaMTX and the server."
    Write-Host ""

    python -m src.server --host 0.0.0.0 --port 8080
}
finally {
    if ($MtxProc -and -not $MtxProc.HasExited) {
        Write-Host "Stopping MediaMTX..." -ForegroundColor Cyan
        Stop-Process -Id $MtxProc.Id -Force -ErrorAction SilentlyContinue
    }
}
