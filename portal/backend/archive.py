"""Archive: once a day, the servers' logs and the measured history go to an S3-compatible bucket, and files older than
a chosen number of days are removed from it. Old history can be read back from the bucket to look at it again.

The portal speaks the S3 protocol itself (requests signed with "AWS Signature Version 4"), so it works with Amazon S3
and with S3-compatible storage such as MinIO, Ceph, SeaweedFS or a provider's object storage. The access keys are kept
in the portal's data folder, readable by the portal's account only, and the secret key is never sent back.

In the bucket (below the chosen prefix):
    logs/2026-12-03/<server>/event-log.csv          the server's system event log on that day
    logs/2026-12-03/<server>/lifecycle-log.csv      its lifecycle log
    history/2026-12-02.csv.gz                       everything measured on that day: time, kind, name, measure, value
"""
import csv
import datetime
import gzip
import hashlib
import hmac
import io
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

import app as core
import hardware
import monitor

router = APIRouter()
SETTINGS_FILE = core.DATA_DIR / "archive.json"
STATE_FILE = core.DATA_DIR / "archive_state.json"
DEFAULTS = {"enabled": False, "endpoint": "", "region": "us-east-1", "bucket": "", "prefix": "", "access_key": "", "secret_key": "", "path_style": True, "verify_tls": True,
            "time": "02:00", "utc_offset": 0, "logs": True, "history": True, "logs_days": 30, "history_days": 90}
_lock = threading.RLock()
_running = threading.Lock()
_started = threading.Event()

core.ROUTE_PERMS[:0] = [
    ("GET", r"/api/archive/history/server/[^/]+", "hardware.view"),
    ("GET", r"/api/archive/history/node/[^/]+", "infra.manage"),
    ("*", r"/api/archive(/.*)?", "monitoring.manage"),
]
core.ACTIVITY_RULES[:0] = [
    ("PUT", r"/api/archive", lambda g, b: ("Changed archive settings", f"{b.get('bucket')} at {b.get('endpoint')}, {'on' if b.get('enabled') else 'off'}")),
    ("POST", r"/api/archive/test", lambda g, b: ("Tested the archive bucket", "")),
    ("POST", r"/api/archive/run", lambda g, b: ("Started an archive run by hand", "")),
]


# ----------------------------------------------------------------- S3 ---
def quote(text: str, safe: str = "") -> str:
    return urllib.parse.quote(text, safe="-_.~" + safe)


