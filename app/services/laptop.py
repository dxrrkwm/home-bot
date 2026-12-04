# the laptop itself: mains or battery, windows power plan, normal / eco / min modes (eco.ps1 next to the bot)
import ctypes
import os
import re
import subprocess

from app.paths import ECO_PS1
from app.services import presence

SAVER_GUID = "637dba06-ebd6-4e7a-9933-1fe199f85bbb"
MIN_GUID = "b0710000-5eed-4e1e-9a1a-000000000001"  # made by eco.ps1 -Mode min
NO_WINDOW = 0x08000000


class SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", ctypes.c_byte),
        ("BatteryFlag", ctypes.c_byte),
        ("BatteryLifePercent", ctypes.c_byte),
        ("SystemStatusFlag", ctypes.c_byte),
        ("BatteryLifeTime", ctypes.c_ulong),
        ("BatteryFullLifeTime", ctypes.c_ulong),
    ]


class DEVMODE(ctypes.Structure):
    _fields_ = [
        ("dmDeviceName", ctypes.c_wchar * 32),
        ("dmSpecVersion", ctypes.c_ushort),
        ("dmDriverVersion", ctypes.c_ushort),
        ("dmSize", ctypes.c_ushort),
        ("dmDriverExtra", ctypes.c_ushort),
        ("dmFields", ctypes.c_ulong),
        ("_pos", ctypes.c_long * 4),
        ("dmColor", ctypes.c_short),
        ("dmDuplex", ctypes.c_short),
        ("dmYResolution", ctypes.c_short),
        ("dmTTOption", ctypes.c_short),
        ("dmCollate", ctypes.c_short),
        ("dmFormName", ctypes.c_wchar * 32),
        ("dmLogPixels", ctypes.c_ushort),
        ("dmBitsPerPel", ctypes.c_ulong),
        ("dmPelsWidth", ctypes.c_ulong),
        ("dmPelsHeight", ctypes.c_ulong),
        ("dmDisplayFlags", ctypes.c_ulong),
        ("dmDisplayFrequency", ctypes.c_ulong),
        ("_rest", ctypes.c_ulong * 8),
    ]


def power() -> tuple[bool, int | None]:
    s = SYSTEM_POWER_STATUS()
    ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(s))
    pct = s.BatteryLifePercent & 0xFF
    return s.ACLineStatus == 1, (pct if pct <= 100 else None)


def refresh_hz() -> int:
    d = DEVMODE()
    d.dmSize = ctypes.sizeof(DEVMODE)
    ctypes.windll.user32.EnumDisplaySettingsW(None, -1, ctypes.byref(d))
    return d.dmDisplayFrequency


def active_plan() -> tuple[str, str]:
    out = subprocess.run(
        ["powercfg", "/getactivescheme"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        creationflags=NO_WINDOW,
        timeout=20,
    ).stdout
    m = re.search(r"GUID:\s*([0-9a-f-]+)\s*\((.*)\)", out)
    return (m.group(1), m.group(2)) if m else ("", "?")


def mode() -> str:
    guid = active_plan()[0]
    return "min" if guid == MIN_GUID else "eco" if guid == SAVER_GUID else "normal"


def is_eco() -> bool:
    # min saves even more, for the automatic switches it counts as eco
    return mode() != "normal"


def _powershell(*args: str, timeout: int) -> None:
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", *args],
        stdin=subprocess.DEVNULL,  # the bot's own stdin can be the agent's pipe
        creationflags=NO_WINDOW,
        timeout=timeout,
    )


# windows keeps the plan's brightness on the slider, but after a boot, a wake up or a plan switch
# while the screen was off the panel may stay at another level until the slider moves: move it for the user
BRIGHTNESS_PS = """
Start-Sleep -Seconds {wait}
$m = Get-CimInstance -Namespace root/wmi -ClassName WmiMonitorBrightnessMethods -ErrorAction Stop | Select-Object -First 1
$b = (Get-CimInstance -Namespace root/wmi -ClassName WmiMonitorBrightness | Select-Object -First 1).CurrentBrightness
$near = if ($b -gt 0) {{ $b - 1 }} else {{ 1 }}
Invoke-CimMethod -InputObject $m -MethodName WmiSetBrightness -Arguments @{{Timeout = 0; Brightness = [byte]$near}} | Out-Null
Start-Sleep -Milliseconds 300
Invoke-CimMethod -InputObject $m -MethodName WmiSetBrightness -Arguments @{{Timeout = 0; Brightness = [byte]$b}} | Out-Null
"""


