<#
.SYNOPSIS
  Starts the bots under keep-alive.ps1 every time you sign in to Windows, so they return after a reboot.

.EXAMPLE
  .\install-startup.ps1                      # engine, plus the gold bot in dry-run (no orders)
  .\install-startup.ps1 -GoldSendOrders      # gold bot sends orders (it refuses non-demo accounts)
  .\install-startup.ps1 -Bots engine         # one bot only; also removes the other's task
  .\install-startup.ps1 -Remove              # delete the tasks; running bots are not affected

.NOTES
  Installing starts nothing: the first start is your next sign-in. The engine's order mode comes
  from .env. MT5 needs your desktop session, so nothing runs until you sign in: after a reboot,
  sign in (or set up automatic sign-in), then disconnect Remote Desktop without signing out.
  Stop any copy you started by hand first, and run this again if you move the folder.
#>
param(
    [ValidateSet("engine", "gold")][string[]]$Bots = @("engine", "gold"),
    [switch]$GoldSendOrders,
    [switch]$Remove
)

$ErrorActionPreference = "Stop"
$script = Join-Path $PSScriptRoot "keep-alive.ps1"
if (-not $Remove -and -not (Test-Path (Join-Path $PSScriptRoot ".venv\Scripts\python.exe"))) {
    throw "No virtual environment in $PSScriptRoot. Create it first."
}

foreach ($bot in "engine", "gold") {
    $name = "Wamucheha keep-alive $bot"
    if ($Remove -or $Bots -notcontains $bot) {
        if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
            Unregister-ScheduledTask -TaskName $name -Confirm:$false
            Write-Host "Removed the task '$name'."
        }
        continue
    }
    $arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$script`" -Bot $bot -AtStartup"
    if ($bot -eq "gold" -and $GoldSendOrders) { $arguments += " -SendOrders" }
    $action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $arguments -WorkingDirectory $PSScriptRoot
    $user = "$env:USERDOMAIN\$env:USERNAME"
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
    $trigger.Delay = "PT1M"     # let the network come up
    # No time limit: the default would end the bot after three days.
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero)
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
    Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings `
        -Principal $principal -Force | Out-Null
    $mode = if ($bot -eq "engine") { "order mode from .env" }
            elseif ($GoldSendOrders) { "SENDS ORDERS (demo accounts only)" } else { "dry-run" }
    Write-Host "Installed the task '$name' ($mode). It starts at your next sign-in."
}