def sign(method: str, host: str, path: str, query: dict, headers: dict, payload_hash: str, access_key: str, secret_key: str, region: str, amz_date: str) -> str:
    """The Authorization header of AWS Signature Version 4 for one S3 request. 'headers' are the ones to sign, lower-case names."""
    signed = dict(headers, host=host, **{"x-amz-content-sha256": payload_hash, "x-amz-date": amz_date})
    names = sorted(signed)
    canonical = "\n".join([method, quote(path, "/"), "&".join(f"{quote(k)}={quote(str(v))}" for k, v in sorted(query.items())),
                           "".join(f"{name}:{' '.join(str(signed[name]).split())}\n" for name in names), ";".join(names), payload_hash])
    scope = f"{amz_date[:8]}/{region}/s3/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    key = ("AWS4" + secret_key).encode()
    for part in (amz_date[:8], region, "s3", "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    return f"AWS4-HMAC-SHA256 Credential={access_key}/{scope},SignedHeaders={';'.join(names)},Signature={signature}"


class Bucket:
    """One bucket on an S3-compatible service."""

    def __init__(self, settings: dict):
        endpoint = settings["endpoint"].rstrip("/")
        parsed = urllib.parse.urlsplit(endpoint)
        self.scheme, self.base_host, self.bucket = parsed.scheme, parsed.netloc, settings["bucket"]
        self.region, self.access, self.secret = settings["region"] or "us-east-1", settings["access_key"], settings["secret_key"]
        self.path_style, self.verify = settings["path_style"], settings["verify_tls"]
        self.prefix = settings["prefix"]

    def call(self, method: str, key: str = "", query: Optional[dict] = None, body: bytes = b"", timeout: int = 60):
        query = query or {}
        host = self.base_host if self.path_style else f"{self.bucket}.{self.base_host}"
        path = (f"/{self.bucket}" if self.path_style else "") + ("/" + key if key else "/" if not self.path_style else "")
        payload_hash = hashlib.sha256(body).hexdigest()
        amz_date = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        headers = {"x-amz-content-sha256": payload_hash, "x-amz-date": amz_date,
                   "Authorization": sign(method, host, path, query, {}, payload_hash, self.access, self.secret, self.region, amz_date)}
        url = f"{self.scheme}://{host}{quote(path, '/')}" + ("?" + "&".join(f"{quote(k)}={quote(str(v))}" for k, v in sorted(query.items())) if query else "")
        request = urllib.request.Request(url, data=body if method in ("PUT", "POST") else None, headers=headers, method=method)
        context = None
        if self.scheme == "https":
            context = ssl.create_default_context()
            if not self.verify:
                context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
        try:
            with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read()[:2000].decode(errors="replace")
            code = re.search(r"<Code>([^<]+)</Code>", detail)
            message = re.search(r"<Message>([^<]+)</Message>", detail)
            plain = lambda found: re.sub(r"[^A-Za-z0-9 .,:;_/()-]", "", found.group(1))[:120]      # the answer comes from outside: letters only, and short
            raise RuntimeError(f"the storage answered {exc.code}" + (f" ({plain(code)}" + (f": {plain(message)}" if message else "") + ")" if code else ""))
        except (urllib.error.URLError, OSError) as exc:
            raise RuntimeError(f"the storage cannot be reached ({getattr(exc, 'reason', exc)})")

    def put(self, key: str, data: bytes):
        self.call("PUT", self.prefix + key, body=data)

    def get(self, key: str) -> bytes:
        return self.call("GET", self.prefix + key)[1]

    def delete(self, key: str):
        self.call("DELETE", self.prefix + key)

    def keys(self, below: str) -> list:
        """Every object key below a folder (without the prefix), however many there are."""
        out, token = [], None
        while True:
            query = {"list-type": "2", "prefix": self.prefix + below, "max-keys": "1000"}
            if token:
                query["continuation-token"] = token
            root = ET.fromstring(self.call("GET", "", query)[1])
            space = root.tag.split("}")[0] + "}" if root.tag.startswith("{") else ""
            out += [(item.findtext(space + "Key") or "")[len(self.prefix):] for item in root.findall(space + "Contents")]
            token = root.findtext(space + "NextContinuationToken")
            if (root.findtext(space + "IsTruncated") or "").lower() != "true" or not token:
                return out


# ----------------------------------------------------------- settings ---
def settings() -> dict:
    saved = core.load_json(SETTINGS_FILE, {})
    return {key: saved.get(key, default) for key, default in DEFAULTS.items()}


def state() -> dict:
    saved = core.load_json(STATE_FILE, {})
    return {"last_run": saved.get("last_run") or "", "result": saved.get("result"), "history_done": saved.get("history_done") or []}


def ready(config: dict) -> bool:
    return bool(config["endpoint"] and config["bucket"] and config["access_key"] and config["secret_key"])


def local_now(config: dict) -> datetime.datetime:
    """The time on the clock the daily export follows: UTC moved by the offset that was saved with the settings."""
    return datetime.datetime.utcnow() + datetime.timedelta(minutes=int(config["utc_offset"]))


# -------------------------------------------------------------- export ---
def history_file(day: datetime.date) -> Optional[bytes]:
    """Everything measured on one UTC day as a compressed CSV file, or None when nothing was measured."""
    start = int(datetime.datetime(day.year, day.month, day.day, tzinfo=datetime.timezone.utc).timestamp())
    with monitor._db_lock:
        conn = monitor.database()
        try:
            rows = conn.execute("SELECT ts, kind, name, metric, value FROM samples WHERE ts >= ? AND ts < ? ORDER BY ts", (start, start + 86400)).fetchall()
        finally:
            conn.close()
    if not rows:
        return None
    text = io.StringIO()
    writer = csv.writer(text, lineterminator="\n")
    writer.writerow(["time_utc", "seconds", "kind", "name", "measure", "value"])
    for ts, kind, name, metric, value in rows:
        writer.writerow([time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)), ts, kind, name, metric, value])
    return gzip.compress(text.getvalue().encode(), 6)


