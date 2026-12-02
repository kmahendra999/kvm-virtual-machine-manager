"""Monitoring: a background task that looks at every physical server and KVM node at a fixed pace, keeps what it
measured (power, temperatures, fan speeds, health, load) as history, and remembers the latest state of everything.

The history is kept in a small SQLite file in the portal's data folder and thinned out after a number of days.
Nothing here changes a server or a node; it only reads.
"""
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

import app as core
import hardware

router = APIRouter()
DB_FILE = core.DATA_DIR / "metrics.db"
SETTINGS_FILE = core.DATA_DIR / "monitor.json"
DEFAULTS = {"interval": 300, "keep_days": 30}      # seconds between two looks; days of history kept in the portal
HEALTH_NUMBER = {"ok": 0, "warning": 1, "critical": 2}
latest: dict = {"servers": {}, "nodes": {}, "at": 0}      # what the last look found, for the pages and the alerts
after_look: list = []                              # functions called with 'latest' after every look
_db_lock = threading.Lock()
_started = threading.Event()
_lookers = ThreadPoolExecutor(max_workers=8)       # its own workers: a look waits for requests that run on hardware's workers

core.ROUTE_PERMS[:0] = [
    ("GET", r"/api/history/server/[^/]+", "hardware.view"),
    ("GET", r"/api/history/node/[^/]+", "infra.manage"),
]
core.ACTIVITY_RULES[:0] = [("PUT", r"/api/monitor/settings", lambda g, b: ("Changed monitoring settings", f"every {b.get('interval')} s, keep {b.get('keep_days')} days"))]


def settings() -> dict:
    saved = core.load_json(SETTINGS_FILE, {})
    out = {key: saved.get(key, default) for key, default in DEFAULTS.items()}
    if os.environ.get("MONITOR_SECONDS", "").isdigit():      # for tests: look more often than a person would set
        out["interval"] = int(os.environ["MONITOR_SECONDS"])
    return out


def database() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_FILE), timeout=30)
    conn.execute("CREATE TABLE IF NOT EXISTS samples (ts INTEGER NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL, metric TEXT NOT NULL, value REAL NOT NULL)")
    conn.execute("CREATE INDEX IF NOT EXISTS samples_lookup ON samples (kind, name, metric, ts)")
    conn.execute("CREATE INDEX IF NOT EXISTS samples_time ON samples (ts)")
    return conn


def store(rows: list):
    if not rows:
        return
    with _db_lock:
        conn = database()
        try:
            with conn:
                conn.executemany("INSERT INTO samples (ts, kind, name, metric, value) VALUES (?, ?, ?, ?, ?)", rows)
        finally:
            conn.close()


def number(value) -> Optional[float]:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def look_at_server(name: str, server: dict, now: int) -> tuple:
    """One look at a physical server: (rows for the history, its state now)."""
    rf = hardware.client(server, timeout=10)
    got = hardware.gather(system=lambda: rf.get(hardware.SYSTEM), thermal=lambda: rf.first(hardware.CHASSIS + "/Thermal"), power=lambda: rf.first(hardware.CHASSIS + "/Power"))
    system = got["system"]
    if system is None:
        return [(now, "server", name, "reachable", 0.0)], {"online": False, "error": str(got.get("_error") or "did not answer"), "health": "unknown", "power": "unknown", "parts": {}}
    measured = {"reachable": 1.0, "power.on": 1.0 if str(system.get("PowerState")).lower() == "on" else 0.0}
    overall = hardware.health(system.get("Status"))
    if overall in HEALTH_NUMBER:
        measured["health"] = float(HEALTH_NUMBER[overall])
    control = ((got["power"] or {}).get("PowerControl") or [{}])[0]
    if number(control.get("PowerConsumedWatts")) is not None:
        measured["power.watts"] = number(control.get("PowerConsumedWatts"))
    for sensor in (got["thermal"] or {}).get("Temperatures") or []:
        if number(sensor.get("ReadingCelsius")) is not None and sensor.get("Name"):
            measured["temp." + str(sensor["Name"])[:60]] = number(sensor["ReadingCelsius"])
    speeds = [number(fan.get("Reading")) for fan in (got["thermal"] or {}).get("Fans") or [] if number(fan.get("Reading")) is not None]
    if speeds:
        measured.update({"fan.average_rpm": sum(speeds) / len(speeds), "fan.lowest_rpm": min(speeds), "fan.highest_rpm": max(speeds)})
    dell = ((system.get("Oem") or {}).get("Dell") or {}).get("DellSystem") or {}
    parts = {label: hardware.health(dell.get(key)) for label, key in [
        ("Processors", "CPURollupStatus"), ("Memory", "SysMemPrimaryStatus"), ("Storage", "StorageRollupStatus"), ("Fans", "FanRollupStatus"), ("Power supplies", "PSRollupStatus"),
        ("Temperatures", "TempRollupStatus"), ("Voltages", "VoltRollupStatus"), ("Batteries", "BatteryRollupStatus"), ("Intrusion", "IntrusionRollupStatus")] if dell.get(key)}
    inlet = next((value for metric, value in measured.items() if metric.startswith("temp.") and "inlet" in metric.lower()), None)
    return ([(now, "server", name, metric, value) for metric, value in measured.items()],
            {"online": True, "health": overall, "power": str(system.get("PowerState") or "").lower(), "parts": parts, "watts": measured.get("power.watts"), "inlet": inlet})


