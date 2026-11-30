<#
.SYNOPSIS
  Schedules the daily NSE job in Windows Task Scheduler: record prices, save forecasts, write a log.

.EXAMPLE
  .\schedule-nse-daily.ps1           # create or update the task
  .\schedule-nse-daily.ps1 -Remove   # delete it

.NOTES
  The task runs as you, without a window and without storing a password, while you are signed in.
  Run this again after moving the folder or changing the computer's time zone.
#>
param([switch]$Remove)

$ErrorActionPreference = "Stop"
$name = "Wamucheha NSE daily"

if ($Remove) {
    Unregister-ScheduledTask -TaskName $name -Confirm:$false
    Write-Host "Removed the task '$name'."
    return
}

# pythonw runs without opening a console window.
$python = Join-Path $PSScriptRoot ".venv\Scripts\pythonw.exe"
if (-not (Test-Path $python)) { throw "Not found: $python. Create the virtual environment first." }

$action = New-ScheduledTaskAction -Execute $python -Argument "-m scripts.run_stock_analysis --daily" `
    -WorkingDirectory $PSScriptRoot

# The market closes at 15:00 and prices are given until 15:30 to settle. The later runs only matter
# if an earlier one failed: once the closing prices are saved they make no request to the NSE feed.
$kenya = [TimeZoneInfo]::FindSystemTimeZoneById("E. Africa Standard Time")
$triggers = foreach ($time in "15:35", "16:35", "20:00") {
    $wall = [DateTime]::SpecifyKind([DateTime]::Today.Add([TimeSpan]::Parse($time)), "Unspecified")
    $local = [TimeZoneInfo]::ConvertTime($wall, $kenya, [TimeZoneInfo]::Local)
    # If the conversion crosses midnight, the weekdays move with it.
    $shift = ($local.Date - $wall.Date).Days
    $days = 1..5 | ForEach-Object { [DayOfWeek](($_ + $shift + 7) % 7) }
    New-ScheduledTaskTrigger -Weekly -DaysOfWeek $days -At $local
}

$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -RunOnlyIfNetworkAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 10)

Register-ScheduledTask -TaskName $name -Action $action -Trigger $triggers -Settings $settings -Force `
    -Description "Records NSE closing prices and saves forecasts (Wamucheha-Bot). Places no orders." | Out-Null

$next = (Get-ScheduledTaskInfo -TaskName $name).NextRunTime
Write-Host "Scheduled '$name'. Next run: $next"
Write-Host "Results are written to data\stocks\nse_daily.log"
