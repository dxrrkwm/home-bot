# power log: a sample a minute (station, laptop, internet) and events in power.db
# summary: python -m app.services.powerlog [days]

import bisect
import datetime as dt
import sqlite3
import sys
import threading
import time

from app.paths import ROOT

DB = ROOT / "power.db"
GAP_SEC = 15 * 60  # no samples longer than this: laptop slept or bot was down
MERGE_SEC = 10 * 60
# event -> is there an outage after it
OUTAGE_EVENTS = {"laptop_battery": True, "laptop_mains": False, "grid_lost": True, "grid_back": False}

SAMPLE_FIELDS = (
    "station_online",
    "pct",
    "mode",
    "ac_on",
    "ac_in",
    "dc_in",
    "in_w",
    "out_w",
    "laptop_ac",
    "laptop_pct",
    "eco",
    "net",
    "ups",
    "temp",
    "inv_temp",
)

# every connection of the bot goes under this lock: a reader in another thread kept the minute sample
# out with "database is locked"
_lock = threading.Lock()
_ready = {"done": False}


def _connect() -> sqlite3.Connection:
    db = sqlite3.connect(DB, timeout=30)
    if _ready["done"]:
        return db
    # wal: readers never block the writer, also from another process
    db.execute("pragma journal_mode=wal")
    db.execute(f"create table if not exists samples (ts integer, {', '.join(SAMPLE_FIELDS)})")
    have = {r[1] for r in db.execute("pragma table_info(samples)")}
    for field in SAMPLE_FIELDS:
        if field not in have:
            db.execute(f"alter table samples add column {field}")
    db.execute("create table if not exists events (ts integer, kind text, detail text)")
    db.execute("create index if not exists samples_ts on samples (ts)")
    db.execute("create index if not exists events_ts on events (ts)")
    db.commit()
    _ready["done"] = True
    return db


def checkpoint() -> None:
    # everything from the wal file into power.db itself, before the file is copied somewhere
    with _lock:
        db = _connect()
        db.execute("pragma wal_checkpoint(truncate)")
        db.close()


SAMPLE_COLS = ", ".join(("ts",) + SAMPLE_FIELDS)


def export(since: float, db_path=None) -> dict:
    # samples and events from a moment on, to hand to another machine
    with _lock:
        db = sqlite3.connect(db_path) if db_path else _connect()
        out = {
            "samples": db.execute(f"select {SAMPLE_COLS} from samples where ts >= ?", (int(since),)).fetchall(),
            "events": db.execute("select ts, kind, detail from events where ts >= ?", (int(since),)).fetchall(),
        }
        db.close()
    return out


def add(samples: list, events: list) -> tuple:
    # rows from another machine (the laptop that covered for the hub) this log does not have yet
    with _lock, _connect() as db:
        have_s = {r[0] for r in db.execute("select ts from samples")}
        have_e = {tuple(r) for r in db.execute("select ts, kind from events")}
        new_s = [list(r) for r in samples if r[0] not in have_s]
        new_e = [list(r) for r in events if (r[0], r[1]) not in have_e]
        marks = ", ".join("?" * (len(SAMPLE_FIELDS) + 1))
        db.executemany(f"insert into samples ({SAMPLE_COLS}) values ({marks})", new_s)
        db.executemany("insert into events (ts, kind, detail) values (?, ?, ?)", new_e)
    db.close()
    return len(new_s), len(new_e)


def merge(src) -> tuple:
    # another power.db file (a bundle)
    return add(**export(0, src))


def sample(ts: float | None = None, **fields) -> None:
    row = [int(ts or time.time())] + [fields.get(k) for k in SAMPLE_FIELDS]
    with _lock, _connect() as db:
        db.execute(f"insert into samples values ({', '.join('?' * len(row))})", row)
    db.close()


def event(kind: str, detail: str = "", ts: float | None = None) -> None:
    with _lock, _connect() as db:
        db.execute("insert into events values (?, ?, ?)", (int(ts or time.time()), kind, detail))
    db.close()


def _rows(since: float) -> tuple[list, list]:
    with _lock:
        db = _connect()
        db.row_factory = sqlite3.Row
        samples = db.execute("select * from samples where ts >= ? order by ts", (since,)).fetchall()
        events = db.execute("select * from events where ts >= ? order by ts", (since,)).fetchall()
        db.close()
    return samples, events


def _no_grid(s: sqlite3.Row) -> bool | None:
    if s["station_online"] and s["mode"] == "charging":
        return False
    if s["station_online"] and s["mode"] == "supply":
        return True
    if s["laptop_ac"] is None:
        return None
    return not s["laptop_ac"]