OWN_KEY_RE = re.compile(r"^(logs/\d{4}-\d{2}-\d{2}/[a-z0-9-]{1,30}/(event-log|lifecycle-log)\.csv|history/\d{4}-\d{2}-\d{2}\.csv\.gz)$")


def day_of(key: str) -> Optional[datetime.date]:
    found = re.search(r"(\d{4})-(\d{2})-(\d{2})", key)
    try:
        return datetime.date(*map(int, found.groups())) if found else None
    except ValueError:
        return None


def export(config: dict, by_hand: bool = False) -> dict:
    """One archive run: uploads today's logs and the finished days of history, then removes what is older than wanted."""
    bucket = Bucket(config)
    saved = state()
    today_local = local_now(config).date()
    today_utc = datetime.datetime.utcnow().date()
    uploaded, deleted, errors = 0, 0, []
    if config["logs"]:
        for name, server in hardware.load_servers().items():
            rf = hardware.client(server, timeout=60)
            for kind, filename in (("sel", "event-log.csv"), ("lifecycle", "lifecycle-log.csv")):
                try:
                    found = hardware.read_log(rf, kind)
                    if found is None:
                        raise RuntimeError("the controller did not hand out the log")
                    bucket.put(f"logs/{today_local.isoformat()}/{name}/{filename}", ("﻿" + hardware.log_csv(hardware.log_entries(found, 100000))).encode())
                    uploaded += 1
                except (RuntimeError, HTTPException) as exc:
                    errors.append(f"{name} {filename}: {getattr(exc, 'detail', exc)}")
    done = set(saved["history_done"])
    if config["history"]:
        keep = int(monitor.settings()["keep_days"])
        days = [today_utc - datetime.timedelta(days=back) for back in range(1, keep + 1)]      # finished days that are still in the portal
        if by_hand:
            days.insert(0, today_utc)                                                             # a run by hand also takes today so far
        for day in days:
            if day.isoformat() in done and day != today_utc:
                continue
            try:
                data = history_file(day)
                if data is None:
                    continue
                bucket.put(f"history/{day.isoformat()}.csv.gz", data)
                uploaded += 1
                if day != today_utc:
                    done.add(day.isoformat())
            except RuntimeError as exc:
                errors.append(f"history of {day.isoformat()}: {exc}")
    for folder, days_kept, reference in (("logs/", int(config["logs_days"]), today_local), ("history/", int(config["history_days"]), today_utc)):
        try:
            for key in bucket.keys(folder):
                day = day_of(key) if OWN_KEY_RE.match(key) else None       # only files this portal wrote are ever removed
                if day and (reference - day).days > days_kept:
                    bucket.delete(key)
                    deleted += 1
        except RuntimeError as exc:
            errors.append(f"removing old files below {folder}: {exc}")
    result = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "ok": not errors, "uploaded": uploaded, "deleted": deleted, "errors": errors[:20], "by_hand": by_hand}
    with _lock:
        core.save_json(STATE_FILE, {"last_run": saved["last_run"] if by_hand else today_local.isoformat(), "result": result, "history_done": sorted(done)[-800:]})
    core.record("archive" if not by_hand else core.acting_user.get() or "archive", "Archive run" + ("" if result["ok"] else " (with errors)"), f"{uploaded} uploaded, {deleted} removed", result["ok"])
    return result


def run_guarded(config: dict, by_hand: bool):
    if not _running.acquire(blocking=False):
        return
    try:
        export(config, by_hand)
    except Exception as exc:                   # whatever goes wrong is noted, never raised into the scheduler
        with _lock:
            core.save_json(STATE_FILE, dict(state(), result={"time": time.strftime("%Y-%m-%d %H:%M:%S"), "ok": False, "uploaded": 0, "deleted": 0, "errors": [str(exc)[:300]], "by_hand": by_hand}))
    finally:
        _running.release()