def fix_brightness(wait: int = 0) -> None:
    if user_session():  # no screen of the user's own before the logon
        _powershell("-Command", BRIGHTNESS_PS.format(wait=wait), timeout=30 + wait)


def run_mode(mode: str) -> None:
    _powershell("-File", str(ECO_PS1), "-Mode", mode, timeout=150)
    if mode != "min":
        fix_brightness(wait=2)  # eco.ps1 has just woken the screen up


class LUID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("LowPart", ctypes.c_ulong), ("HighPart", ctypes.c_long), ("Attributes", ctypes.c_ulong)]


class TOKEN_PRIVILEGES(ctypes.Structure):
    _fields_ = [("PrivilegeCount", ctypes.c_ulong), ("Privileges", LUID_AND_ATTRIBUTES)]


def _allow_sleep() -> None:
    # SetSuspendState needs the shutdown privilege switched on in the process token
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    token = ctypes.c_void_p()
    advapi.OpenProcessToken(ctypes.c_void_p(-1), 0x20 | 0x8, ctypes.byref(token))  # this process: adjust | query
    priv = TOKEN_PRIVILEGES(1, LUID_AND_ATTRIBUTES(0, 0, 2))  # enabled
    advapi.LookupPrivilegeValueW(None, "SeShutdownPrivilege", ctypes.byref(priv.Privileges))
    advapi.AdjustTokenPrivileges(token, False, ctypes.byref(priv), 0, None, None)
    err = ctypes.get_last_error()
    ctypes.windll.kernel32.CloseHandle(token)
    if err:
        raise OSError(f"SeShutdownPrivilege: {err}")


def suspend(wake_after: int | None = None) -> None:
    # sleep (S3), the laptop takes about 1-2 W instead of ~30; with wake_after it wakes up by itself
    # (wake timers are allowed on mains, and the station counts as mains). returns once it is awake again
    kernel = ctypes.windll.kernel32
    timer = None
    if wake_after:
        timer = kernel.CreateWaitableTimerW(None, True, None)
        due = ctypes.c_int64(-int(wake_after) * 10_000_000)  # relative, in 100 ns
        kernel.SetWaitableTimer(timer, ctypes.byref(due), 0, None, None, True)
    _allow_sleep()
    try:
        if not ctypes.windll.powrprof.SetSuspendState(False, False, False):
            raise OSError(f"SetSuspendState: {ctypes.GetLastError()}")
    finally:
        if timer:
            kernel.CancelWaitableTimer(timer)
            kernel.CloseHandle(timer)


def keep_awake(on: bool) -> None:
    # after waking up by the timer windows sleeps again in ~2 min unless someone needs the system
    flags = 0x80000000 | (0x1 if on else 0)  # continuous | system required
    ctypes.windll.kernel32.SetThreadExecutionState(flags)


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]


def user_session() -> bool:
    # session 0: started at boot before anyone logged on, no desktop and no input to measure
    sid = ctypes.c_ulong()
    ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(sid))
    return sid.value != 0


def last_input() -> int:
    # a tick count that changes with every key or mouse input
    info = LASTINPUTINFO(ctypes.sizeof(LASTINPUTINFO), 0)
    ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info))
    return info.dwTime


def idle_sec() -> int | None:
    # since the last key or mouse input in this session, None when there is no user session
    if not user_session():
        return None
    return (ctypes.windll.kernel32.GetTickCount() - last_input()) // 1000


def snapshot() -> dict:
    ac, pct = power()
    guid, plan = active_plan()
    m = "min" if guid == MIN_GUID else "eco" if guid == SAVER_GUID else "normal"
    return {
        "ac": ac,
        "pct": pct,
        "eco": m != "normal",
        "mode": m,
        "plan": plan,
        "hz": refresh_hz(),
        "idle": idle_sec(),
        "phone": presence.ago(),
    }
