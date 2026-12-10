# Point https://vkdigital.tipturbroadband.in back at the LIVE app (port 8800).
# Demo stays available at https://demo.tipturbroadband.in/

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$Config = Join-Path $env:USERPROFILE ".cloudflared\config.yml"
$Cloudflared = @(
    "C:\Program Files (x86)\cloudflared\cloudflared.exe",
    "C:\Program Files\cloudflared\cloudflared.exe"
) | Where-Object { Test-Path $_ } | Select-Object -First 1

if (-not (Test-Path $Config)) { throw "Missing $Config" }
if (-not $Cloudflared) { throw "cloudflared.exe not found" }

$liveUp = Get-NetTCPConnection -LocalPort 8800 -State Listen -ErrorAction SilentlyContinue
if (-not $liveUp) {
    throw "Live app is not on :8800. Start it first (start_on_boot.ps1 or run.py)."
}

$yaml = @"
tunnel: 2b959128-e124-40ec-837e-4518a1844e08
credentials-file: C:\Users\A1\.cloudflared\2b959128-e124-40ec-837e-4518a1844e08.json

ingress:
  - hostname: vkdigital.tipturbroadband.in
    service: http://localhost:8800
  - hostname: demo.tipturbroadband.in
    service: http://localhost:8801
  - service: http_status:404
"@
Set-Content -Path $Config -Value $yaml -Encoding UTF8

Write-Host "Restarting Cloudflare tunnel ..."
Get-Process -Name cloudflared -ErrorAction SilentlyContinue | Stop-Process -Force
Start-Sleep -Seconds 2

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
Write-Host "LIVE is back on the public URL:"
Write-Host "  https://vkdigital.tipturbroadband.in/"
Write-Host ""
Write-Host "Demo (if running) remains at:"
Write-Host "  https://demo.tipturbroadband.in/   (demo / demo123)"
Write-Host ""