def look_at_nodes(now: int) -> tuple:
    rows, found = [], {}
    for node in core.all_nodes():
        name = node["name"]
        found[name] = {"online": bool(node.get("online")), "error": node.get("error") or ""}
        rows.append((now, "node", name, "reachable", 1.0 if node.get("online") else 0.0))
        if node.get("online"):
            for metric, value in [("vcpus.allocated", node.get("vcpus_allocated")), ("memory.used_mb", (node.get("mem_total_mb") or 0) - (node.get("mem_free_mb") or 0)),
                                  ("instances.running", node.get("vms_running")), ("instances.total", node.get("vms_total")),
                                  ("storage.used_gb", (node.get("disk_total_gb") or 0) - (node.get("disk_free_gb") or 0) if node.get("disk_total_gb") else None)]:
                if number(value) is not None:
                    rows.append((now, "node", name, metric, number(value)))
    return rows, found


def look() -> dict:
    """Looks at everything once, stores what it measured and returns the state found."""
    now = int(time.time())
    servers = hardware.load_servers()
    results = list(_lookers.map(lambda item: look_at_server(item[0], item[1], now), list(servers.items())))
    rows = [row for server_rows, _state in results for row in server_rows]
    found_servers = {name: state for name, (_rows, state) in zip(servers, results)}
    try:
        node_rows, found_nodes = look_at_nodes(now)
    except Exception:                          # a node that cannot be asked must not stop the servers from being recorded
        node_rows, found_nodes = [], {}
    store(rows + node_rows)
    latest.update(servers=found_servers, nodes=found_nodes, at=now)
    for call in after_look:                    # for example the alerts: they compare what was found with what was found before
        try:
            call(latest)
        except Exception as exc:
            print("monitor: after a look:", exc, flush=True)
    return latest


def thin_out():
    """Drops history older than the days the portal keeps."""
    cutoff = int(time.time()) - int(settings()["keep_days"]) * 86400
    with _db_lock:
        conn = database()
        try:
            with conn:
                conn.execute("DELETE FROM samples WHERE ts < ?", (cutoff,))
        finally:
            conn.close()


def run():
    time.sleep(8)                              # let the portal finish starting
    last_thinning = 0.0
    while True:
        began = time.time()
        try:
            look()
            if began - last_thinning > 6 * 3600:
                thin_out()
                last_thinning = began
        except Exception as exc:               # the monitor must survive anything a server or node answers
            print("monitor:", exc, flush=True)
        time.sleep(max(5.0, settings()["interval"] - (time.time() - began)))


def start():
    if not _started.is_set():
        _started.set()
        threading.Thread(target=run, daemon=True, name="monitor").start()


core.app.add_event_handler("startup", start)


# ---------------------------------------------------------------- reading ---
RANGES = {"6h": 6, "24h": 24, "7d": 168, "30d": 720, "90d": 2160}


def series(kind: str, name: str, hours: int, points: int = 240) -> dict:
    """The stored history of one server or node, averaged into at most 'points' steps per metric: {metric: [[time, value], ...]}."""
    until = int(time.time())
    since = until - hours * 3600
    step = max(1, (until - since) // points)
    with _db_lock:
        conn = database()
        try:
            rows = conn.execute("SELECT metric, (ts / ?) * ? AS bucket, AVG(value), MIN(value), MAX(value) FROM samples WHERE kind = ? AND name = ? AND ts >= ? "
                                "GROUP BY metric, bucket ORDER BY metric, bucket", (step, step, kind, name, since)).fetchall()
            first = conn.execute("SELECT MIN(ts) FROM samples WHERE kind = ? AND name = ?", (kind, name)).fetchone()[0]
        finally:
            conn.close()
    out: dict = {}
    for metric, bucket, average, low, high in rows:
        out.setdefault(metric, []).append([bucket, round(average, 2), round(low, 2), round(high, 2)])
    return {"since": since, "until": until, "step": step, "metrics": out, "first": first, "interval": settings()["interval"], "keep_days": settings()["keep_days"]}


def hours_of(span: str) -> int:
    if span not in RANGES:
        raise HTTPException(400, "Choose one of the offered time ranges.")
    return RANGES[span]


@router.get("/api/history/server/{name}")
def server_history(name: str, request: Request, span: str = "24h"):
    hardware.server_for(request, name)
    return series("server", name, hours_of(span))


@router.get("/api/history/node/{name}")
def node_history(name: str, request: Request, span: str = "24h"):
    if name not in [n["name"] for n in core.load_nodes()] or not core.allowed(request.state.user["regions"], core.node_region(name)):
        raise HTTPException(404, f"There is no node named '{name}'.")
    return series("node", name, hours_of(span))


class MonitorSettings(BaseModel):
    interval: int
    keep_days: int


@router.get("/api/monitor/settings")
def read_settings():
    conn = database()
    try:
        count, oldest = conn.execute("SELECT COUNT(*), MIN(ts) FROM samples").fetchone()
    finally:
        conn.close()
    return dict(settings(), samples=count, oldest=oldest, last_look=latest["at"], file_mb=round(DB_FILE.stat().st_size / 1048576, 1) if DB_FILE.exists() else 0)


@router.put("/api/monitor/settings")
def save_settings(body: MonitorSettings):
    if not 60 <= body.interval <= 3600:
        raise HTTPException(400, "Look every 60 to 3600 seconds (1 minute to 1 hour).")
    if not 1 <= body.keep_days <= 365:
        raise HTTPException(400, "Keep 1 to 365 days of history in the portal.")
    with core._data_lock:
        core.save_json(SETTINGS_FILE, {"interval": body.interval, "keep_days": body.keep_days})
    return {"ok": True}