def schedule():
    time.sleep(20)
    while True:
        try:
            config = settings()
            if config["enabled"] and ready(config):
                now = local_now(config)
                hour, minute = map(int, config["time"].split(":"))
                if state()["last_run"] != now.date().isoformat() and (now.hour, now.minute) >= (hour, minute):
                    run_guarded(config, False)
        except Exception as exc:
            print("archive:", exc, flush=True)
        time.sleep(30)


def start():
    if not _started.is_set():
        _started.set()
        threading.Thread(target=schedule, daemon=True, name="archive").start()


core.app.add_event_handler("startup", start)


# ------------------------------------------------------------------ API ---
@router.get("/api/archive")
def overview():
    config, saved = settings(), state()
    shown = {key: value for key, value in config.items() if key != "secret_key"}
    return dict(shown, has_secret=bool(config["secret_key"]), ready=ready(config), last_run=saved["last_run"], result=saved["result"], running=_running.locked(),
                history_days_done=len(saved["history_done"]), portal_time=local_now(config).strftime("%Y-%m-%d %H:%M"), keep_days=monitor.settings()["keep_days"])


class ArchiveSettings(BaseModel):
    enabled: bool = False
    endpoint: str
    region: str = "us-east-1"
    bucket: str
    prefix: str = ""
    access_key: str
    secret_key: Optional[str] = None           # empty when editing = keep the saved one
    path_style: bool = True
    verify_tls: bool = True
    time: str = "02:00"
    utc_offset: int = 0                        # minutes the clock of the person who set the time is ahead of UTC
    logs: bool = True
    history: bool = True
    logs_days: int = 30
    history_days: int = 90


