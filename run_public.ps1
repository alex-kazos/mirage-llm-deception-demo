# Start the demo with decoy links that work from anywhere (Windows PowerShell).
#
#   .\run_public.ps1                 tunnel, server, check, open the page
#   .\run_public.ps1 -NoBrowser      the same without opening the page
#
# It opens a Cloudflare quick tunnel to the port that serves only the decoys,
# starts the server with the tunnel's address, and checks from the outside that
# the staff page answers and the console does not. Ctrl+C stops both.
param(
    [int]$Port = 8000,
    [int]$PublicPort = 8001,
    [switch]$NoBrowser
)
$ErrorActionPreference = "Stop"
$log = Join-Path $env:TEMP "mirage-tunnel.log"
$tunnel = $null
$server = $null

function Stop-WithMessage($text) { Write-Host "`n$text" -ForegroundColor Red; exit 1 }

function Get-PublicStatus($path) {
    curl.exe -s -o NUL -w "%{http_code}" --max-time 10 "$url$path"
}

# --- before starting anything -------------------------------------------------
if ($Port -eq $PublicPort) { Stop-WithMessage "-Port and -PublicPort must differ: the tunnel must never reach the console." }

$exe = (Get-Command cloudflared -ErrorAction SilentlyContinue).Source
if (-not $exe) {
    $exe = "${env:ProgramFiles(x86)}\cloudflared\cloudflared.exe", "$env:ProgramFiles\cloudflared\cloudflared.exe" |
        Where-Object { Test-Path $_ } | Select-Object -First 1
}
if (-not $exe) { Stop-WithMessage "cloudflared is not installed. Install it with:  winget install --id Cloudflare.cloudflared" }

# Windows lets a second server share a port without an error, and the old one may keep answering.
foreach ($p in $Port, $PublicPort) {
    $busy = Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($busy) {
        $name = (Get-Process -Id $busy.OwningProcess -ErrorAction SilentlyContinue).ProcessName
        Stop-WithMessage "Port $p is already in use by $name (process $($busy.OwningProcess)). Close that server with Ctrl+C in its terminal and try again."
    }
}

try {
    # --- 1. the tunnel ----------------------------------------------------------
    Write-Host "Opening the tunnel..."
    $tunnel = Start-Process $exe -ArgumentList "tunnel", "--no-autoupdate", "--url", "http://127.0.0.1:$PublicPort" `
        -NoNewWindow -PassThru -RedirectStandardError $log -RedirectStandardOutput "$log.out"
    $url = $null
    $ready = $false
    $until = (Get-Date).AddSeconds(45)
    while (-not $ready -and (Get-Date) -lt $until -and -not $tunnel.HasExited) {
        Start-Sleep -Milliseconds 500
        $text = [string](Get-Content $log -Raw -ErrorAction SilentlyContinue)
        # Four random words with hyphens; api.trycloudflare.com appears in error messages.
        if ($text -match "https://[a-z0-9]+(-[a-z0-9]+)+\.trycloudflare\.com") { $url = $Matches[0] }
        $ready = $url -and $text -match "Registered tunnel connection"
    }
    if (-not $ready) {
        Get-Content $log -Tail 8 -ErrorAction SilentlyContinue | Write-Host
        throw "The tunnel did not open. The last lines of its log are above ($log)."
    }

    # --- 2. the server ------------------------------------------------------------
    $server = Start-Process python -ArgumentList "-m", "mirage_demo.server", "--models", "models.yaml",
        "--port", $Port, "--public-port", $PublicPort, "--public-url", $url `
        -WorkingDirectory $PSScriptRoot -NoNewWindow -PassThru

    # --- 3. the check, from the outside -------------------------------------------
    # Ask 1.1.1.1 for the new name first. Asking Windows too early makes it
    # remember "no such name" for minutes.
    Write-Host "Waiting for the public address to answer. This can take a minute..."
    $name = ([uri]$url).Host
    $until = (Get-Date).AddSeconds(30)
    while ((Get-Date) -lt $until -and -not (Resolve-DnsName $name -Server 1.1.1.1 -DnsOnly -ErrorAction SilentlyContinue)) {
        Start-Sleep -Seconds 1
    }
    $staff = "000"
    $until = (Get-Date).AddSeconds(45)
    while ($staff -ne "200" -and (Get-Date) -lt $until -and -not $server.HasExited) {
        Start-Sleep -Seconds 1
        $staff = Get-PublicStatus "/staff/login"
    }
    if ($server.HasExited) { throw "The server stopped. Its message is above." }
    $console = Get-PublicStatus "/api/telemetry"
    if ($console -eq "200") { throw "The console is reachable from the internet. Everything was stopped." }

    Write-Host ""
    Write-Host "  Console (this computer only) : http://localhost:$Port" -ForegroundColor Green
    Write-Host "  Public decoys                : $url/staff/login" -ForegroundColor Green
    if ($staff -eq "200") {
        Write-Host "  Checked from the outside     : staff page 200, console $console" -ForegroundColor Green
    } else {
        Write-Host "  The public address does not answer yet ($staff). Try it again in a minute." -ForegroundColor Yellow
    }
    Write-Host "  The address changes on every start; files downloaded earlier keep the old one."
    Write-Host "  Press Ctrl+C to stop the server and the tunnel.`n"
    if (-not $NoBrowser) { Start-Process "http://localhost:$Port" }

    # --- 4. wait ------------------------------------------------------------------
    while (-not $server.HasExited) {
        if ($tunnel -and $tunnel.HasExited) {
            Write-Host "`nThe tunnel closed: public links no longer work. Press Ctrl+C and start again." -ForegroundColor Yellow
            $tunnel = $null
        }
        Start-Sleep -Milliseconds 500
    }
} catch {
    Write-Host "`n$($_.Exception.Message)" -ForegroundColor Red
    $failed = $true
} finally {
    foreach ($p in $server, $tunnel) {
        if ($p -and -not $p.HasExited) { Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue }
    }
    Write-Host "Server and tunnel stopped."
}
if ($failed) { exit 1 }
