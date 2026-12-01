# restart bot if it is dead, hung (no heartbeat) or eats too much memory.
# -PreferUser (the laptop agent): it runs before anyone logs on, in session 0, and moves to the user's
# session when they log on: idle time, modes and hotkeys need the desktop. two tasks call this, one per session
param([string]$Python, [switch]$PreferUser)
$dir = $PSScriptRoot
$python = if ($Python) { $Python } elseif ($env:HOME_BOT_PYTHON) { $env:HOME_BOT_PYTHON } else { "$env:LOCALAPPDATA\Programs\Python\Python313\python.exe" }
function Write-Log($m) { Add-Content "$dir\bot.log" "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') watchdog: $m" -Encoding utf8 }

# only this bot: other python apps on the pc may have their own bot.py (the hub pc runs a game server bot)
$script = "$dir\bot.py"
$bot = Get-CimInstance Win32_Process -Filter "Name like 'python%'" |
    ? { $_.CommandLine -and ($_.CommandLine.Contains($script) -or $_.CommandLine -match '\sbot\.py\s*$') }

if ($PreferUser) {
    $here = (Get-Process -Id $PID).SessionId
    $user = Get-CimInstance Win32_Process -Filter "Name = 'explorer.exe'" |
        ? { $_.SessionId -gt 0 -and (Invoke-CimMethod -InputObject $_ -MethodName GetOwner).User -eq $env:USERNAME } |
        Select-Object -First 1
    $want = if ($user) { $user.SessionId } else { 0 }
    $wrong = @($bot | ? SessionId -ne $want)
    if ($wrong) {
        Write-Log "agent moves from session $($wrong[0].SessionId) to $want"
        $wrong | % { Stop-Process -Id $_.ProcessId -Force -ea 0 }
        Start-Sleep 2
        $bot = @($bot | ? SessionId -eq $want)
    }
    if ($here -ne $want) { exit }  # the watchdog of the other session starts it there
}

if ($bot) {
    $hb = Get-Item "$dir\heartbeat.txt" -ea 0
    $age = if ($hb) { ((Get-Date) - $hb.LastWriteTime).TotalMinutes } else { 0 }
    $mem = ($bot | Measure-Object PrivatePageCount -Sum).Sum / 1MB
    if ($age -lt 6 -and $mem -lt 500 -and @($bot).Count -eq 1) { exit }
    Write-Log ("restart: heartbeat {0:n0} min, {1:n0} MB, copies {2}" -f $age, $mem, @($bot).Count)
    $bot | % { Stop-Process -Id $_.ProcessId -Force -ea 0 }
    Start-Sleep 2
} elseif (-not $wrong) {
    Write-Log "bot was dead, restarting"
}
if ((Get-Item "$dir\bot_err.log" -ea 0).Length -gt 0) { Copy-Item "$dir\bot_err.log" "$dir\bot_err_$(Get-Date -Format yyyyMMdd_HHmm).log" }
Start-Process $python -ArgumentList '-X','faulthandler',"`"$script`"" -WorkingDirectory $dir -WindowStyle Hidden -RedirectStandardError "$dir\bot_err.log" -RedirectStandardOutput "$dir\bot_out.log"
