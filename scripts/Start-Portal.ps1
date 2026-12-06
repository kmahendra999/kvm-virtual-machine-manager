# Keeps the portal running on this Windows machine: starts Docker Desktop when it is not running, waits for it,
# then makes sure the portal (and the public link, when it is set up) are up. Safe to run as often as you like.
# Install-AutoStart.ps1 runs it at sign-in and every 2 minutes.
$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent $PSScriptRoot
$log = Join-Path $env:LOCALAPPDATA 'kvm-portal-autostart.log'
function Write-Log($text) {
    "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')  $text" | Add-Content -Path $log -Encoding utf8
    if ((Get-Item $log).Length -gt 1MB) { Get-Content $log -Tail 500 | Set-Content $log -Encoding utf8 }
}

docker info --format '{{.ServerVersion}}' 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) {
    if (-not (Get-Process 'Docker Desktop' -ErrorAction SilentlyContinue)) {
        Write-Log 'Docker Desktop was not running: starting it'
        Start-Process "$env:ProgramFiles\Docker\Docker\Docker Desktop.exe"
    }
    for ($i = 0; $i -lt 60; $i++) {
        Start-Sleep 5
        docker info --format '{{.ServerVersion}}' 2>$null | Out-Null
        if ($LASTEXITCODE -eq 0) { break }
    }
    if ($LASTEXITCODE -ne 0) { Write-Log 'Docker did not come up within 5 minutes'; exit 1 }
    Write-Log 'Docker is up'
}

# Keep the portal and its Cloudflare quick tunnel up.
$files = @('-f', (Join-Path $root 'docker-compose.yml'), '-f', (Join-Path $root 'docker-compose.tunnel.yml'))

$running = docker ps --format '{{.Names}}'
if (-not ($running -contains 'kvm-portal') -or -not ($running -contains 'kvm-tunnel')) {
    Write-Log 'Starting the portal and its tunnel'
    docker compose --project-name kvm --project-directory $root @files up -d --no-build 2>&1 | ForEach-Object { Write-Log "  $_" }
}

# The fixed workers.dev address (cloudflare\forwarder) forwards to the quick tunnel's current random address.
# When that address has changed (the tunnel restarted), deploy the forwarder again pointing at the new one.
$forwarder = Join-Path $root 'cloudflare\forwarder'
$pushed = Join-Path $env:LOCALAPPDATA 'kvm-portal-forwarder.txt'
if (Test-Path (Join-Path $forwarder 'node_modules\wrangler')) {
    $current = (docker logs kvm-tunnel 2>&1 | Select-String -Pattern 'https://[a-z0-9-]+\.trycloudflare\.com' -AllMatches |
        ForEach-Object { $_.Matches.Value } | Select-Object -Last 1)
    $last = if (Test-Path $pushed) { (Get-Content $pushed -Raw).Trim() } else { '' }
    if ($current -and $current -ne $last) {
        $ready = $false
        for ($i = 0; $i -lt 12 -and -not $ready; $i++) {      # a new quick tunnel takes a little while to answer
            try { $ready = (Invoke-WebRequest "$current/api/auth/status" -UseBasicParsing -TimeoutSec 10).StatusCode -eq 200 } catch { Start-Sleep 5 }
        }
        if ($ready) {
            Push-Location $forwarder
            $out = & npx.cmd wrangler deploy --var "ORIGIN:$current" 2>&1 | Out-String
            $ok = $LASTEXITCODE -eq 0
            Pop-Location
            if ($ok) {
                Set-Content -Path $pushed -Value $current -Encoding ascii
                Write-Log "Fixed address now forwards to $current"
            } else {
                Write-Log "Could not update the fixed address: $(($out -split "`n" | Select-String -Pattern 'ERROR|error' | Select-Object -First 3) -join ' ')"
            }
        } else {
            Write-Log "The new quick tunnel address $current does not answer yet; trying again next time"
        }
    }
}
