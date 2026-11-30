# Starts the admin dashboard on this machine (native, Windows PowerShell).
# From /admin use Control -> Start to launch the bot.
#   .\start-dashboard.ps1            # this PC only:   http://127.0.0.1:8000/admin
#   .\start-dashboard.ps1 -Lan       # also your phone on the same Wi-Fi (prints the address)
#   .\start-dashboard.ps1 -Port 8001
#   .\start-dashboard.ps1 -ReadOnly -Port 8002   # view only: nothing can be changed through it.
#       It uses DASHBOARD_READONLY_KEY from .env as its login key, if that is set.
# -Lan serves plain HTTP on your network: the dashboard key is sent unencrypted. Use it
# only on a Wi-Fi you trust, and never port-forward it. For access away from home use a
# private tunnel such as Tailscale instead.
param([int]$Port = 8000, [switch]$Lan, [switch]$ReadOnly)
Set-Location $PSScriptRoot
$bind = if ($Lan) { "0.0.0.0" } else { "127.0.0.1" }
if ($Lan) {
    $ip = (Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.IPAddress -match '^(192\.168|10\.|172\.(1[6-9]|2\d|3[01]))\.' -and $_.PrefixOrigin -ne 'WellKnown' } | Select-Object -First 1).IPAddress
    Write-Host "Phone (same Wi-Fi): http://${ip}:$Port/admin" -ForegroundColor Cyan
    Write-Host "Allow Python through Windows Firewall (Private networks only) if asked." -ForegroundColor Yellow
}
# $env: changes outlive the script, so put them back: a later normal start must not stay read-only.
$before = @{ DASHBOARD_READONLY = $env:DASHBOARD_READONLY; DASHBOARD_SECRET_KEY = $env:DASHBOARD_SECRET_KEY }
try {
    if ($ReadOnly) {
        $env:DASHBOARD_READONLY = "1"
        $line = Get-Content "$PSScriptRoot\.env" -ErrorAction SilentlyContinue | Where-Object { $_ -match '^DASHBOARD_READONLY_KEY=.' } | Select-Object -First 1
        if ($line) { $env:DASHBOARD_SECRET_KEY = ($line -split '=', 2)[1].Trim().Trim("'", '"') }
        else { Write-Host "DASHBOARD_READONLY_KEY is not set: using the main dashboard key." -ForegroundColor Yellow }
        Write-Host "READ-ONLY dashboard on port $Port" -ForegroundColor Cyan
    }
    & "$PSScriptRoot\.venv\Scripts\python.exe" -m uvicorn dashboard.app:app --host $bind --port $Port
}
finally {
    foreach ($name in $before.Keys) { [Environment]::SetEnvironmentVariable($name, $before[$name], "Process") }
}