def _hm(sec: float) -> str:
    h, m = divmod(int(sec) // 60, 60)
    return f"{h} год {m:02d} хв" if h else f"{m} хв"


def _t(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts).strftime("%d.%m %H:%M")


STATION_NEAR_SEC = 3 * 60


def _points(samples: list, events: list) -> list[tuple[float, bool]]:
    # what is known about the grid, by time; unknown samples (laptop off, station offline) say nothing.
    # laptop events count only while the station says nothing: taking the laptop off the station is not an outage
    points = [(s["ts"], off) for s in samples if (off := _no_grid(s)) is not None]
    station = [s["ts"] for s in samples if s["station_online"]]
    for e in events:
        if e["kind"] not in OUTAGE_EVENTS:
            continue
        i = bisect.bisect_left(station, e["ts"] - STATION_NEAR_SEC)
        if e["kind"].startswith("laptop") and i < len(station) and station[i] < e["ts"] + STATION_NEAR_SEC:
            continue
        points.append((e["ts"], OUTAGE_EVENTS[e["kind"]]))
    return sorted(points, key=lambda p: p[0])


def _outages(samples: list, events: list) -> tuple[list, list]:
    # outages and the holes without any data. an outage ends where the data ends: the light may have come back
    # anywhere in the hole, so the hole is shown as unknown, not as more hours without light.
    # laptop on mains right before the station starts supplying is just plugging into the station: merged
    out, holes, start, last = [], [], None, None
    for ts, off in _points(samples, events):
        if last is not None and ts - last > GAP_SEC:
            holes.append((last, ts))
            if start is not None:
                out.append((start, last))
                start = None
        if off and start is None:
            start = ts
        elif off is False and start is not None:
            if out and start - out[-1][1] < MERGE_SEC and not (holes and holes[-1][0] >= out[-1][1]):
                start = out.pop()[0]
            out.append((start, ts))
            start = None
        last = ts
    if start is not None:
        out.append((start, max(last, time.time()) if time.time() - last < GAP_SEC else last))
    if last is not None and time.time() - last > GAP_SEC:
        holes.append((last, time.time()))
    return out, holes


CHARGE_MIN_W = 100  # in ups mode a full station "charges" with what it passes through: not a real charge


def _rate(samples: list, mode: str) -> tuple[float, float] | None:
    # % per hour and average watts over continuous stretches of one station mode
    pct = hours = watts = n = 0
    run = []

    def fits(s):
        return (
            s and s["station_online"] and s["mode"] == mode and (mode != "charging" or (s["ac_in"] or 0) > CHARGE_MIN_W)
        )

    for s in samples + [None]:
        if fits(s) and (not run or s["ts"] - run[-1]["ts"] <= GAP_SEC):
            run.append(s)
            continue
        if len(run) > 1:
            pct += abs(run[-1]["pct"] - run[0]["pct"])
            hours += (run[-1]["ts"] - run[0]["ts"]) / 3600
        for r in run:
            watts += r["out_w"] if mode == "supply" else r["in_w"]
            n += 1
        run = [s] if fits(s) else []
    if hours < 0.25 or not pct:
        return None
    return pct / hours, watts / n


def stats(days: int = 7) -> dict | None:
    samples, events = _rows(time.time() - days * 86400)
    if not samples:
        return None
    outages, holes = _outages(samples, events)
    known = _points(samples, events)
    kinds = {}
    for e in events:
        kinds[e["kind"]] = kinds.get(e["kind"], 0) + 1
    return {
        "since": samples[0]["ts"],
        "outages": outages,
        "unknown": holes,
        "supply": _rate(samples, "supply"),
        "charging": _rate(samples, "charging"),
        "idle": _rate(samples, "idle"),
        "events": kinds,
        "ongoing": bool(known) and known[-1][1] and time.time() - known[-1][0] < GAP_SEC,
    }


def battery(hours: int = 24, step: int = 15 * 60) -> list[tuple[int, int]]:
    # station % over time, one point per step, only while it was online
    samples, _ = _rows(time.time() - hours * 3600)
    out = {}
    for s in samples:
        if s["station_online"] and s["pct"] is not None:
            out[s["ts"] // step * step] = s["pct"]
    return sorted(out.items())


BLINK_SEC = 3 * 60  # shorter outages are just blinks, not listed one by one
DAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Нд")


def _day(ts: float) -> str:
    d = dt.datetime.fromtimestamp(ts)
    return f"{DAYS[d.weekday()]} {d:%d.%m}"


def _num(v: float) -> str:
    return f"{v:.1f}".replace(".", ",").replace(",0", "")


def summary(days: int = 7) -> str:
    st = stats(days)
    if not st:
        return "Даних ще немає."
    real = [(a, b) for a, b in st["outages"] if b - a >= BLINK_SEC]
    blinks = len(st["outages"]) - len(real)
    ongoing = st["ongoing"] and st["outages"]
    lines = [f"⚡ Світло за {days} днів", ""]
    if not real:
        lines.append("Відключень не було 🎉")
    else:
        total = sum(b - a for a, b in real)
        lines.append(f"Відключень: {len(real)}, без світла разом {_hm(total)}")
        a, b = max(real, key=lambda o: o[1] - o[0])
        lines.append(f"Найдовше: {_day(a)}, {_hm(b - a)}")
    if ongoing:
        lines.append(f"Зараз світла немає вже {_hm(time.time() - st['outages'][-1][0])}")
    if real:
        lines += ["", "Останні:"]
        for a, b in reversed(real[-6:]):
            end = "зараз" if ongoing and b == st["outages"][-1][1] else _t(b)[-5:]
            lines.append(f"• {_day(a)}, {_t(a)[-5:]}–{end} ({_hm(b - a)})")
    if blinks:
        lines.append(f"…і ще коротких блимань: {blinks}")
    if hole := sum(b - a for a, b in st["unknown"]):
        lines.append(f"Без даних (ноут вимкнений, станція офлайн): {_hm(hole)}")
    if st["supply"] or st["charging"]:
        lines += ["", "🔋 Станція"]
    if r := st["supply"]:
        lines.append(f"Тримає ≈ {_num(85 / r[0])} год до 15% (ноут і роутер ≈ {r[1]:.0f} Вт, −{_num(r[0])}% за годину)")
    if r := st["charging"]:
        lines.append(f"Заряджається з нуля ≈ {_num(100 / r[0])} год (+{r[0]:.0f}% за годину)")
    return "\n".join(lines)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    print(summary(int(sys.argv[1]) if len(sys.argv) > 1 else 7))
