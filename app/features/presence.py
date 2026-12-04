# the phone left the home wi-fi: the laptop goes to min and the lamp off; back home: all of it as it was.
# away longer (or without light at once) the laptop sleeps and wakes up now and then to look for the phone.
# "вдома вимк" / "вдома увімк" switches it off and on, "сон ноута 30 | 1 год | вимк" sets the sleep
import datetime as dt
import json
import re
import threading
import time

from app import config, devices
from app.features import laptop, light, station
from app.log import log
from app.paths import ROOT
from app.services import sleepmode
from app.telegram import Ctx

STATE = ROOT / "presence_state.json"
AWAY_SEC = 10 * 60  # android drops off the wi-fi for a few minutes now and then
BACK_SEC = 90
SLEEP_MIN = 0  # away this long: the laptop sleeps; off by default, "сон ноута 30" turns it on (away_sleep)
WAKE_MIN = 30  # it wakes up this often to look for the phone, config.json "away_wake"
ASK_AGAIN_SEC = 5 * 60  # the laptop is seen awake and nobody at it: ask it to sleep again
SLEEP_RE = re.compile(r"^(сон ноута|сон ноуту|сон ноутбука)\s*(.*)$", re.I)

_busy = threading.Lock()


def _load() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save(s: dict) -> None:
    STATE.write_text(json.dumps(s), encoding="utf-8")


def slept() -> bool:
    s = _load()
    return bool(s.get("away") and s.get("slept"))


def enabled(cfg: dict) -> bool:
    return cfg.get("presence", True)


def status() -> str:
    s, ago = _load(), devices.phone_ago()
    if not enabled(config.load()):
        return "🏠 Автоматика «пішов / прийшов» вимкнена. Увімкнути: вдома увімк"
    if ago is None:
        return "🏠 Не бачу, чи телефон удома: ноут не на зв'язку або не вказаний phone_mac."
    if s.get("away"):
        slept = " Ноут спить і раз у раз прокидається глянути." if s.get("slept") else ""
        return f"🚶 Тебе немає вдома з {dt.datetime.fromtimestamp(s['since']):%H:%M}.{slept}"
    return "🏠 Ти вдома."


def _leave(ctx: Ctx) -> None:
    lamp_on = False
    try:
        lamp_on = bool(light.with_lamp(lambda lamp: lamp.state()).get("on"))
        if lamp_on:
            light.with_lamp(lambda lamp: lamp.power(False))
    except Exception as e:
        log(f"пішов, лампа: {e!r}")
    to_min = devices.mode() != "min" and devices.switch("min")
    _save({"away": True, "since": time.time(), "lamp": lamp_on, "min": to_min})
    done = [x for x, ok in (("лампу вимкнув", lamp_on), ("ноут у «Мінімумі»", to_min)) if ok]
    if done:
        ctx.send("🚶 Телефон пішов з дому — " + ", ".join(done) + ".")


def _sleep_min(cfg: dict) -> int:
    return int(cfg.get("away_sleep", SLEEP_MIN))


def _sleep(ctx: Ctx) -> None:
    # asked again while it already sleeps the agent says no: only a restarted agent starts over, quietly
    s = _load()
    wake = int(ctx.cfg.get("away_wake", WAKE_MIN))
    _save({**s, "asked": time.time()})
    try:
        if not devices.away_sleep(wake):
            return
    except Exception as e:
        log(f"пішов, сон ноута: {e!r}")
        return
    _save({**s, "asked": time.time(), "slept": s.get("slept") or time.time()})
    if s.get("slept"):
        return
    ctx.send(
        f"💤 Тебе нема — приспав ноут (≈ 30 Вт → 1–2 Вт). Кожні {wake} хв він прокидається на хвилину"
        " глянути, чи ти вдома; прийдеш — усе повернеться саме (або торкнись ноута)."
    )


def _back(ctx: Ctx) -> None:
    s = _load()
    _save({"away": False, "since": time.time()})
    done = []
    if s.get("slept"):
        done.append("ноут прокинувся")
    if s.get("min") and devices.mode() == "min":
        back = "normal" if devices.power()[0] else "eco"
        if devices.switch(back):
            done.append(f"ноут: {laptop.NAMES[back]}")
    if s.get("lamp"):
        try:
            light.with_lamp(lambda lamp: lamp.power(True))
            done.append("лампу ввімкнув")
        except Exception as e:
            log(f"прийшов, лампа: {e!r}")
    if done:
        ctx.send("🏠 З поверненням! " + ", ".join(done) + ".")


def _run(fn, ctx: Ctx) -> None:
    # the lamp and the laptop are slow: not in the main loop, one change at a time
    def go():
        with _busy:
            fn(ctx)

    threading.Thread(target=go, daemon=True).start()


def _sleep_setting(ctx: Ctx, arg: str) -> None:
    arg = arg.strip().lower()
    if arg:
        if arg.startswith(("вимк", "выкл", "ні", "off")):
            minutes = 0
        elif m := re.match(r"(\d+)\s*(год|час|h)?", arg):
            minutes = int(m[1]) * (60 if m[2] else 1)
        else:
            ctx.send("💤 Приклади: сон ноута 30 · сон ноута 1 год · сон ноута вимк")
            return
        ctx.cfg["away_sleep"] = minutes
        config.save(ctx.cfg)
    minutes = _sleep_min(ctx.cfg)
    if not minutes:
        ctx.send("💤 Ноут не присипляю, коли тебе нема (лише «Мінімум»). Увімкнути: сон ноута 30")
        return
    ctx.send(
        f"💤 Тебе нема {minutes} хв — ноут засинає (без світла — одразу), прокидається кожні "
        f"{int(ctx.cfg.get('away_wake', WAKE_MIN))} хв глянути, чи ти вдома. Вимкнути: сон ноута вимк"
    )


def handle(ctx: Ctx, text: str) -> bool:
    if m := SLEEP_RE.match(text.strip()):
        _sleep_setting(ctx, m[2])
    elif text in ("вдома", "дома", "/home"):
        ctx.send(status())
    elif text in ("вдома вимк", "дома выкл"):
        ctx.cfg["presence"] = False
        config.save(ctx.cfg)
        ctx.send("🏠 Добре, більше не стежу, чи ти вдома.")
    elif text in ("вдома увімк", "дома вкл"):
        ctx.cfg["presence"] = True
        config.save(ctx.cfg)
        ctx.send("🏠 Стежу: підеш — ноут у «Мінімум» і лампу вимкну, прийдеш — поверну як було.")
    else:
        return False
    return True


def tick(ctx: Ctx) -> None:
    ago = devices.phone_ago()
    if ago is None or not enabled(ctx.cfg) or _busy.locked():
        return
    s = _load()
    away = s.get("away", False)
    minutes = _sleep_min(ctx.cfg)
    if away and minutes and ago > AWAY_SEC and time.time() - s.get("asked", 0) > ASK_AGAIN_SEC:
        idle = devices.idle_sec()
        due = time.time() - s["since"] >= minutes * 60 or station.no_grid()
        if due and (idle is None or idle > ASK_AGAIN_SEC):
            _run(_sleep, ctx)
            return
    if not away and ago > AWAY_SEC:
        # asleep the phone may drop off the wi-fi, and somebody at the laptop is at home anyway
        idle = devices.idle_sec()
        if sleepmode.active() or (idle is not None and idle < AWAY_SEC):
            return
        _run(_leave, ctx)
    elif away and (ago < BACK_SEC or (s.get("slept") and (devices.idle_sec() or AWAY_SEC) < 60)):
        # the phone is back, or somebody woke the slept laptop and works at it
        _run(_back, ctx)
