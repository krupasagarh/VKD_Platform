# Point https://vkdigital.tipturbroadband.in at the Hathway DEMO (port 8801).
# Live app keeps running on :8800 but is hidden from the public URL until you switch back.
#
#   powershell -ExecutionPolicy Bypass -File .\scripts\show_demo_on_vkdigital.ps1
#   powershell -ExecutionPolicy Bypass -File .\scripts\show_live_on_vkdigital.ps1

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$Config = Join-Path $env:USERPROFILE ".cloudflared\config.yml"
$Cloudflared = @(
    "C:\Program Files (x86)\cloudflared\cloudflared.exe",
    "C:\Program Files\cloudflared\cloudflared.exe"
) | Where-Object { Test-Path $_ } | Select-Object -First 1
$Python = (Get-Command python -ErrorAction SilentlyContinue).Source
$DemoDb = Join-Path $Root "data\vk_platform_demo.db"

if (-not (Test-Path $Config)) { throw "Missing $Config" }
if (-not $Cloudflared) { throw "cloudflared.exe not found" }
if (-not (Test-Path $DemoDb)) {
    throw "Demo DB missing. Run first: python scripts/seed_hathway_demo.py --reset"
}

# Ensure demo is listening on 8801.
$demoUp = Get-NetTCPConnection -LocalPort 8801 -State Listen -ErrorAction SilentlyContinue
if (-not $demoUp) {
    Write-Host "Starting demo on :8801 ..."
    $log = Join-Path $Root "data\app-8801.log"
    $cmd = "`"`"$Python`" run_demo.py >> `"$log`" 2>&1`""
    Start-Process -FilePath "cmd.exe" -ArgumentList @("/c", $cmd) -WorkingDirectory $Root -WindowStyle Hidden
    for ($i = 0; $i -lt 20; $i++) {
        Start-Sleep -Seconds 1
        if (Get-NetTCPConnection -LocalPort 8801 -State Listen -ErrorAction SilentlyContinue) { break }
    }
}
try {
    $code = (Invoke-WebRequest -UseBasicParsing "http://127.0.0.1:8801/login" -TimeoutSec 10).StatusCode
    if ($code -ne 200) { throw "demo /login returned $code" }
} catch {
    throw ("Demo is not answering on :8801 - " + $_.Exception.Message)
}

$yaml = @"
tunnel: 2b959128-e124-40ec-837e-4518a1844e08
credentials-file: C:\Users\A1\.cloudflared\2b959128-e124-40ec-837e-4518a1844e08.json

ingress:
  # PUBLIC demo for the operator walkthrough (same vkdigital URL).
  - hostname: vkdigital.tipturbroadband.in
    service: http://localhost:8801
  # Always-on alternate demo host (works even when live is on the main URL).
  - hostname: demo.tipturbroadband.in
    service: http://localhost:8801
  - service: http_status:404
"@
Set-Content -Path $Config -Value $yaml -Encoding UTF8

Write-Host "Restarting Cloudflare tunnel ..."
Get-Process -Name cloudflared -ErrorAction SilentlyContinue | Stop-Process -Force
Start-Sleep -Seconds 2

# Same edge-IP workaround as start_on_boot.ps1
$ips = @()
foreach ($h in "region1.v2.argotunnel.com", "region2.v2.argotunnel.com") {
    foreach ($server in "1.1.1.1", "8.8.8.8") {
        $found = Resolve-DnsName $h -Type A -Server $server -ErrorAction SilentlyContinue |
            Where-Object { $_.IPAddress } | Select-Object -ExpandProperty IPAddress -First 2
        if ($found) { $ips += $found; break }
    }
}
$edgeArgs = ($ips | ForEach-Object { "--edge $($_):7844" }) -join " "
$tunLog = Join-Path $Root "data\cloudflared.log"
$tunCmd = if ($edgeArgs) {
    "`"`"$Cloudflared`" tunnel $edgeArgs run vk-platform >> `"$tunLog`" 2>&1`""
} else {
    "`"`"$Cloudflared`" tunnel run vk-platform >> `"$tunLog`" 2>&1`""
}
Start-Process -FilePath "cmd.exe" -ArgumentList @("/c", $tunCmd) -WorkingDirectory $Root -WindowStyle Hidden
Start-Sleep -Seconds 5

Write-Host ""
Write-Host "DEMO is now on the public URL:"
Write-Host "  https://vkdigital.tipturbroadband.in/"
Write-Host "  Login: demo / demo123"
Write-Host ""
Write-Host "Live app is still on this PC at http://127.0.0.1:8800 (not on the public URL)."
Write-Host "When finished, switch back with:"
Write-Host "  powershell -ExecutionPolicy Bypass -File .\scripts\show_live_on_vkdigital.ps1"
Write-Host ""