@router.put("/api/archive")
def save_settings(body: ArchiveSettings):
    endpoint = body.endpoint.strip().rstrip("/")
    if not re.match(r"^https?://[A-Za-z0-9]([A-Za-z0-9.-]{0,250}[A-Za-z0-9])?(:\d{1,5})?$", endpoint):
        raise HTTPException(400, "Storage address: for example https://s3.ap-south-1.amazonaws.com or https://minio.example.com:9000 (no folder after it).")
    if not re.match(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", body.bucket.strip()):
        raise HTTPException(400, "Bucket: its name, 3 to 63 lower-case letters, digits, dots or dashes.")
    prefix = body.prefix.strip().strip("/")
    if prefix and not re.match(r"^[A-Za-z0-9._/-]{1,200}$", prefix):
        raise HTTPException(400, "Folder in the bucket: letters, digits, '.', '-', '_' and '/'.")
    if not re.match(r"^[A-Za-z0-9._-]{1,32}$", body.region.strip() or "us-east-1") or not re.match(r"^[\x21-\x7e]{3,128}$", body.access_key.strip()):
        raise HTTPException(400, "Give the region (us-east-1 when your storage has none) and the access key.")
    if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", body.time) or not -840 <= body.utc_offset <= 840:
        raise HTTPException(400, "Time of day: hours and minutes, for example 02:00.")
    if not 1 <= body.logs_days <= 3650 or not 1 <= body.history_days <= 3650:
        raise HTTPException(400, "Keep files for 1 to 3650 days.")
    with _lock:
        old = settings()
        secret = body.secret_key or old["secret_key"]
        if not secret or not re.match(r"^[\x21-\x7e]{8,256}$", secret):
            raise HTTPException(400, "Give the secret key that belongs to the access key.")
        core.save_json(SETTINGS_FILE, {"enabled": body.enabled, "endpoint": endpoint, "region": body.region.strip() or "us-east-1", "bucket": body.bucket.strip(),
                                       "prefix": prefix + "/" if prefix else "", "access_key": body.access_key.strip(), "secret_key": secret, "path_style": body.path_style,
                                       "verify_tls": body.verify_tls, "time": body.time, "utc_offset": body.utc_offset, "logs": body.logs, "history": body.history,
                                       "logs_days": body.logs_days, "history_days": body.history_days})
        os.chmod(SETTINGS_FILE, 0o600)         # holds the secret key
    return {"ok": True}


def bucket_or_refuse() -> tuple:
    config = settings()
    if not ready(config):
        raise HTTPException(409, "The archive is not set up yet: save the storage address, bucket and keys first.")
    return config, Bucket(config)


@router.post("/api/archive/test")
def test_bucket():
    """Writes a small file to the bucket, reads it back, lists it and removes it: everything a run needs."""
    _config, bucket = bucket_or_refuse()
    key, content = f"portal-test-{int(time.time())}.txt", b"KVM portal archive test"
    try:
        bucket.put(key, content)
        if bucket.get(key) != content:
            raise RuntimeError("the file that came back is not the one that was written")
        if key not in bucket.keys("portal-test-"):
            raise RuntimeError("the file was written but does not show up in the list")
        bucket.delete(key)
    except RuntimeError as exc:
        raise HTTPException(502, f"The bucket cannot be used: {exc}.")
    return {"ok": True}


@router.post("/api/archive/run")
def run_now():
    config, _bucket = bucket_or_refuse()
    if _running.locked():
        raise HTTPException(409, "An archive run is already in progress.")
    core.acting_user.set(core.acting_user.get())
    threading.Thread(target=run_guarded, args=(config, True), daemon=True).start()
    return {"ok": True}


# ---------------------------------------------------- reading old history ---
def archived_series(kind: str, name: str, first: str, last: str, points: int = 240) -> dict:
    """History of one server or node from the day files in the bucket, in the same form as the portal's own history."""
    try:
        start, end = datetime.date.fromisoformat(first), datetime.date.fromisoformat(last)
    except ValueError:
        raise HTTPException(400, "Give both days as year-month-day.")
    if end < start or (end - start).days > 30:
        raise HTTPException(400, "Choose up to 31 days, the first day before the last.")
    _config, bucket = bucket_or_refuse()
    since = int(datetime.datetime(start.year, start.month, start.day, tzinfo=datetime.timezone.utc).timestamp())
    until = int(datetime.datetime(end.year, end.month, end.day, tzinfo=datetime.timezone.utc).timestamp()) + 86400
    step = max(1, (until - since) // points)
    sums: dict = {}
    found_days, missing = [], []
    for offset in range((end - start).days + 1):
        day = start + datetime.timedelta(days=offset)
        try:
            data = gzip.decompress(bucket.get(f"history/{day.isoformat()}.csv.gz")).decode()
        except RuntimeError as exc:
            if "404" in str(exc) or "NoSuchKey" in str(exc):
                missing.append(day.isoformat())
                continue
            raise HTTPException(502, f"The archive could not be read: {exc}.")
        except (OSError, EOFError, UnicodeDecodeError):
            missing.append(day.isoformat())
            continue
        found_days.append(day.isoformat())
        rows = csv.reader(io.StringIO(data))
        next(rows, None)
        for row in rows:
            if len(row) == 6 and row[2] == kind and row[3] == name:
                try:
                    ts, value = int(row[1]), float(row[5])
                except ValueError:
                    continue
                spot = sums.setdefault(row[4], {}).setdefault((ts // step) * step, [0.0, 0, value, value])
                spot[0] += value
                spot[1] += 1
                spot[2], spot[3] = min(spot[2], value), max(spot[3], value)
    metrics = {metric: [[bucket_ts, round(total / count, 2), round(low, 2), round(high, 2)] for bucket_ts, (total, count, low, high) in sorted(spots.items())] for metric, spots in sums.items()}
    return {"since": since, "until": until, "step": step, "metrics": metrics, "interval": monitor.settings()["interval"], "keep_days": monitor.settings()["keep_days"],
            "archive": True, "days_found": found_days, "days_missing": missing}


@router.get("/api/archive/history/server/{name}")
def archived_server(name: str, request: Request, first: str, last: str):
    hardware.server_for(request, name)
    return archived_series("server", name, first, last)


@router.get("/api/archive/history/node/{name}")
def archived_node(name: str, request: Request, first: str, last: str):
    if not core.allowed(request.state.user["regions"], core.node_region(name)):
        raise HTTPException(404, f"There is no node named '{name}'.")
    return archived_series("node", name, first, last)
