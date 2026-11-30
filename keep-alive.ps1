# Keeps one bot running on Windows: restarts it after a crash, a dropped terminal or a
# dashboard "Restart" of the engine. It ends when the bot exits cleanly (code 0), which is
# what Stop and the kill switch do, so it never undoes a deliberate stop.
#   .\keep-alive.ps1 -Bot gold                 # daily gold bot, dry-run (no orders)
#   .\keep-alive.ps1 -Bot gold -SendOrders     # real orders; the bot refuses non-demo accounts
#   .\keep-alive.ps1 -Bot engine               # 15-minute engine (mode comes from .env)
#   .\install-startup.ps1                      # start both again after every sign-in (reboots)
# Run one window per bot, and start each bot only this way: a Stop or Restart from the
# dashboard ends this supervision, and a bot started from the dashboard is not supervised.
param(
    [Parameter(Mandatory)][ValidateSet("gold", "engine")][string]$Bot,
    [switch]$SendOrders,
    [switch]$AtStartup   # used by the logon task: a bot you stopped on purpose stays stopped
)
Set-Location $PSScriptRoot
$python = "$PSScriptRoot\.venv\Scripts\python.exe"
if (-not (Test-Path $python)) { throw "No virtual environment at $python" }
New-Item -ItemType Directory -Force "$PSScriptRoot\data\logs" | Out-Null
$stopped = "$PSScriptRoot\data\logs\keep-alive-$Bot.stopped"
if ($AtStartup -and (Test-Path $stopped)) {
    Write-Host "$Bot was stopped on purpose, so it is not started. Run .\keep-alive.ps1 -Bot $Bot to start it again."
    return
}
Remove-Item $stopped -ErrorAction SilentlyContinue
$env:PYTHONUTF8 = "1"   # redirected output would otherwise fail on non-ASCII characters

if ($Bot -eq "gold") {
    $arguments = "scripts\run_fx_trend_bot.py"
    if ($SendOrders) { $arguments += " --send-orders" }
    $log = "data\logs\fx_trend_console.log"
}
else {
    $arguments = "main.py"
    $log = "data\logs\engine_stdout.log"
}

$delay = 10
while ($true) {
    Write-Host "$(Get-Date -Format s) starting $Bot (output: $log)"
    $began = Get-Date
    # cmd does the redirect: it keeps the log as plain bytes in every PowerShell version.
    cmd /c "`"$python`" -u $arguments >> `"$log`" 2>&1"
    $code = $LASTEXITCODE
    if ($code -eq 0) {
        Set-Content $stopped (Get-Date -Format s)
        Write-Host "$(Get-Date -Format s) $Bot stopped on purpose; not restarting."
        break
    }
    # Back off while it keeps failing; start over after a healthy run.
    if (((Get-Date) - $began).TotalMinutes -ge 10 -or $code -eq 3) { $delay = 10 }
    Write-Host "$(Get-Date -Format s) $Bot exited with code $code; restarting in $delay s" -ForegroundColor Yellow
    Start-Sleep -Seconds $delay
    $delay = [Math]::Min($delay * 2, 300)
}
