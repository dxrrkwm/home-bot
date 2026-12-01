# the laptop agent's watchdog tasks, run once elevated (S4U needs admin):
#   "<Task> (boot)"  at startup and every 3 min, before anyone logs on: session 0, S4U, no password
#   "<Task>"         at logon and every 3 min in the user's session (wscript, no window flashes)
# watchdog.ps1 -PreferUser keeps one agent, in the user's session when there is one
param(
    [string]$Dir = (Split-Path $PSScriptRoot),
    [string]$Python = "$env:LOCALAPPDATA\Programs\Python\Python313\python.exe",
    [string]$User = "$env:USERDOMAIN\$env:USERNAME",
    [string]$Task = "EcoMode bot watchdog"
)
$ErrorActionPreference = "Stop"
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 2) -MultipleInstances IgnoreNew
$every = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 3)

$boot = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$Dir\watchdog.ps1`" -Python `"$Python`" -PreferUser"
Register-ScheduledTask -TaskName "$Task (boot)" -Action $boot -Trigger @((New-ScheduledTaskTrigger -AtStartup), $every) `
    -Principal (New-ScheduledTaskPrincipal -UserId $User -LogonType S4U -RunLevel Limited) -Settings $settings -Force | Out-Null

$logon = New-ScheduledTaskAction -Execute "wscript.exe" -Argument "`"$Dir\watchdog.vbs`""
Register-ScheduledTask -TaskName $Task -Action $logon -Trigger @((New-ScheduledTaskTrigger -AtLogOn -User $User), $every) `
    -Principal (New-ScheduledTaskPrincipal -UserId $User -LogonType Interactive -RunLevel Limited) -Settings $settings -Force | Out-Null
