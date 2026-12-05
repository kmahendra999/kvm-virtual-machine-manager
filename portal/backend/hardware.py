"""Hardware: physical servers managed through their out-of-band controller (Dell iDRAC8 and iDRAC9).

The portal talks to each controller over Redfish (HTTPS + JSON); nothing is installed on the server. A controller
uses a self-signed certificate, so the portal remembers the certificate it saw when the server was added and refuses
to send the password to anything that presents a different one. The password is kept in the portal's data folder,
readable by the portal's account only, and is never sent back to a browser.
"""
import base64
import hashlib
import http.client
import json
import os
import re
import secrets
import socket
import ssl
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

import app as core

router = APIRouter()
SERVERS_FILE = core.DATA_DIR / "hardware.json"
NOTES_FILE = core.DATA_DIR / "hardware_notes.json"
HOST_RE = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?(:\d{1,5})?$")
SYSTEM = "/redfish/v1/Systems/System.Embedded.1"
CHASSIS = "/redfish/v1/Chassis/System.Embedded.1"
MANAGER = "/redfish/v1/Managers/iDRAC.Embedded.1"
EXPAND = "?$expand=*($levels=1)"
SUMMARY_SECONDS = 20
_summaries: dict = {}
_pool = ThreadPoolExecutor(max_workers=16)

core.PERMISSIONS.update({
    "hardware.view": "See physical servers: health, inventory, sensors, logs and jobs",
    "hardware.operate": "Power physical servers on and off, restart them and switch the identify light",
    "hardware.manage": "Add and remove physical servers and change their settings",
})
core.ROLES["superadmin"]["permissions"] = list(core.PERMISSIONS)
core.ROUTE_PERMS[:0] = [
    # the controller's own settings (accounts, SNMP community), the server's screen and its diagnostics: not for who only looks
    ("GET", r"/api/hardware/[^/]+/(settings|screen|diagnostics/result)", "hardware.manage"),
    ("GET", r"/api/hardware(/.*)?", "hardware.view"),
    ("POST", r"/api/hardware/[^/]+/(power|led)", "hardware.operate"),
    ("*", r"/api/hardware(/.*)?", "hardware.manage"),
]
POWER_ACTIONS = {       # what the portal calls it -> the Redfish reset types to try, in order -> what the activity log says
    "on": (["On"], "Powered on server"), "shutdown": (["GracefulShutdown"], "Shut down server"), "off": (["ForceOff"], "Powered off server (forced)"),
    "restart": (["GracefulRestart", "ForceRestart"], "Restarted server"), "reset": (["ForceRestart"], "Reset server (forced)"),
    "cycle": (["PowerCycle"], "Power-cycled server"), "nmi": (["Nmi"], "Sent NMI to server"),
}
core.ACTIVITY_RULES[:0] = [
    ("POST", r"/api/hardware", lambda g, b: ("Added server", f"{b.get('name')} ({b.get('host')})")),
    ("PUT", r"/api/hardware/(?P<x>[^/]+)", lambda g, b: ("Changed server", g["x"])),
    ("DELETE", r"/api/hardware/(?P<x>[^/]+)", lambda g, b: ("Removed server", g["x"])),
    ("POST", r"/api/hardware/(?P<x>[^/]+)/power", lambda g, b: (POWER_ACTIONS.get(b.get("action"), ([], "Power action on server"))[1], g["x"])),
    ("POST", r"/api/hardware/(?P<x>[^/]+)/led", lambda g, b: ("Turned identify light " + ("on" if b.get("on") else "off"), g["x"])),
    ("POST", r"/api/hardware/(?P<x>[^/]+)/logs/sel/clear", lambda g, b: ("Cleared system event log", g["x"])),
    ("DELETE", r"/api/hardware/(?P<x>[^/]+)/jobs/(?P<j>[^/]+)", lambda g, b: ("Deleted server job", f"{g['j']} on {g['x']}")),
    ("POST", r"/api/hardware/(?P<x>[^/]+)/storage/[^/]+/volumes", lambda g, b: ("Created virtual disk on server", f"{b.get('name') or 'unnamed'} ({b.get('level')}) on {g['x']}")),
    ("DELETE", r"/api/hardware/(?P<x>[^/]+)/storage/[^/]+/volumes/(?P<v>[^/]+)", lambda g, b: ("Deleted virtual disk on server", f"{g['v']} on {g['x']}")),
    ("POST", r"/api/hardware/(?P<x>[^/]+)/storage/[^/]+/volumes/(?P<v>[^/]+)/initialize", lambda g, b: ("Initialized virtual disk on server", f"{g['v']} on {g['x']}")),
    ("POST", r"/api/hardware/(?P<x>[^/]+)/storage/drives/(?P<d>[^/]+)/spare", lambda g, b: ("Made disk a hot spare" if b.get("on") else "Removed hot spare", f"{g['d']} on {g['x']}")),
    ("PUT", r"/api/hardware/(?P<x>[^/]+)/config/boot-once", lambda g, b: ("Set one-time boot of server", f"{g['x']}: {b.get('target')}")),
    ("PUT", r"/api/hardware/(?P<x>[^/]+)/config/boot-order", lambda g, b: ("Changed boot order of server", g["x"])),
    ("PUT", r"/api/hardware/(?P<x>[^/]+)/config/power", lambda g, b: ("Changed power settings of server", f"{g['x']}: cap {b.get('cap_watts') or 'none'}")),
    ("PUT", r"/api/hardware/(?P<x>[^/]+)/config/asset-tag", lambda g, b: ("Changed asset tag of server", g["x"])),
    ("POST", r"/api/hardware/(?P<x>[^/]+)/config/media/(?P<d>[^/]+)/insert", lambda g, b: ("Connected virtual media on server", f"{g['x']}: {str(b.get('url'))[:120]}")),
    ("POST", r"/api/hardware/(?P<x>[^/]+)/config/media/(?P<d>[^/]+)/eject", lambda g, b: ("Disconnected virtual media on server", g["x"])),
    ("PUT", r"/api/hardware/(?P<x>[^/]+)/bios", lambda g, b: ("Changed BIOS settings of server", f"{g['x']}: {', '.join(list(b.get('attributes') or {})[:12])}")),
    ("DELETE", r"/api/hardware/(?P<x>[^/]+)/bios/pending", lambda g, b: ("Discarded pending BIOS settings of server", g["x"])),
    ("POST", r"/api/hardware/(?P<x>[^/]+)/profile/export", lambda g, b: ("Exported configuration profile of server", g["x"])),
    ("POST", r"/api/hardware/(?P<x>[^/]+)/profile/import", lambda g, b: ("Imported configuration profile into server", g["x"])),
    ("POST", r"/api/hardware/(?P<x>[^/]+)/firmware/url", lambda g, b: ("Started firmware update on server", f"{g['x']}: {str(b.get('url'))[:120]}")),
    ("POST", r"/api/hardware/(?P<x>[^/]+)/firmware/upload", lambda g, b: ("Started firmware update on server", f"{g['x']}: {str(b.get('filename'))[:120]}")),
    ("POST", r"/api/hardware/(?P<x>[^/]+)/firmware/rollback", lambda g, b: ("Started firmware rollback on server", f"{g['x']}: {str(b.get('id'))[:80]}")),
    ("POST", r"/api/hardware/(?P<x>[^/]+)/controller/restart", lambda g, b: ("Restarted controller of server", g["x"])),
    ("POST", r"/api/hardware/(?P<x>[^/]+)/support-report", lambda g, b: ("Collected support report of server", g["x"])),
    ("POST", r"/api/hardware/(?P<x>[^/]+)/diagnostics/run", lambda g, b: ("Started diagnostics on server", g["x"])),
    ("PUT", r"/api/hardware/(?P<x>[^/]+)/settings", lambda g, b: ("Changed controller settings of server", f"{g['x']}: {', '.join(list(b.get('attributes') or {})[:12])}")),
    ("PUT", r"/api/hardware/(?P<x>[^/]+)/settings/users/(?P<n>[^/]+)", lambda g, b: ("Saved controller account on server", f"{b.get('name')} ({b.get('role')}) on {g['x']}")),
    ("DELETE", r"/api/hardware/(?P<x>[^/]+)/settings/users/(?P<n>[^/]+)", lambda g, b: ("Removed controller account on server", f"place {g['n']} on {g['x']}")),
    ("POST", r"/api/hardware/(?P<x>[^/]+)/notes", lambda g, b: ("Added a note to server", g["x"])),
    ("DELETE", r"/api/hardware/(?P<x>[^/]+)/notes/(?P<n>[^/]+)", lambda g, b: ("Deleted a note of server", g["x"])),
]


# ------------------------------------------------------------- Redfish ---
class Redfish:
    """One controller. Every request opens its own connection, checks the certificate, then signs in with the account."""

    def __init__(self, host: str, user: str = "", password: str = "", fingerprint: Optional[str] = None, timeout: int = 15):
        name, _, port = host.partition(":")
        self.host, self.name, self.port = host, name, int(port or 443)
        self.fingerprint, self.timeout = fingerprint, timeout
        self.auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode() if user else None
        self.seen = None                      # the certificate the controller showed on the last request

    def request(self, method: str, path: str, body: Optional[dict] = None, sign_in: bool = True):
        """Returns (status, parsed answer). Raises HTTPException for anything that is not an answer of the controller."""
        context = ssl.create_default_context()
        context.check_hostname, context.verify_mode = False, ssl.CERT_NONE      # self-signed: the fingerprint below is the check
        conn = http.client.HTTPSConnection(self.name, self.port, timeout=self.timeout, context=context)
        try:
            conn.connect()
            self.seen = hashlib.sha256(conn.sock.getpeercert(binary_form=True)).hexdigest()
            if self.fingerprint and not secrets.compare_digest(self.seen, self.fingerprint):
                raise HTTPException(502, f"{self.host} shows a different certificate than when it was added, so the portal did not sign in. "
                                         "If the controller's certificate was renewed, edit the server and confirm the new certificate.")
            headers = {"Accept": "application/json", "OData-Version": "4.0"}
            if sign_in and self.auth:
                headers["Authorization"] = self.auth
            data = None
            if body is not None:
                data = json.dumps(body).encode()
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=data, headers=headers)
            response = conn.getresponse()
            raw = response.read()
            try:
                parsed = json.loads(raw) if raw else None
            except ValueError:
                parsed = None
            return response.status, parsed
        except ssl.SSLError as exc:
            raise HTTPException(502, f"{self.host} did not complete a secure connection ({exc.reason or exc}). Is this the address of the controller?")
        except (socket.timeout, TimeoutError):
            raise HTTPException(502, f"{self.host} did not answer in time.")
        except (OSError, http.client.HTTPException) as exc:
            raise HTTPException(502, f"{self.host} cannot be reached: {exc}.")
        finally:
            conn.close()

    @staticmethod
    def reason(parsed) -> str:
        """The controller's own words for a refused request."""
        parsed = parsed if isinstance(parsed, dict) else {}
        error = parsed.get("error") or parsed
        info = error.get("@Message.ExtendedInfo") or []
        return (info[0].get("Message") if info else None) or error.get("message") or "no reason given"

    def call(self, method: str, path: str, body: Optional[dict] = None):
        status, parsed = self.request(method, path, body)
        if status == 401:
            raise HTTPException(502, f"{self.host} refuses the user name or password that the portal has for it.")
        if status == 403:
            raise HTTPException(502, f"The account the portal uses on {self.host} is not allowed to do this: {self.reason(parsed)}")
        if status >= 400:
            raise HTTPException(409 if status == 409 else 404 if status == 404 else 502, self.reason(parsed))
        return parsed

    def get(self, path: str):
        return self.call("GET", path)

    def first(self, *paths):
        """The first of several addresses that exists: older and newer controllers keep some things in different places."""
        for path in paths:
            status, parsed = self.request("GET", path)
            if status == 200:
                return parsed
            if status == 401:
                raise HTTPException(502, f"{self.host} refuses the user name or password that the portal has for it.")
        return None


def gather(**calls) -> dict:
    """Runs several requests at once. A part that fails becomes None; the first failure is kept under '_error'."""
    futures = {key: _pool.submit(call) for key, call in calls.items()}
    out = {}
    for key, future in futures.items():
        try:
            out[key] = future.result()
        except HTTPException as exc:
            out[key] = None
            out.setdefault("_error", exc.detail)
    return out


def members(collection) -> list:
    return [m for m in ((collection or {}).get("Members") or []) if len(m) > 1]       # expanded members only


def health(status) -> str:
    """'ok', 'warning', 'critical' or 'unknown' from a Redfish Status object or health word."""
    word = (status.get("HealthRollup") or status.get("Health")) if isinstance(status, dict) else status
    return {"ok": "ok", "warning": "warning", "critical": "critical"}.get(str(word or "").lower(), "unknown")


# ------------------------------------------------------- stored servers ---
def load_servers() -> dict:
    return core.load_json(SERVERS_FILE, {})


def save_servers(servers: dict):
    core.save_json(SERVERS_FILE, servers)
    os.chmod(SERVERS_FILE, 0o600)              # holds the controllers' passwords


def server_for(request: Request, name: str) -> dict:
    server = load_servers().get(name)
    if server is None or not core.allowed(request.state.user["regions"], server.get("region") or core.DEFAULT_REGION):
        raise HTTPException(404, f"There is no server named '{name}'.")
    return dict(server, name=name)


def client(server: dict, timeout: int = 15) -> Redfish:
    return Redfish(server["host"], server["user"], server["password"], server.get("fingerprint"), timeout)


def controller_kind(manager: dict, root: dict) -> str:
    """'iDRAC9', 'iDRAC8', or what the controller calls itself."""
    model, firmware = str(manager.get("Model") or ""), str(manager.get("FirmwareVersion") or "")
    if "Dell" in str(root.get("Vendor") or "") + str(root.get("Product") or "") or "Monolithic" in model or "Modular" in model:
        generation = re.match(r"(\d+)G", model)
        if generation:
            return "iDRAC8" if int(generation.group(1)) <= 13 else "iDRAC9"
        return "iDRAC8" if firmware[:2] in ("1.", "2.") else "iDRAC9"
    return str(root.get("Product") or root.get("Vendor") or "Redfish controller")[:40]


def identity(rf: Redfish) -> dict:
    """What a controller says about itself and its server; used when adding a server and for the list."""
    status, root = rf.request("GET", "/redfish/v1", sign_in=False)
    if status != 200 or not isinstance(root, dict) or "RedfishVersion" not in root:
        raise HTTPException(400, f"{rf.host} answers, but not as a server management controller (no Redfish service). Give the address of the iDRAC, not of the operating system.")
    system, manager = rf.get(SYSTEM), rf.get(MANAGER)
    return {"model": system.get("Model") or "", "service_tag": system.get("SKU") or "", "controller": controller_kind(manager, root),
            "firmware": manager.get("FirmwareVersion") or "", "generation": str(manager.get("Model") or "").split(" ")[0],
            "bios": system.get("BiosVersion") or "", "host_name": system.get("HostName") or "", "power": str(system.get("PowerState") or "").lower(),
            "health": health(system.get("Status")), "fingerprint": rf.seen}


def summary(name: str, server: dict, fresh: bool = False) -> dict:
    cached = _summaries.get(name)
    if cached and time.time() - cached[0] < (2 if fresh else SUMMARY_SECONDS):      # a Refresh is not repeated within two seconds
        return cached[1]
    try:
        system = client(server, timeout=6).get(SYSTEM)
        data = {"online": True, "power": str(system.get("PowerState") or "").lower(), "health": health(system.get("Status")), "host_name": system.get("HostName") or ""}
    except HTTPException as exc:
        data = {"online": False, "power": "unknown", "health": "unknown", "host_name": "", "error": exc.detail}
    _summaries[name] = (time.time(), data)
    return data


def public(name: str, server: dict) -> dict:
    out = {"name": name, **{key: server.get(key) or "" for key in ("host", "user", "region", "node", "model", "service_tag", "controller", "firmware", "generation", "created", "created_by")}}
    if out["node"] and out["node"] not in [n["name"] for n in core.load_nodes()]:
        out["node"] = ""                       # the node was removed from the portal: the link no longer points anywhere
    return out


# ------------------------------------------------------- list, add, edit ---
@router.get("/api/hardware")
def list_servers(request: Request, fresh: bool = False):
    servers = {name: s for name, s in load_servers().items() if core.allowed(request.state.user["regions"], s.get("region") or core.DEFAULT_REGION)}
    states = dict(zip(servers, _pool.map(lambda item: summary(item[0], item[1], fresh), list(servers.items()))))
    return [dict(public(name, server), **states[name]) for name, server in sorted(servers.items())]


class ServerProbe(BaseModel):
    host: str
    user: str
    password: str


class ServerSpec(ServerProbe):
    name: str
    region: str = core.DEFAULT_REGION
    node: str = ""                             # the KVM node that runs on this server, if any
    fingerprint: Optional[str] = None          # the certificate the user saw and accepted when the server was inspected


class ServerChange(BaseModel):
    region: Optional[str] = None
    node: Optional[str] = None
    host: Optional[str] = None
    user: Optional[str] = None
    password: Optional[str] = None             # empty or missing = keep the stored one
    accept_certificate: bool = False           # take the certificate the controller shows now as the one to trust


def check_address(host: str, user: str) -> tuple:
    host, user = re.sub(r"^https?://", "", host.strip()).rstrip("/"), user.strip()
    if not HOST_RE.match(host) or (":" in host and not 0 < int(host.rsplit(":", 1)[1]) < 65536):
        raise HTTPException(400, "Address: the IP address or name of the controller, for example 10.20.30.40 (add :port only if it is not 443).")
    if not user or len(user) > 64 or any(ord(ch) < 33 for ch in user):
        raise HTTPException(400, "Give the user name of an account on the controller.")
    return host, user


def check_placement(region: str, node: str, user: dict):
    if region not in [r["name"] for r in core.load_regions()] or not core.allowed(user["regions"], region):
        raise HTTPException(400, "Choose a region you have access to.")
    if node and node not in [n["name"] for n in core.load_nodes()]:
        raise HTTPException(400, f"There is no KVM node named '{node}'.")


def check_node_free(node: str, name: str):
    """A KVM node runs on one physical server: it can be linked to only one."""
    other = next((other for other, s in load_servers().items() if node and s.get("node") == node and other != name), None)
    if other:
        raise HTTPException(409, f"The KVM node '{node}' is already linked to the server '{other}'. Unlink it there first.")


def sign_in_check(rf: Redfish) -> dict:
    try:
        return identity(rf)
    except HTTPException as exc:
        if "refuses the user name or password" in str(exc.detail):
            raise HTTPException(400, f"{rf.host} does not accept this user name and password.")
        raise


@router.post("/api/hardware/inspect")
def inspect_server(body: ServerProbe):
    """Signs in to a controller once and reports what is there, before anything is saved."""
    host, user = check_address(body.host, body.user)
    known = next((name for name, s in load_servers().items() if s["host"] == host), None)
    if known:
        raise HTTPException(409, f"This controller is already in the portal as '{known}'.")
    return dict(sign_in_check(Redfish(host, user, body.password)), host=host)


@router.post("/api/hardware")
def add_server(body: ServerSpec, request: Request):
    if not core.NAME_RE.match(body.name):
        raise HTTPException(400, "Name: lowercase letters, digits and '-', at most 30 characters.")
    host, user = check_address(body.host, body.user)
    check_placement(body.region, body.node, request.state.user)
    check_node_free(body.node, body.name)
    found = sign_in_check(Redfish(host, user, body.password, body.fingerprint or None))
    with core._data_lock:
        servers = load_servers()
        if body.name in servers:
            raise HTTPException(409, f"A server named '{body.name}' already exists.")
        if any(s["host"] == host for s in servers.values()):
            raise HTTPException(409, "This controller is already in the portal.")
        servers[body.name] = {"host": host, "user": user, "password": body.password, "fingerprint": found["fingerprint"], "region": body.region, "node": body.node,
                              **{key: found[key] for key in ("model", "service_tag", "controller", "firmware", "generation")}, **core.stamp()}
        save_servers(servers)
    return public(body.name, servers[body.name])


@router.put("/api/hardware/{name}")
def change_server(name: str, body: ServerChange, request: Request):
    server = server_for(request, name)
    region = body.region if body.region is not None else server.get("region") or core.DEFAULT_REGION
    node = body.node if body.node is not None else server.get("node") or ""
    check_placement(region, node, request.state.user)
    check_node_free(node, name)
    host, user = check_address(body.host or server["host"], body.user or server["user"])
    if host != server["host"] and not body.password:
        # the saved password goes to whatever answers at the address: never to a new address without typing it again
        raise HTTPException(400, "The address changed: type the password of the controller account again.")
    password = body.password or server["password"]
    changed = (host, user, password) != (server["host"], server["user"], server["password"]) or body.accept_certificate
    found = sign_in_check(Redfish(host, user, password, None if body.accept_certificate or host != server["host"] else server.get("fingerprint"))) if changed else None
    with core._data_lock:
        servers = load_servers()
        if name not in servers:
            raise HTTPException(404, f"There is no server named '{name}'.")
        servers[name].update(host=host, user=user, password=password, region=region, node=node)
        if found:
            servers[name].update({key: found[key] for key in ("fingerprint", "model", "service_tag", "controller", "firmware", "generation")})
        save_servers(servers)
    _summaries.pop(name, None)
    return public(name, servers[name])


@router.delete("/api/hardware/{name}")
def remove_server(name: str, request: Request):
    server_for(request, name)
    with core._data_lock:
        servers = load_servers()
        servers.pop(name, None)
        save_servers(servers)
        notes = core.load_json(NOTES_FILE, {})
        if notes.pop(name, None) is not None:
            core.save_json(NOTES_FILE, notes)
    _summaries.pop(name, None)
    return {"ok": True}                        # nothing changes on the server itself; the portal only forgets it


# ---------------------------------------------------------- dashboard ---
def log_entries(collection, limit: int = 200) -> list:
    out = [{"id": str(e.get("Id") or ""), "time": e.get("Created") or "", "message": e.get("Message") or "", "message_id": e.get("MessageId") or "",
            "severity": health(e.get("Severity"))} for e in members(collection)]
    return sorted(out, key=lambda e: (e["time"], e["id"].zfill(12)), reverse=True)[:limit]


def job_list(collection) -> list:
    out = [{"id": j.get("Id") or "", "name": j.get("Name") or "", "state": j.get("JobState") or "", "percent": j.get("PercentComplete") or 0,
            "message": j.get("Message") or "", "started": j.get("StartTime") or "", "ended": j.get("EndTime") or ""} for j in members(collection)]
    return sorted(out, key=lambda j: (j["started"] or "", j["id"]), reverse=True)


JOB_GROUPS = {"pending": ("New", "Scheduled", "Scheduling", "Downloaded", "Waiting", "Paused", "ReadyForExecution"), "running": ("Running", "Downloading", "Starting", "RebootPending"),
              "failed": ("Failed", "CompletedWithErrors", "RebootFailed")}


def job_group(state: str) -> str:
    return next((group for group, states in JOB_GROUPS.items() if state in states), "completed")


def read_sel(rf: Redfish):
    return rf.first(MANAGER + "/LogServices/Sel/Entries" + EXPAND, MANAGER + "/Logs/Sel" + EXPAND)


def read_jobs(rf: Redfish):
    return rf.first(MANAGER + "/Jobs" + EXPAND, MANAGER + "/Oem/Dell/Jobs" + EXPAND)


def read_licenses(rf: Redfish):
    return rf.first("/redfish/v1/LicenseService/Licenses" + EXPAND, MANAGER + "/Oem/Dell/DellLicenses" + EXPAND, "/redfish/v1/Dell/Managers/iDRAC.Embedded.1/DellLicenseCollection" + EXPAND)


def license_name(entry: dict) -> str:
    described = entry.get("LicenseDescription")
    return str((described[0] if isinstance(described, list) and described else described) or entry.get("Name") or "")


def notes_of(name: str) -> list:
    return core.load_json(NOTES_FILE, {}).get(name, [])


@router.get("/api/hardware/{name}/dashboard")
def dashboard(name: str, request: Request):
    server = server_for(request, name)
    rf = client(server)
    got = gather(system=lambda: rf.get(SYSTEM), manager=lambda: rf.get(MANAGER), nic=lambda: rf.first(MANAGER + "/EthernetInterfaces/NIC.1"),
                 os=lambda: rf.first("/redfish/v1/Managers/System.Embedded.1/Attributes", MANAGER + "/Oem/Dell/DellAttributes/System.Embedded.1"),
                 licenses=lambda: read_licenses(rf), sel=lambda: read_sel(rf), jobs=lambda: read_jobs(rf), power=lambda: rf.first(CHASSIS + "/Power"))
    system, manager = got["system"], got["manager"] or {}
    if system is None:
        raise HTTPException(502, got.get("_error") or f"{server['host']} did not answer.")
    dell = ((system.get("Oem") or {}).get("Dell") or {}).get("DellSystem") or {}
    nic, attributes = got["nic"] or {}, (got["os"] or {}).get("Attributes") or {}
    jobs = job_list(got["jobs"])
    counts = {group: sum(1 for j in jobs if job_group(j["state"]) == group) for group in ("pending", "running", "completed", "failed")}
    reset = ((system.get("Actions") or {}).get("#ComputerSystem.Reset") or {}).get("ResetType@Redfish.AllowableValues") or []
    led = system.get("LocationIndicatorActive")
    if led is None:
        led = system.get("IndicatorLED") == "Blinking"
    cpu, ram = system.get("ProcessorSummary") or {}, system.get("MemorySummary") or {}
    rollups = [("Processors", dell.get("CPURollupStatus") or cpu.get("Status")), ("Memory", dell.get("SysMemPrimaryStatus") or ram.get("Status")),
               ("Storage", dell.get("StorageRollupStatus")), ("Fans", dell.get("FanRollupStatus")), ("Power supplies", dell.get("PSRollupStatus")),
               ("Temperatures", dell.get("TempRollupStatus")), ("Voltages", dell.get("VoltRollupStatus")), ("Batteries", dell.get("BatteryRollupStatus")),
               ("Intrusion", dell.get("IntrusionRollupStatus"))]
    control = ((got["power"] or {}).get("PowerControl") or [{}])[0]
    state = str(system.get("PowerState") or "").lower()
    _summaries[name] = (time.time(), {"online": True, "power": state, "health": health(system.get("Status")), "host_name": system.get("HostName") or ""})
    return {
        "server": public(name, server),
        "health": health(system.get("Status")), "rollups": [{"name": label, "health": health(value)} for label, value in rollups if value],
        "power": state, "led": bool(led),
        "power_actions": [action for action, (types, _text) in POWER_ACTIONS.items() if any(t in reset for t in types)],
        "info": {"model": system.get("Model") or "", "host_name": system.get("HostName") or attributes.get("ServerOS.1.HostName") or "",
                 "os": attributes.get("ServerOS.1.OSName") or "", "os_version": attributes.get("ServerOS.1.OSVersion") or "",
                 "service_tag": system.get("SKU") or "", "asset_tag": system.get("AssetTag") or "", "serial": system.get("SerialNumber") or "",
                 "bios": system.get("BiosVersion") or "", "controller": server.get("controller") or "", "firmware": manager.get("FirmwareVersion") or "",
                 "ip": next((a.get("Address") for a in nic.get("IPv4Addresses") or [] if a.get("Address")), ""), "mac": nic.get("MACAddress") or "",
                 "licenses": [text for text in map(license_name, members(got["licenses"])) if text], "cpu": cpu.get("Model") or "", "cpu_count": cpu.get("Count") or 0,
                 "memory_gb": ram.get("TotalSystemMemoryGiB") or 0, "watts": control.get("PowerConsumedWatts")},
        "logs": log_entries(got["sel"], 10), "jobs": counts, "notes": notes_of(name),
    }


# ------------------------------------------------- power and identify ---
class PowerAction(BaseModel):
    action: str


@router.post("/api/hardware/{name}/power")
def power(name: str, body: PowerAction, request: Request):
    server = server_for(request, name)
    if body.action not in POWER_ACTIONS:
        raise HTTPException(400, "Unknown power action.")
    rf = client(server)
    system = rf.get(SYSTEM)
    offered = ((system.get("Actions") or {}).get("#ComputerSystem.Reset") or {}).get("ResetType@Redfish.AllowableValues") or []
    kind = next((t for t in POWER_ACTIONS[body.action][0] if t in offered or not offered), None)
    if kind is None:
        raise HTTPException(409, f"This controller ({server.get('controller') or 'unknown'}) does not offer that power action.")
    rf.call("POST", SYSTEM + "/Actions/ComputerSystem.Reset", {"ResetType": kind})
    _summaries.pop(name, None)
    return {"ok": True, "sent": kind}


class Light(BaseModel):
    on: bool


@router.post("/api/hardware/{name}/led")
def identify(name: str, body: Light, request: Request):
    rf = client(server_for(request, name))
    status, parsed = rf.request("PATCH", SYSTEM, {"LocationIndicatorActive": body.on})
    if status >= 400:                          # older controllers know only the earlier way
        status, parsed = rf.request("PATCH", CHASSIS, {"IndicatorLED": "Blinking" if body.on else "Lit"})
    if status >= 400:
        raise HTTPException(502, "The identify light could not be switched: " + rf.reason(parsed))
    return {"ok": True, "on": body.on}


# ------------------------------------------------- system: health, inventory ---
def present(item: dict) -> bool:
    return ((item.get("Status") or {}).get("State") or "Enabled") != "Absent"


@router.get("/api/hardware/{name}/system")
def system_details(name: str, request: Request):
    server = server_for(request, name)
    rf = client(server)
    got = gather(thermal=lambda: rf.first(CHASSIS + "/Thermal"), power=lambda: rf.first(CHASSIS + "/Power"),
                 cpus=lambda: rf.first(SYSTEM + "/Processors" + EXPAND), memory=lambda: rf.first(SYSTEM + "/Memory" + EXPAND),
                 nics=lambda: rf.first(SYSTEM + "/EthernetInterfaces" + EXPAND), firmware=lambda: rf.first("/redfish/v1/UpdateService/FirmwareInventory" + EXPAND))
    if all(got[key] is None for key in ("thermal", "power", "cpus", "memory")):
        raise HTTPException(502, got.get("_error") or f"{server['host']} did not answer.")
    thermal, supply = got["thermal"] or {}, got["power"] or {}
    control = (supply.get("PowerControl") or [{}])[0]
    metrics = control.get("PowerMetrics") or {}
    return {
        "temperatures": [{"name": t.get("Name") or "", "celsius": t.get("ReadingCelsius"), "warning": t.get("UpperThresholdNonCritical"), "critical": t.get("UpperThresholdCritical"),
                          "health": health(t.get("Status"))} for t in thermal.get("Temperatures") or [] if present(t)],
        "fans": [{"name": f.get("FanName") or f.get("Name") or "", "rpm": f.get("Reading"), "health": health(f.get("Status"))} for f in thermal.get("Fans") or [] if present(f)],
        "power_supplies": [{"name": p.get("Name") or "", "model": p.get("Model") or "", "capacity_watts": p.get("PowerCapacityWatts"), "input_watts": p.get("PowerInputWatts"),
                            "output_watts": p.get("PowerOutputWatts"), "input_volts": p.get("LineInputVoltage"), "firmware": p.get("FirmwareVersion") or "",
                            "serial": p.get("SerialNumber") or "", "health": health(p.get("Status"))} for p in supply.get("PowerSupplies") or [] if present(p)],
        "voltages": [{"name": v.get("Name") or "", "volts": v.get("ReadingVolts"), "health": health(v.get("Status"))} for v in supply.get("Voltages") or [] if present(v)],
        "power": {"watts": control.get("PowerConsumedWatts"), "capacity_watts": control.get("PowerCapacityWatts"), "average_watts": metrics.get("AverageConsumedWatts"),
                  "peak_watts": metrics.get("MaxConsumedWatts"), "lowest_watts": metrics.get("MinConsumedWatts"), "minutes": metrics.get("IntervalInMin"),
                  "cap_watts": (control.get("PowerLimit") or {}).get("LimitInWatts"),
                  "redundancy": next((r.get("Mode") or "" for r in supply.get("Redundancy") or []), "")},
        "processors": [{"name": c.get("Name") or c.get("Id") or "", "model": c.get("Model") or "", "cores": c.get("TotalCores"), "threads": c.get("TotalThreads"),
                        "health": health(c.get("Status"))} for c in members(got["cpus"]) if present(c)],
        "memory": [{"name": m.get("DeviceLocator") or m.get("Name") or "", "gb": round((m.get("CapacityMiB") or 0) / 1024), "type": m.get("MemoryDeviceType") or "",
                    "mhz": m.get("OperatingSpeedMhz"), "maker": m.get("Manufacturer") or "", "part": (m.get("PartNumber") or "").strip(), "serial": m.get("SerialNumber") or "",
                    "health": health(m.get("Status"))} for m in members(got["memory"]) if present(m)],
        "nics": [{"name": n.get("Id") or "", "description": n.get("Description") or n.get("Name") or "", "mac": n.get("MACAddress") or "", "mbps": n.get("SpeedMbps"),
                  "link": n.get("LinkStatus") or "", "health": health(n.get("Status"))} for n in members(got["nics"])],
        "firmware": sorted(({"name": f.get("Name") or "", "version": f.get("Version") or "", "id": f.get("Id") or ""} for f in members(got["firmware"])
                            if not str(f.get("Id") or "").startswith("Previous")), key=lambda f: f["name"]),
    }


# -------------------------------------------------------------- storage ---
STORAGE = SYSTEM + "/Storage"
RAID_SERVICE = SYSTEM + "/Oem/Dell/DellRaidService/Actions/DellRaidService."
STORAGE_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,120}$")
RAID_NAMES = {"RAID0": "RAID 0", "RAID1": "RAID 1", "RAID5": "RAID 5", "RAID6": "RAID 6", "RAID10": "RAID 10", "RAID50": "RAID 50", "RAID60": "RAID 60"}
VOLUME_TYPES = {"NonRedundant": "RAID0", "Mirrored": "RAID1", "StripedWithParity": "RAID5", "SpannedMirrors": "RAID10", "SpannedStripesWithParity": "RAID50"}
GIB = 1024 ** 3


def last_part(reference) -> str:
    return str((reference or {}).get("@odata.id") or "").rstrip("/").rsplit("/", 1)[-1]


def raid_changes(server: dict) -> bool:
    """Whether the portal changes RAID on this controller. iDRAC8 only shows its storage over Redfish."""
    return server.get("controller") != "iDRAC8"


def storage_id(value: str) -> str:
    if not STORAGE_ID_RE.match(value):
        raise HTTPException(400, "That is not a disk or controller of this server.")
    return value


def job_from(rf: Redfish, status: int, parsed, headers_job: Optional[str] = None) -> dict:
    if status >= 400:
        raise HTTPException(409 if status in (400, 409) else 404 if status == 404 else 502, rf.reason(parsed))
    return {"ok": True}


@router.get("/api/hardware/{name}/storage")
def storage(name: str, request: Request):
    server = server_for(request, name)
    rf = client(server)
    found = rf.first(STORAGE + EXPAND)
    if found is None:
        raise HTTPException(502, "This controller did not hand out its storage.")
    controllers = []
    for entry in members(found):
        if not entry.get("Drives") and not entry.get("StorageControllers"):
            continue
        cid = entry.get("Id") or last_part(entry)
        references = [d.get("@odata.id") for d in entry.get("Drives") or [] if d.get("@odata.id")]
        volumes_at = (entry.get("Volumes") or {}).get("@odata.id") or f"{STORAGE}/{cid}/Volumes"
        fetched = list(_pool.map(lambda path: rf.first(path), references + [volumes_at + EXPAND]))
        card = (entry.get("StorageControllers") or [{}])[0]
        drives = []
        for d in fetched[:-1]:
            if not d:
                continue
            dell = ((d.get("Oem") or {}).get("Dell") or {}).get("DellPhysicalDisk") or {}
            spare = (d.get("HotspareType") or "None") != "None"
            in_volume = bool((d.get("Links") or {}).get("Volumes"))
            drives.append({"id": d.get("Id") or "", "name": d.get("Name") or "", "slot": dell.get("Slot"), "gb": round((d.get("CapacityBytes") or 0) / GIB), "media": d.get("MediaType") or "",
                           "protocol": d.get("Protocol") or "", "maker": (d.get("Manufacturer") or "").strip(), "model": (d.get("Model") or "").strip(), "serial": d.get("SerialNumber") or "",
                           "firmware": d.get("Revision") or "", "state": dell.get("RaidStatus") or ("Spare" if spare else "Online" if in_volume else "Ready"), "spare": spare,
                           "free": not spare and not in_volume, "failing": bool(d.get("FailurePredicted")), "life_left": d.get("PredictedMediaLifeLeftPercent"),
                           "blinking": d.get("LocationIndicatorActive"), "volume": next((last_part(v) for v in (d.get("Links") or {}).get("Volumes") or []), ""), "health": health(d.get("Status"))})
        volumes = []
        for v in members(fetched[-1]):
            level = v.get("RAIDType") or VOLUME_TYPES.get(v.get("VolumeType") or "", "")
            volumes.append({"id": v.get("Id") or "", "name": v.get("Name") or "", "gb": round((v.get("CapacityBytes") or 0) / GIB), "level": RAID_NAMES.get(level, level or "-"),
                            "drives": [last_part(d) for d in (v.get("Links") or {}).get("Drives") or []], "health": health(v.get("Status")),
                            "working": "; ".join(f"{o.get('OperationName')} {o.get('PercentageComplete')}%" for o in v.get("Operations") or [])})
        offered = [level for level in card.get("SupportedRAIDTypes") or [] if level in RAID_NAMES]
        controllers.append({"id": cid, "name": entry.get("Name") or cid, "model": card.get("Model") or entry.get("Name") or "", "firmware": card.get("FirmwareVersion") or "",
                            "health": health(entry.get("Status")), "levels": [{"id": level, "name": RAID_NAMES[level]} for level in offered] if raid_changes(server) else [],
                            "drives": sorted(drives, key=lambda d: (d["slot"] is None, d["slot"] or 0, d["name"])), "volumes": sorted(volumes, key=lambda v: v["id"])})
    return {"changes": raid_changes(server), "controllers": controllers}


def need_raid(server: dict):
    if not raid_changes(server):
        raise HTTPException(409, "Changing RAID through the portal is not supported on iDRAC8 yet. Use the controller's own page for this server.")


class VolumeSpec(BaseModel):
    name: str = ""
    level: str
    drives: list
    size_gb: Optional[int] = None              # empty = all the room the disks give


@router.post("/api/hardware/{name}/storage/{controller}/volumes")
def create_volume(name: str, controller: str, body: VolumeSpec, request: Request):
    server = server_for(request, name)
    need_raid(server)
    controller = storage_id(controller)
    label = body.name.strip()
    if label and not re.match(r"^[A-Za-z0-9_-]{1,15}$", label):
        raise HTTPException(400, "Virtual disk name: up to 15 letters, digits, '-' or '_'.")
    if body.level not in RAID_NAMES:
        raise HTTPException(400, "Choose a RAID level.")
    drives = [storage_id(str(d)) for d in body.drives]
    if not drives or len(set(drives)) != len(drives):
        raise HTTPException(400, "Choose the physical disks for the virtual disk.")
    if body.size_gb is not None and not 1 <= body.size_gb <= 1000000:
        raise HTTPException(400, "Size: a whole number of GB, or empty to use all the room.")
    spec = {"RAIDType": body.level, "Drives": [{"@odata.id": f"{STORAGE}/{controller}/Drives/{d}"} for d in drives], "@Redfish.OperationApplyTime": "Immediate"}
    if label:
        spec["Name"] = label
    if body.size_gb:
        spec["CapacityBytes"] = body.size_gb * GIB
    rf = client(server, timeout=40)
    return job_from(rf, *rf.request("POST", f"{STORAGE}/{controller}/Volumes", spec))


@router.delete("/api/hardware/{name}/storage/{controller}/volumes/{volume}")
def delete_volume(name: str, controller: str, volume: str, request: Request):
    server = server_for(request, name)
    need_raid(server)
    rf = client(server, timeout=40)
    return job_from(rf, *rf.request("DELETE", f"{STORAGE}/{storage_id(controller)}/Volumes/{storage_id(volume)}"))


class InitializeSpec(BaseModel):
    full: bool = False                         # False = fast (seconds, clears the first blocks), True = every block (hours)


@router.post("/api/hardware/{name}/storage/{controller}/volumes/{volume}/initialize")
def initialize_volume(name: str, controller: str, volume: str, body: InitializeSpec, request: Request):
    server = server_for(request, name)
    need_raid(server)
    rf = client(server, timeout=40)
    return job_from(rf, *rf.request("POST", f"{STORAGE}/{storage_id(controller)}/Volumes/{storage_id(volume)}/Actions/Volume.Initialize", {"InitializeType": "Slow" if body.full else "Fast"}))


class DriveSwitch(BaseModel):
    on: bool


@router.post("/api/hardware/{name}/storage/drives/{drive}/blink")
def blink_drive(name: str, drive: str, body: DriveSwitch, request: Request):
    server = server_for(request, name)
    need_raid(server)
    rf = client(server)
    return job_from(rf, *rf.request("POST", RAID_SERVICE + ("BlinkTarget" if body.on else "UnBlinkTarget"), {"TargetFQDD": storage_id(drive)}))


@router.post("/api/hardware/{name}/storage/drives/{drive}/spare")
def spare_drive(name: str, drive: str, body: DriveSwitch, request: Request):
    server = server_for(request, name)
    need_raid(server)
    rf = client(server, timeout=40)
    return job_from(rf, *rf.request("POST", RAID_SERVICE + ("AssignSpare" if body.on else "UnassignSpare"), {"TargetFQDD": storage_id(drive)}))


# -------------------------------------------------------- configuration ---
SYSTEM_ATTRIBUTES = "/redfish/v1/Managers/System.Embedded.1/Attributes"
PROFILE_ACTIONS = MANAGER + "/Actions/Oem/EID_674_Manager."
BOOT_TARGETS = {"None": "Normal boot order", "Pxe": "Network (PXE)", "Cd": "Virtual CD/DVD", "Hdd": "Hard disk", "BiosSetup": "BIOS setup", "Utilities": "Lifecycle Controller",
                "UefiHttp": "Network (UEFI HTTP)", "SDCard": "SD card", "UefiTarget": "UEFI device path"}
PS_POLICIES = ["Not Redundant", "A/B Grid Redundant"]
MEDIA_NAMES = {"CD": "Virtual CD/DVD", "RemovableDisk": "Virtual removable disk", "1": "Virtual CD/DVD", "2": "Virtual removable disk"}


def settings_changes(server: dict) -> bool:
    """Whether the portal changes BIOS, boot order, virtual media and profiles on this controller (not on iDRAC8 yet)."""
    return server.get("controller") != "iDRAC8"


def need_settings(server: dict, what: str):
    if not settings_changes(server):
        raise HTTPException(409, f"{what} through the portal is not supported on iDRAC8 yet. Use the controller's own page for this server.")


def done(rf: Redfish, status: int, parsed) -> dict:
    if status >= 400:
        raise HTTPException(409 if status in (400, 409, 500) else 404 if status == 404 else 502, rf.reason(parsed))
    return {"ok": True}


def read_media(rf: Redfish) -> list:
    found = rf.first(MANAGER + "/VirtualMedia" + EXPAND, SYSTEM + "/VirtualMedia" + EXPAND)
    return [{"id": m.get("Id") or "", "name": MEDIA_NAMES.get(str(m.get("Id")), m.get("Name") or str(m.get("Id"))), "inserted": bool(m.get("Inserted")), "image": m.get("Image") or "",
             "at": str(m.get("@odata.id") or "")} for m in members(found)]


@router.get("/api/hardware/{name}/config")
def configuration(name: str, request: Request):
    server = server_for(request, name)
    rf = client(server)
    got = gather(system=lambda: rf.get(SYSTEM), options=lambda: rf.first(SYSTEM + "/BootOptions" + EXPAND), power=lambda: rf.first(CHASSIS + "/Power"),
                 attributes=lambda: rf.first(SYSTEM_ATTRIBUTES, MANAGER + "/Oem/Dell/DellAttributes/System.Embedded.1"), media=lambda: read_media(rf))
    system = got["system"]
    if system is None:
        raise HTTPException(502, got.get("_error") or f"{server['host']} did not answer.")
    boot = system.get("Boot") or {}
    labels = {o.get("Id") or o.get("BootOptionReference"): o.get("DisplayName") or o.get("Name") or "" for o in members(got["options"])}
    control = ((got["power"] or {}).get("PowerControl") or [{}])[0]
    offered = boot.get("BootSourceOverrideTarget@Redfish.AllowableValues") or list(BOOT_TARGETS)
    once = boot.get("BootSourceOverrideTarget") if (boot.get("BootSourceOverrideEnabled") or "Disabled") != "Disabled" else "None"
    return {"changes": settings_changes(server), "power_state": str(system.get("PowerState") or "").lower(),
            "boot": {"order": [{"id": ref, "name": labels.get(ref) or ref} for ref in boot.get("BootOrder") or []], "once": once or "None",
                     "targets": [{"id": t, "name": BOOT_TARGETS[t]} for t in BOOT_TARGETS if t in offered and t != "UefiTarget"]},
            "power": {"cap_watts": (control.get("PowerLimit") or {}).get("LimitInWatts"), "capacity_watts": control.get("PowerCapacityWatts"), "watts": control.get("PowerConsumedWatts"),
                      "policy": ((got["attributes"] or {}).get("Attributes") or {}).get("ServerPwr.1.PSRedPolicy") or "", "policies": PS_POLICIES},
            "media": [{key: m[key] for key in ("id", "name", "inserted", "image")} for m in got["media"] or []], "asset_tag": system.get("AssetTag") or ""}


class BootOnce(BaseModel):
    target: str


@router.put("/api/hardware/{name}/config/boot-once")
def boot_once(name: str, body: BootOnce, request: Request):
    rf = client(server_for(request, name))
    if body.target not in BOOT_TARGETS:
        raise HTTPException(400, "Choose what the server should start from.")
    boot = {"BootSourceOverrideTarget": body.target, "BootSourceOverrideEnabled": "Disabled" if body.target == "None" else "Once"}
    return done(rf, *rf.request("PATCH", SYSTEM, {"Boot": boot}))


class BootOrder(BaseModel):
    order: list


@router.put("/api/hardware/{name}/config/boot-order")
def boot_order(name: str, body: BootOrder, request: Request):
    server = server_for(request, name)
    need_settings(server, "Changing the boot order")
    order = [storage_id(str(ref)) for ref in body.order]
    if not order or len(set(order)) != len(order):
        raise HTTPException(400, "The boot order must list every boot option once.")
    rf = client(server, timeout=40)
    return done(rf, *rf.request("PATCH", SYSTEM, {"Boot": {"BootOrder": order}}))


class PowerSettings(BaseModel):
    cap_watts: Optional[int] = None            # None = no cap
    policy: Optional[str] = None


@router.put("/api/hardware/{name}/config/power")
def power_settings(name: str, body: PowerSettings, request: Request):
    rf = client(server_for(request, name))
    if body.cap_watts is not None and not 1 <= body.cap_watts <= 100000:
        raise HTTPException(400, "Power cap: a whole number of watts, or empty for no cap.")
    if body.policy is not None and body.policy not in PS_POLICIES:
        raise HTTPException(400, "Choose a redundancy policy from the list.")
    done(rf, *rf.request("PATCH", CHASSIS + "/Power", {"PowerControl": [{"PowerLimit": {"LimitInWatts": body.cap_watts}}]}))
    if body.policy is not None:
        status, parsed = rf.request("PATCH", SYSTEM_ATTRIBUTES, {"Attributes": {"ServerPwr.1.PSRedPolicy": body.policy}})
        if status >= 400:
            status, parsed = rf.request("PATCH", MANAGER + "/Oem/Dell/DellAttributes/System.Embedded.1", {"Attributes": {"ServerPwr.1.PSRedPolicy": body.policy}})
        done(rf, status, parsed)
    return {"ok": True}


class AssetTag(BaseModel):
    value: str


@router.put("/api/hardware/{name}/config/asset-tag")
def asset_tag(name: str, body: AssetTag, request: Request):
    rf = client(server_for(request, name))
    value = body.value.strip()
    if len(value) > 63 or any(not 32 <= ord(ch) < 127 for ch in value):
        raise HTTPException(400, "Asset tag: up to 63 plain characters.")
    return done(rf, *rf.request("PATCH", SYSTEM, {"AssetTag": value}))


class MediaImage(BaseModel):
    url: str


def media_device(rf: Redfish, device: str) -> dict:
    found = next((m for m in read_media(rf) if m["id"] == device), None)
    if found is None:
        raise HTTPException(404, "This server has no such virtual drive.")
    return found


@router.post("/api/hardware/{name}/config/media/{device}/insert")
def insert_media(name: str, device: str, body: MediaImage, request: Request):
    server = server_for(request, name)
    need_settings(server, "Virtual media")
    url = body.url.strip()
    if not re.match(r"^(https?|nfs)://[^\s'\"<>]{4,400}$", url, re.I):
        raise HTTPException(400, "Give the address of an image the controller can fetch itself, for example http://10.0.0.5/isos/ubuntu.iso (http, https or nfs).")
    rf = client(server, timeout=60)
    return done(rf, *rf.request("POST", media_device(rf, device)["at"] + "/Actions/VirtualMedia.InsertMedia", {"Image": url, "Inserted": True, "WriteProtected": True}))


@router.post("/api/hardware/{name}/config/media/{device}/eject")
def eject_media(name: str, device: str, request: Request):
    server = server_for(request, name)
    need_settings(server, "Virtual media")
    rf = client(server, timeout=40)
    return done(rf, *rf.request("POST", media_device(rf, device)["at"] + "/Actions/VirtualMedia.EjectMedia", {}))


# BIOS settings: a change is kept as "pending" by the controller and applied by the BIOS at the next restart of the server.
@router.get("/api/hardware/{name}/bios")
def bios(name: str, request: Request):
    server = server_for(request, name)
    rf = client(server)
    got = gather(now=lambda: rf.first(SYSTEM + "/Bios"), pending=lambda: rf.first(SYSTEM + "/Bios/Settings"), registry=lambda: rf.first(SYSTEM + "/Bios/BiosRegistry"))
    if got["now"] is None:
        raise HTTPException(502, got.get("_error") or "This controller did not hand out the BIOS settings.")
    current, pending = got["now"].get("Attributes") or {}, (got["pending"] or {}).get("Attributes") or {}
    entries = ((got["registry"] or {}).get("RegistryEntries") or {})
    menus = {m.get("MenuName"): m.get("DisplayName") or m.get("MenuName") for m in entries.get("Menus") or []}
    known = {e.get("AttributeName"): e for e in entries.get("Attributes") or []}
    out = []
    for attribute, value in current.items():
        e = known.get(attribute) or {}
        menu = str(e.get("MenuPath") or "").strip("./").split("/")[-1]
        kind = {"Enumeration": "choice", "Integer": "number"}.get(e.get("Type"), "text")
        out.append({"name": attribute, "label": e.get("DisplayName") or attribute, "group": menus.get(menu) or menu or "Other settings", "kind": kind, "value": value,
                    "pending": pending.get(attribute), "has_pending": attribute in pending, "read_only": bool(e.get("ReadOnly")) or not e,
                    "options": [{"id": o.get("ValueName"), "name": o.get("ValueDisplayName") or o.get("ValueName")} for o in e.get("Value") or []],
                    "low": e.get("LowerBound"), "high": e.get("UpperBound"), "length": e.get("MaxLength"), "order": e.get("DisplayOrder") or 0})
    out.sort(key=lambda a: (a["group"], a["order"], a["label"]))
    return {"changes": settings_changes(server), "attributes": out, "pending": sum(1 for a in out if a["has_pending"])}


class BiosChange(BaseModel):
    attributes: dict


@router.put("/api/hardware/{name}/bios")
def change_bios(name: str, body: BiosChange, request: Request):
    server = server_for(request, name)
    need_settings(server, "Changing BIOS settings")
    if not body.attributes or len(body.attributes) > 200 or any(not re.match(r"^[A-Za-z0-9_.#-]{1,80}$", str(k)) or not isinstance(v, (str, int)) or isinstance(v, bool)
                                                                 for k, v in body.attributes.items()):
        raise HTTPException(400, "Give the BIOS settings to change.")
    rf = client(server, timeout=40)
    status, parsed = rf.request("PATCH", SYSTEM + "/Bios/Settings", {"Attributes": body.attributes, "@Redfish.SettingsApplyTime": {"ApplyTime": "OnReset"}})
    return done(rf, status, parsed)


@router.delete("/api/hardware/{name}/bios/pending")
def discard_bios(name: str, request: Request):
    server = server_for(request, name)
    need_settings(server, "Changing BIOS settings")
    rf = client(server, timeout=40)
    return done(rf, *rf.request("POST", SYSTEM + "/Bios/Settings/Actions/Oem/DellManager.ClearPending", {}))


# Server configuration profile: all the settings of a server in one file, for a backup or to give another server the same settings.
def wait_task(rf: Redfish, location: str, seconds: int = 90):
    """Follows the job a controller started until it has an answer; returns the final answer."""
    deadline = time.time() + seconds
    while time.time() < deadline:
        status, parsed = rf.request("GET", location)
        if status == 200 and not (isinstance(parsed, dict) and parsed.get("TaskState") in ("Running", "New", "Starting", "Pending")):
            return parsed
        if status >= 400:
            raise HTTPException(502, rf.reason(parsed))
        time.sleep(1.5)
    raise HTTPException(504, "The controller is still working on this. Look at the job queue in a moment.")


def start_task(rf: Redfish, path: str, body: dict) -> str:
    """Posts an action that the controller runs as a job and returns where that job can be followed."""
    context = ssl.create_default_context()
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    conn = http.client.HTTPSConnection(rf.name, rf.port, timeout=rf.timeout, context=context)
    try:
        conn.connect()
        seen = hashlib.sha256(conn.sock.getpeercert(binary_form=True)).hexdigest()
        if rf.fingerprint and not secrets.compare_digest(seen, rf.fingerprint):
            raise HTTPException(502, f"{rf.host} shows a different certificate than when it was added, so the portal did not sign in.")
        conn.request("POST", path, body=json.dumps(body).encode(), headers={"Content-Type": "application/json", "Accept": "application/json", "Authorization": rf.auth})
        response = conn.getresponse()
        raw = response.read()
        if response.status >= 400:
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = None
            raise HTTPException(409 if response.status in (400, 405, 409) else 502, rf.reason(parsed))
        location = response.getheader("Location") or ""
        if not location.startswith("/redfish/"):
            raise HTTPException(502, "The controller accepted the request but did not say where to follow it.")
        return location
    except (OSError, http.client.HTTPException) as exc:
        raise HTTPException(502, f"{rf.host} cannot be reached: {exc}.")
    finally:
        conn.close()


@router.post("/api/hardware/{name}/profile/export")
def export_profile(name: str, request: Request):
    server = server_for(request, name)
    need_settings(server, "Exporting a configuration profile")
    rf = client(server, timeout=40)
    location = start_task(rf, PROFILE_ACTIONS + "ExportSystemConfiguration", {"ExportFormat": "JSON", "ShareParameters": {"Target": "ALL"}})
    document = wait_task(rf, location)
    if not isinstance(document, dict) or "SystemConfiguration" not in document:
        raise HTTPException(502, "The controller finished the export but did not hand out the profile.")
    return {"filename": f"{name}-{server.get('service_tag') or 'server'}-profile-{time.strftime('%Y%m%d-%H%M')}.json", "content": json.dumps(document, indent=2)}


class ProfileImport(BaseModel):
    content: str


@router.post("/api/hardware/{name}/profile/import")
def import_profile(name: str, body: ProfileImport, request: Request):
    server = server_for(request, name)
    need_settings(server, "Importing a configuration profile")
    try:
        parsed = json.loads(body.content)
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("SystemConfiguration"), dict) or len(body.content) > 5_000_000:
        raise HTTPException(400, "That file is not a server configuration profile in JSON form. Use a file exported from a server here or from its controller.")
    rf = client(server, timeout=60)
    location = start_task(rf, PROFILE_ACTIONS + "ImportSystemConfiguration", {"ImportBuffer": body.content, "ShareParameters": {"Target": "ALL"}, "ShutdownType": "Graceful", "HostPowerState": "On"})
    answer = wait_task(rf, location, 120)
    if isinstance(answer, dict) and answer.get("TaskState") == "Exception":
        raise HTTPException(409, "The controller could not apply the profile: " + "; ".join(m.get("Message") or "" for m in answer.get("Messages") or []))
    return {"ok": True}


# ---------------------------------------------------------- maintenance ---
UPDATE_SERVICE = "/redfish/v1/UpdateService"
LC_ACTIONS = (MANAGER + "/Oem/Dell/DellLCService/Actions/DellLCService.", "/redfish/v1/Dell/Managers/iDRAC.Embedded.1/DellLCService/Actions/DellLCService.")
MAX_FIRMWARE_BYTES = 2 * 1024 ** 3
FIRMWARE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._()+-]{0,150}\.(exe|bin|d9|d10|efi)$", re.I)


def exchange(rf: Redfish, method: str, path: str, body=None, headers: Optional[dict] = None, timeout: Optional[int] = None) -> tuple:
    """One request that gives back everything: (status, headers, raw answer). 'body' is bytes or pieces of bytes (with a Content-Length header)."""
    context = ssl.create_default_context()
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    conn = http.client.HTTPSConnection(rf.name, rf.port, timeout=timeout or rf.timeout, context=context)
    try:
        conn.connect()
        seen = hashlib.sha256(conn.sock.getpeercert(binary_form=True)).hexdigest()
        if rf.fingerprint and not secrets.compare_digest(seen, rf.fingerprint):
            raise HTTPException(502, f"{rf.host} shows a different certificate than when it was added, so the portal did not sign in.")
        conn.request(method, path, body=body, headers={"Accept": "*/*", "Authorization": rf.auth, **(headers or {})})
        response = conn.getresponse()
        return response.status, {key.lower(): value for key, value in response.getheaders()}, response.read()
    except (socket.timeout, TimeoutError):
        raise HTTPException(502, f"{rf.host} did not answer in time.")
    except (OSError, http.client.HTTPException) as exc:
        raise HTTPException(502, f"{rf.host} cannot be reached: {exc}.")
    finally:
        conn.close()


def as_json(raw: bytes):
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None


def job_started(rf: Redfish, status: int, headers: dict, raw: bytes) -> dict:
    """The answer to an action the controller runs as a job: the job's id, or the controller's reason for refusing."""
    if status >= 400:
        raise HTTPException(409 if status in (400, 405, 409, 500) else 404 if status == 404 else 502, rf.reason(as_json(raw)))
    return {"ok": True, "job": (headers.get("location") or "").rstrip("/").rsplit("/", 1)[-1]}


def lc_action(rf: Redfish, action: str, body: dict, timeout: int = 60) -> tuple:
    """Dell's lifecycle service keeps its actions under one of two addresses, depending on the firmware."""
    answer = (404, {}, b"")
    for base in LC_ACTIONS:
        answer = exchange(rf, "POST", base + action, json.dumps(body).encode(), {"Content-Type": "application/json"}, timeout)
        if answer[0] != 404:
            break
    return answer


@router.get("/api/hardware/{name}/maintenance")
def maintenance(name: str, request: Request):
    server = server_for(request, name)
    found = client(server).first(UPDATE_SERVICE + "/FirmwareInventory" + EXPAND)
    if found is None:
        raise HTTPException(502, "This controller did not hand out its firmware list.")
    entries = members(found)
    earlier = {f.get("Name"): {"id": f.get("Id") or "", "version": f.get("Version") or ""} for f in entries if str(f.get("Id") or "").startswith("Previous")}
    installed = [{"id": f.get("Id") or "", "name": f.get("Name") or "", "version": f.get("Version") or "", "previous": earlier.get(f.get("Name"))}
                 for f in entries if str(f.get("Id") or "").startswith(("Installed", "Current")) or not re.match(r"^(Previous|Available)", str(f.get("Id") or ""))]
    return {"changes": settings_changes(server), "controller": server.get("controller") or "", "host": server["host"], "firmware": sorted(installed, key=lambda f: f["name"]),
            "simulator": simulator_state(client(server)), "catalogue": list_firmware()}


class FirmwareAddress(BaseModel):
    url: str


@router.post("/api/hardware/{name}/firmware/url")
def firmware_from_address(name: str, body: FirmwareAddress, request: Request):
    server = server_for(request, name)
    need_settings(server, "Updating firmware")
    url = body.url.strip()
    if not re.match(r"^(https?|nfs)://[^\s'\"<>]{4,400}$", url, re.I):
        raise HTTPException(400, "Give the address of an update file the controller can fetch itself, for example http://10.0.0.5/firmware/BIOS_2.20.1.EXE (http, https or nfs).")
    rf = client(server, timeout=60)
    spec = {"ImageURI": url, "TransferProtocol": url.split(":", 1)[0].upper(), "@Redfish.OperationApplyTime": "Immediate"}
    return job_started(rf, *exchange(rf, "POST", UPDATE_SERVICE + "/Actions/UpdateService.SimpleUpdate", json.dumps(spec).encode(), {"Content-Type": "application/json"}))


def push_firmware(rf: Redfish, path: str, filename: str, size: int) -> dict:
    boundary = "----kvmportal" + secrets.token_hex(12)
    parameters = json.dumps({"Targets": [], "@Redfish.OperationApplyTime": "Immediate", "Oem": {}})
    head = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"UpdateParameters\"\r\nContent-Type: application/json\r\n\r\n{parameters}\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"UpdateFile\"; filename=\"{filename}\"\r\nContent-Type: application/octet-stream\r\n\r\n").encode()
    tail = f"\r\n--{boundary}--\r\n".encode()

    def pieces():
        yield head
        with open(path, "rb") as handle:
            while True:
                block = handle.read(1024 * 1024)
                if not block:
                    break
                yield block
        yield tail
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}", "Content-Length": str(len(head) + size + len(tail))}
    return job_started(rf, *exchange(rf, "POST", UPDATE_SERVICE + "/MultipartUpload", pieces(), headers, timeout=900))


@router.post("/api/hardware/{name}/firmware/upload")
async def firmware_from_file(name: str, filename: str, request: Request):
    """Takes an update file from the browser and hands it to the controller. The file is kept only while it is passed on."""
    server = server_for(request, name)
    need_settings(server, "Updating firmware")
    filename = os.path.basename(filename.replace("\\", "/")).strip()
    if not FIRMWARE_NAME_RE.match(filename):
        raise HTTPException(400, "Choose a Dell update file: its name ends in .EXE, .BIN, .d9, .d10 or .efi.")
    folder = core.DATA_DIR / "tmp"
    folder.mkdir(exist_ok=True)
    path = folder / f"firmware-{secrets.token_hex(8)}.part"
    size = 0
    try:
        with path.open("wb") as handle:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_FIRMWARE_BYTES:
                    raise HTTPException(400, "That file is larger than 2 GB, which is more than an update file can be.")
                handle.write(chunk)
        if not size:
            raise HTTPException(400, "The file is empty.")
        return await core.run_in_threadpool(push_firmware, client(server), str(path), filename, size)
    finally:
        path.unlink(missing_ok=True)


class FirmwareBack(BaseModel):
    id: str


@router.post("/api/hardware/{name}/firmware/rollback")
def firmware_rollback(name: str, body: FirmwareBack, request: Request):
    server = server_for(request, name)
    need_settings(server, "Going back to earlier firmware")
    if not re.match(r"^Previous[A-Za-z0-9_.:-]{1,150}$", body.id):
        raise HTTPException(400, "That is not an earlier firmware version of this server.")
    rf = client(server, timeout=60)
    spec = {"ImageURI": f"{UPDATE_SERVICE}/FirmwareInventory/{body.id}"}
    return job_started(rf, *exchange(rf, "POST", UPDATE_SERVICE + "/Actions/UpdateService.SimpleUpdate", json.dumps(spec).encode(), {"Content-Type": "application/json"}))


@router.post("/api/hardware/{name}/controller/restart")
def restart_controller(name: str, request: Request):
    rf = client(server_for(request, name))
    done(rf, *rf.request("POST", MANAGER + "/Actions/Manager.Reset", {"ResetType": "GracefulRestart"}))
    _summaries.pop(name, None)
    return {"ok": True}


@router.post("/api/hardware/{name}/support-report")
def support_report(name: str, request: Request):
    """Has the controller collect its technical support report and hands the archive to the browser."""
    server = server_for(request, name)
    need_settings(server, "Collecting a support report")
    rf = client(server, timeout=60)
    status, headers, raw = lc_action(rf, "SupportAssistCollection", {"ShareType": "Local", "DataSelectorArrayIn": ["HWData", "TTYLogs"]})
    started = job_started(rf, status, headers, raw)
    answer = wait_task(rf, headers.get("location") or f"/redfish/v1/TaskService/Tasks/{started['job']}", 600)
    if isinstance(answer, dict) and answer.get("TaskState") == "Exception":
        raise HTTPException(409, "The controller could not collect the report: " + "; ".join(m.get("Message") or "" for m in answer.get("Messages") or []))
    status, headers, raw = exchange(rf, "GET", "/redfish/v1/Dell/sacollect.zip", timeout=300)
    if status != 200 or not raw.startswith(b"PK"):
        raise HTTPException(502, "The controller collected the report but did not hand out the file. Fetch it from the controller's own page.")
    filename = f"{name}-{server.get('service_tag') or 'server'}-support-{time.strftime('%Y%m%d-%H%M')}.zip"
    return core.Response(content=raw, media_type="application/zip", headers={"Content-Disposition": f'attachment; filename="{filename}"'})


class DiagnosticsRun(BaseModel):
    extended: bool = False


@router.post("/api/hardware/{name}/diagnostics/run")
def run_diagnostics(name: str, body: DiagnosticsRun, request: Request):
    server = server_for(request, name)
    need_settings(server, "Running diagnostics")
    rf = client(server, timeout=60)
    spec = {"RebootJobType": "GracefulRebootWithForcedShutdown", "RunMode": "Extended" if body.extended else "Express"}
    return job_started(rf, *lc_action(rf, "RunePSADiagnostics", spec))


@router.get("/api/hardware/{name}/diagnostics/result")
def diagnostics_result(name: str, request: Request):
    server = server_for(request, name)
    if not settings_changes(server):
        return {"text": "", "none": "Diagnostics are run on the controller's own page for iDRAC8."}
    rf = client(server, timeout=60)
    status, headers, raw = lc_action(rf, "ExportePSADiagnosticsResult", {"ShareType": "Local"})
    if status >= 400:
        return {"text": "", "none": rf.reason(as_json(raw))}
    location = headers.get("location") or ""
    if "/Tasks/" in location or "/Jobs/" in location:
        wait_task(rf, location, 120)
        location = "/redfish/v1/Dell/diags.txt"
    if location.startswith("/redfish/"):
        status, headers, raw = exchange(rf, "GET", location, timeout=120)
    text = raw.decode("utf-8", "replace") if status == 200 else ""
    return {"text": text[:200000], "none": "" if text else "The controller has no diagnostics result to hand out."}


@router.get("/api/hardware/{name}/screen")
def screen(name: str, request: Request, kind: str = "now"):
    """A picture of what the server's own screen shows now, or showed when it last crashed."""
    server = server_for(request, name)
    if not settings_changes(server) or kind not in ("now", "crash"):
        return {"png": "", "none": "This controller does not hand out pictures of the screen." if kind in ("now", "crash") else "Unknown picture."}
    rf = client(server, timeout=40)
    status, _headers, raw = lc_action(rf, "ExportServerScreenShot", {"FileType": "ServerScreenShot" if kind == "now" else "LastCrashScreenShot"})
    parsed = as_json(raw) or {}
    picture = str(parsed.get("ServerScreenShotFile") or "")
    if status >= 400 or not picture or len(picture) > 8_000_000 or not re.match(r"^[A-Za-z0-9+/=\s]+$", picture):
        return {"png": "", "none": rf.reason(parsed) if status >= 400 else "The controller has no such picture."}
    return {"png": re.sub(r"\s+", "", picture), "none": ""}


# ------------------------------------------------- controller settings ---
# The controller's own settings. Only the ones listed here are shown and changed; a setting the controller does not
# report is left out. Two are shown but never changed from the portal, because the portal reaches the server through them.
IDRAC_ATTRIBUTES = MANAGER + "/Attributes"
SETTING_GROUPS = [
    ("network", "Network", "The controller's own network port. A wrong address here cuts the portal off from the server; you then need the server's front panel or console to put it right.", [
        ("IPv4.1.DHCPEnable", "Get the address automatically (DHCP)", "switch", ""), ("IPv4.1.Address", "IP address", "ip", ""), ("IPv4.1.Netmask", "Subnet mask", "ip", ""),
        ("IPv4.1.Gateway", "Gateway", "ip", ""), ("IPv4.1.DNS1", "Name server 1", "ip", ""), ("IPv4.1.DNS2", "Name server 2", "ip", ""),
        ("NIC.1.DNSRacName", "Name of the controller", "text", ""), ("NIC.1.DNSDomainName", "Domain name", "text", ""),
        ("NIC.1.Selection", "Network port used", ["Dedicated", "LOM1", "LOM2", "LOM3", "LOM4"], "Dedicated: the controller's own port. LOM: shared with a network port of the server."),
        ("NIC.1.VLanEnable", "VLAN", "switch", ""), ("NIC.1.VLanID", "VLAN ID", "number", "")]),
    ("services", "Services", "How the controller can be reached.", [
        ("WebServer.1.Enable", "Web page (HTTPS)", "fixed", "The portal talks to the controller through this, so it is not switched off here."),
        ("Redfish.1.Enable", "Redfish", "fixed", "The portal talks to the controller through this, so it is not switched off here."),
        ("WebServer.1.Timeout", "Web session timeout (seconds)", "number", ""), ("SSH.1.Enable", "SSH", "switch", ""), ("SSH.1.Port", "SSH port", "port", ""),
        ("IPMILan.1.Enable", "IPMI over LAN", "switch", "An older, weaker protocol: leave it off unless a tool needs it."), ("SNMP.1.AgentEnable", "SNMP agent", "switch", ""),
        ("SNMP.1.AgentCommunity", "SNMP community name", "text", ""), ("VirtualConsole.1.Enable", "Virtual console", "switch", ""), ("Racadm.1.Enable", "Remote RACADM", "switch", "")]),
    ("time", "Time", "The controller stamps its logs with this time.", [
        ("NTPConfigGroup.1.NTPEnable", "Set the time from NTP servers", "switch", ""), ("NTPConfigGroup.1.NTP1", "NTP server 1", "text", ""), ("NTPConfigGroup.1.NTP2", "NTP server 2", "text", ""),
        ("Time.1.Timezone", "Time zone", "text", "For example UTC or Asia/Kolkata.")]),
    ("alerts", "Alerts", "Where the controller sends a message when the hardware reports a problem.", [
        ("IPMILan.1.AlertEnable", "Send alerts", "switch", "The main switch: off means no alert leaves the controller."),
        ("EmailAlert.1.Enable", "E-mail alert", "switch", ""), ("EmailAlert.1.Address", "E-mail address", "text", ""),
        ("RemoteHosts.1.SMTPServerIPAddress", "Mail server (SMTP)", "text", ""), ("RemoteHosts.1.SMTPPort", "Mail server port", "port", ""),
        ("SNMPAlert.1.State", "SNMP trap", "switch", ""), ("SNMPAlert.1.Destination", "SNMP trap destination", "text", ""),
        ("SysLog.1.SysLogEnable", "Remote syslog", "switch", ""), ("SysLog.1.Server1", "Syslog server", "text", ""), ("SysLog.1.Port", "Syslog port", "port", "")]),
]
SETTING_KINDS = {name: kind for _g, _t, _h, fields in SETTING_GROUPS for name, _label, kind, _hint in fields}
SECURITY_STATUS = [("Lockdown.1.SystemLockdown", "System lockdown", "When on, the controller refuses every change to the server's settings."),
                   ("LDAP.1.Enable", "Sign-in through LDAP", ""), ("ActiveDirectory.1.Enable", "Sign-in through Active Directory", "")]
ACCOUNT_ROLES = {"Administrator": "Administrator", "Operator": "Operator", "ReadOnly": "Read only", "None": "No access"}
ACCOUNTS = ("/redfish/v1/AccountService/Accounts", MANAGER + "/Accounts")


def certificate_facts(rf: Redfish) -> dict:
    """What the controller's certificate says, read from the certificate itself."""
    context = ssl.create_default_context()
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    try:
        with socket.create_connection((rf.name, rf.port), timeout=rf.timeout) as sock, context.wrap_socket(sock, server_hostname=rf.name) as tls:
            der = tls.getpeercert(binary_form=True)
    except OSError:
        return {}
    facts = {"fingerprint": hashlib.sha256(der).hexdigest(), "trusted": bool(rf.fingerprint) and secrets.compare_digest(hashlib.sha256(der).hexdigest(), rf.fingerprint)}
    try:
        import datetime
        from cryptography import x509
        cert = x509.load_der_x509_certificate(der)
        facts.update(subject=cert.subject.rfc4514_string(), issuer=cert.issuer.rfc4514_string(), self_signed=cert.subject == cert.issuer,
                     valid_from=cert.not_valid_before.strftime("%Y-%m-%d"), valid_until=cert.not_valid_after.strftime("%Y-%m-%d"),
                     days_left=(cert.not_valid_after - datetime.datetime.utcnow()).days)
    except Exception:                          # the library is missing or the certificate is unusual: the fingerprint still tells it apart
        pass
    return facts


def read_accounts(rf: Redfish) -> tuple:
    for base in ACCOUNTS:
        status, parsed = rf.request("GET", base + EXPAND)
        if status == 200:
            return base, members(parsed)
    return ACCOUNTS[0], []


@router.get("/api/hardware/{name}/settings")
def controller_settings(name: str, request: Request):
    server = server_for(request, name)
    rf = client(server)
    got = gather(attributes=lambda: rf.first(IDRAC_ATTRIBUTES, MANAGER + "/Oem/Dell/DellAttributes/iDRAC.Embedded.1"), accounts=lambda: read_accounts(rf)[1], certificate=lambda: certificate_facts(rf))
    if got["attributes"] is None:
        raise HTTPException(502, got.get("_error") or "This controller did not hand out its settings.")
    values = got["attributes"].get("Attributes") or {}
    groups = []
    for group, title, about, fields in SETTING_GROUPS:
        shown = [{"name": attribute, "label": label, "kind": "choice" if isinstance(kind, list) else kind, "value": values[attribute], "hint": hint,
                  "options": sorted(set(kind) | {values[attribute]}, key=lambda o: (kind + [o]).index(o)) if isinstance(kind, list) else []}
                 for attribute, label, kind, hint in fields if attribute in values]
        if shown:
            groups.append({"id": group, "title": title, "about": about, "fields": shown})
    users = [{"id": str(a.get("Id") or ""), "name": a.get("UserName") or "", "role": a.get("RoleId") or "None", "enabled": bool(a.get("Enabled")),
              "portal": bool(a.get("UserName")) and a.get("UserName") == server["user"]} for a in got["accounts"] or [] if str(a.get("Id") or "") != "1"]
    return {"groups": groups, "users": sorted(users, key=lambda u: int(u["id"]) if u["id"].isdigit() else 0), "roles": [{"id": key, "name": label} for key, label in ACCOUNT_ROLES.items()],
            "security": [{"label": label, "on": values[attribute] == "Enabled", "hint": hint} for attribute, label, hint in SECURITY_STATUS if attribute in values],
            "certificate": got["certificate"] or {}, "lockdown": values.get("Lockdown.1.SystemLockdown") == "Enabled"}


class SettingsChange(BaseModel):
    attributes: dict


@router.put("/api/hardware/{name}/settings")
def change_controller_settings(name: str, body: SettingsChange, request: Request):
    server = server_for(request, name)
    wanted = {}
    for attribute, value in (body.attributes or {}).items():
        kind = SETTING_KINDS.get(attribute)
        if kind is None or kind == "fixed":
            raise HTTPException(400, f"'{attribute}' is not a setting the portal changes.")
        if kind == "switch" or isinstance(kind, list):
            if value not in (["Enabled", "Disabled"] if kind == "switch" else kind):
                raise HTTPException(400, f"{attribute}: choose one of the values offered.")
        elif kind == "ip":
            try:
                value = str(core.ipaddress.IPv4Address(str(value).strip()))
            except ValueError:
                raise HTTPException(400, f"{attribute}: give a plain IPv4 address, for example 10.20.30.40.")
        elif kind in ("port", "number"):
            if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= (65535 if kind == "port" else 100000):
                raise HTTPException(400, f"{attribute}: give a whole number" + (" between 1 and 65535." if kind == "port" else "."))
        else:
            value = str(value).strip()
            if len(value) > 254 or any(ord(ch) < 32 for ch in value):
                raise HTTPException(400, f"{attribute}: that text cannot be used.")
        wanted[attribute] = value
    if not wanted:
        raise HTTPException(400, "Nothing to change.")
    rf = client(server, timeout=40)
    status, parsed = rf.request("PATCH", IDRAC_ATTRIBUTES, {"Attributes": wanted})
    if status == 404:
        status, parsed = rf.request("PATCH", MANAGER + "/Oem/Dell/DellAttributes/iDRAC.Embedded.1", {"Attributes": wanted})
    done(rf, status, parsed)
    _summaries.pop(name, None)
    return {"ok": True, "address_changed": "IPv4.1.Address" in wanted or wanted.get("IPv4.1.DHCPEnable") == "Enabled"}


class AccountSpec(BaseModel):
    name: str
    role: str = "ReadOnly"
    enabled: bool = True
    password: Optional[str] = None             # empty when editing = keep


@router.put("/api/hardware/{name}/settings/users/{number}")
def save_account(name: str, number: str, body: AccountSpec, request: Request):
    """Creates or changes one account of the controller. The account the portal itself uses stays able to sign in."""
    server = server_for(request, name)
    if not re.match(r"^([2-9]|1[0-6])$", number):
        raise HTTPException(400, "That is not an account place of this controller.")
    username = body.name.strip()
    if not re.match(r"^[A-Za-z0-9._@-]{1,16}$", username):
        raise HTTPException(400, "User name: 1 to 16 letters, digits, '.', '_', '-' or '@'.")
    if body.role not in ACCOUNT_ROLES:
        raise HTTPException(400, "Choose a role.")
    if body.password and (len(body.password) < 8 or len(body.password) > 127 or any(ord(ch) < 33 or ord(ch) > 126 for ch in body.password)):
        raise HTTPException(400, "Password: 8 to 127 characters, no spaces.")
    rf = client(server, timeout=40)
    base, accounts = read_accounts(rf)
    current = next((a for a in accounts if str(a.get("Id")) == number), None)
    if current is None:
        raise HTTPException(404, "That account place does not exist on this controller.")
    own = bool(current.get("UserName")) and current.get("UserName") == server["user"]
    if own and (username != server["user"] or not body.enabled or body.role != "Administrator"):
        raise HTTPException(409, "The portal signs in to this server with this account. It must keep its name, stay enabled and stay an administrator; "
                                 "to use another account, edit the server in the portal first.")
    if not current.get("UserName") and not body.password:
        raise HTTPException(400, "A new account needs a password.")
    change = {"UserName": username, "RoleId": body.role, "Enabled": body.enabled}
    if body.password:
        change["Password"] = body.password
    done(rf, *rf.request("PATCH", f"{base}/{number}", change))
    if own and body.password:                  # the portal keeps signing in: it now uses the new password
        with core._data_lock:
            servers = load_servers()
            if name in servers:
                servers[name]["password"] = body.password
                save_servers(servers)
    return {"ok": True}


@router.delete("/api/hardware/{name}/settings/users/{number}")
def remove_account(name: str, number: str, request: Request):
    server = server_for(request, name)
    if not re.match(r"^([2-9]|1[0-6])$", number):
        raise HTTPException(400, "That is not an account place of this controller.")
    rf = client(server, timeout=40)
    base, accounts = read_accounts(rf)
    current = next((a for a in accounts if str(a.get("Id")) == number), None)
    if current is None or not current.get("UserName"):
        raise HTTPException(404, "There is no account in that place.")
    if current.get("UserName") == server["user"]:
        raise HTTPException(409, "The portal signs in to this server with this account, so it cannot be removed here.")
    done(rf, *rf.request("PATCH", f"{base}/{number}", {"Enabled": False, "RoleId": "None"}))
    done(rf, *rf.request("PATCH", f"{base}/{number}", {"UserName": ""}))
    return {"ok": True}


# -------------------------------------------------- firmware catalogue ---
# Update files kept in the portal, to pick from instead of uploading the same file for every server.
FIRMWARE_DIR = core.DATA_DIR / "firmware"
FIRMWARE_INDEX = core.DATA_DIR / "firmware.json"
FIRMWARE_ID_RE = re.compile(r"^[a-f0-9]{8}$")


def firmware_guess(filename: str) -> tuple:
    """What a Dell update file is for and its version, read from its name as Dell names them."""
    lowered = filename.lower()
    component = next((label for word, label in [("bios", "BIOS"), ("idrac", "iDRAC with Lifecycle Controller"), ("perc", "RAID controller"), ("raid", "RAID controller"),
                                                ("network", "Network adapter"), ("nic", "Network adapter"), ("cpld", "System CPLD"), ("backplane", "Backplane"),
                                                ("power", "Power supply"), ("psu", "Power supply"), ("driver", "Driver pack"), ("diag", "Diagnostics")] if word in lowered), "")
    version = re.search(r"(\d+\.\d+\.\d+(?:\.\d+)?)", filename)
    return component, version.group(1) if version else ""


def catalogue() -> dict:
    return core.load_json(FIRMWARE_INDEX, {})


@router.get("/api/firmware")
def list_firmware():
    return sorted(catalogue().values(), key=lambda f: (f.get("component") or "", f["filename"].lower()))


@router.post("/api/firmware/upload")
async def add_firmware(request: Request, filename: str, component: str = "", version: str = "", models: str = "", notes: str = ""):
    filename = os.path.basename(filename.replace("\\", "/")).strip()
    if not FIRMWARE_NAME_RE.match(filename):
        raise HTTPException(400, "Choose a Dell update file: its name ends in .EXE, .BIN, .d9, .d10 or .efi.")
    if any(len(text) > 200 or any(ord(ch) < 32 for ch in text) for text in (component, version, models, notes)):
        raise HTTPException(400, "The descriptions are too long or have characters that cannot be used.")
    if any(f["filename"].lower() == filename.lower() for f in catalogue().values()):
        raise HTTPException(409, "A file with that name is already in the catalogue.")
    FIRMWARE_DIR.mkdir(exist_ok=True)
    fid = secrets.token_hex(4)
    part = FIRMWARE_DIR / f"{fid}.part"
    size = 0
    try:
        with part.open("wb") as handle:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_FIRMWARE_BYTES:
                    raise HTTPException(400, "That file is larger than 2 GB, which is more than an update file can be.")
                handle.write(chunk)
        if not size:
            raise HTTPException(400, "The file is empty.")
        part.replace(FIRMWARE_DIR / fid)
    finally:
        part.unlink(missing_ok=True)
    guessed = firmware_guess(filename)
    entry = {"id": fid, "filename": filename, "size": size, "component": component.strip() or guessed[0], "version": version.strip() or guessed[1],
             "models": models.strip(), "notes": notes.strip(), **core.stamp(request.state.user["user"])}
    with core._data_lock:
        files = catalogue()
        files[fid] = entry
        core.save_json(FIRMWARE_INDEX, files)
    return entry


@router.delete("/api/firmware/{fid}")
def delete_firmware(fid: str):
    if not FIRMWARE_ID_RE.match(fid):
        raise HTTPException(400, "That is not a file of the catalogue.")
    with core._data_lock:
        files = catalogue()
        if files.pop(fid, None) is None:
            raise HTTPException(404, "That file is no longer in the catalogue.")
        core.save_json(FIRMWARE_INDEX, files)
    (FIRMWARE_DIR / fid).unlink(missing_ok=True)
    return {"ok": True}


class CatalogueChoice(BaseModel):
    id: str


def catalogue_file(fid: str) -> tuple:
    entry = catalogue().get(fid) if FIRMWARE_ID_RE.match(fid or "") else None
    path = FIRMWARE_DIR / fid if entry else None
    if entry is None or not path.is_file():
        raise HTTPException(404, "That file is no longer in the catalogue.")
    return entry, path


@router.post("/api/hardware/{name}/firmware/catalogue")
def firmware_from_catalogue(name: str, body: CatalogueChoice, request: Request):
    server = server_for(request, name)
    need_settings(server, "Updating firmware")
    entry, path = catalogue_file(body.id)
    return push_firmware(client(server), str(path), entry["filename"], entry["size"])


# ------------------------------------------------------ simulated faults ---
def simulator_state(rf: Redfish) -> Optional[dict]:
    """What a simulated server pretends, or None for a real controller (which has no such address)."""
    try:
        status, _headers, raw = exchange(rf, "GET", "/sim/fault", timeout=6)
    except HTTPException:
        return None
    parsed = as_json(raw)
    return parsed if status == 200 and isinstance(parsed, dict) and parsed.get("simulator") is True else None


class PretendFault(BaseModel):
    part: Optional[str] = None
    health: Optional[str] = None               # OK, Warning or Critical
    inlet: Optional[float] = None              # a fixed inlet temperature; 0 = back to normal
    set_inlet: bool = False


@router.post("/api/hardware/{name}/simulator")
def set_fault(name: str, body: PretendFault, request: Request):
    """Makes a simulated server report a fault, to try the health pages and the alerts. A real controller refuses."""
    rf = client(server_for(request, name))
    if simulator_state(rf) is None:
        raise HTTPException(409, "This is a real server, not a simulated one: faults cannot be pretended on it.")
    send = {}
    if body.part is not None:
        if body.health not in ("OK", "Warning", "Critical"):
            raise HTTPException(400, "Choose OK, Warning or Critical.")
        send.update(part=body.part, health=body.health)
    if body.set_inlet:
        if body.inlet is not None and not 0 <= body.inlet <= 120:
            raise HTTPException(400, "Inlet temperature: 1 to 120 degrees, or empty for the normal value.")
        send["inlet"] = body.inlet or None
    status, _headers, raw = exchange(rf, "POST", "/sim/fault", json.dumps(send).encode(), {"Content-Type": "application/json"})
    if status >= 400:
        raise HTTPException(409, rf.reason(as_json(raw)))
    _summaries.pop(name, None)
    return as_json(raw)


# -------------------------------------------------- many servers at once ---
BULK_ACTIONS = {"power": "hardware.operate", "led": "hardware.operate", "boot-once": "hardware.manage", "firmware": "hardware.manage", "settings": "hardware.manage"}
core.ROUTE_PERMS[:0] = [("POST", r"/api/hardware/bulk", "hardware.operate"), ("GET", r"/api/firmware", "hardware.view"), ("*", r"/api/firmware(/.*)?", "hardware.manage")]
core.ACTIVITY_RULES[:0] = [
    ("POST", r"/api/hardware/bulk", lambda g, b: ("Action on several servers: " + str(b.get("action")) + (" " + str(b.get("power")) if b.get("action") == "power" else ""),
                                                   ", ".join((b.get("servers") or [])[:20]))),
    ("POST", r"/api/firmware/upload", lambda g, b: ("Added a file to the firmware catalogue", str(b.get("filename"))[:150])),
    ("DELETE", r"/api/firmware/(?P<f>[^/]+)", lambda g, b: ("Deleted a file from the firmware catalogue", g["f"])),
    ("POST", r"/api/hardware/(?P<x>[^/]+)/firmware/catalogue", lambda g, b: ("Started firmware update on server", f"{g['x']}: catalogue file {b.get('id')}")),
    ("POST", r"/api/hardware/(?P<x>[^/]+)/simulator", lambda g, b: ("Set a pretended fault on a simulated server", f"{g['x']}: {b.get('part') or 'inlet'} {b.get('health') or b.get('inlet') or ''}")),
]


class Bulk(BaseModel):
    servers: list
    action: str
    power: Optional[str] = None                # for 'power': on, shutdown, off, restart, reset, cycle
    on: Optional[bool] = None                  # for 'led'
    target: Optional[str] = None               # for 'boot-once'
    firmware: Optional[str] = None             # for 'firmware': the id of a file in the catalogue
    attributes: Optional[dict] = None          # for 'settings': controller settings to change on every server


@router.post("/api/hardware/bulk")
def bulk(body: Bulk, request: Request):
    """Does one thing on several servers and says for each one how it went. One server failing does not stop the others."""
    if body.action not in BULK_ACTIONS:
        raise HTTPException(400, "Unknown action.")
    core.require(request, BULK_ACTIONS[body.action])
    names = list(dict.fromkeys(str(n) for n in body.servers))
    if not 1 <= len(names) <= 200:
        raise HTTPException(400, "Choose 1 to 200 servers.")
    if body.action == "power":
        if body.power not in POWER_ACTIONS or body.power == "nmi":
            raise HTTPException(400, "Choose a power action.")
        call = lambda name: power(name, PowerAction(action=body.power), request)
    elif body.action == "led":
        call = lambda name: identify(name, Light(on=bool(body.on)), request)
    elif body.action == "boot-once":
        if body.target not in BOOT_TARGETS:
            raise HTTPException(400, "Choose what the servers should start from.")
        call = lambda name: boot_once(name, BootOnce(target=body.target), request)
    elif body.action == "firmware":
        catalogue_file(body.firmware or "")
        call = lambda name: firmware_from_catalogue(name, CatalogueChoice(id=body.firmware), request)
    else:
        if not body.attributes or any(key.startswith(("IPv4.", "NIC.")) for key in body.attributes):
            raise HTTPException(400, "Give the settings to change. Network settings differ per server and are not changed for several at once.")
        call = lambda name: change_controller_settings(name, SettingsChange(attributes=dict(body.attributes)), request)

    def one(name: str) -> dict:
        try:
            answer = call(name)
            return {"server": name, "ok": True, "detail": ("job " + answer["job"]) if isinstance(answer, dict) and answer.get("job") else "done"}
        except HTTPException as exc:
            return {"server": name, "ok": False, "detail": str(exc.detail)}
        except Exception as exc:               # one server must never stop the others
            return {"server": name, "ok": False, "detail": str(exc)[:200]}
    with ThreadPoolExecutor(max_workers=8) as workers:
        results = list(workers.map(one, names))
    return {"results": results, "ok": sum(1 for r in results if r["ok"]), "failed": sum(1 for r in results if not r["ok"])}


# ----------------------------------------------------------- logs, jobs ---
@router.get("/api/hardware/{name}/logs/{kind}")
def logs(name: str, kind: str, request: Request):
    rf = client(server_for(request, name))
    if kind == "sel":
        found = read_sel(rf)
    elif kind == "lifecycle":
        found = rf.first(MANAGER + "/LogServices/Lclog/Entries" + EXPAND, MANAGER + "/Logs/Lclog" + EXPAND)
    else:
        raise HTTPException(404, "There is no such log.")
    if found is None:
        raise HTTPException(502, "This controller did not hand out that log.")
    return {"entries": log_entries(found, 500), "total": found.get("Members@odata.count") or len(members(found))}


def read_log(rf: Redfish, kind: str):
    if kind == "sel":
        return read_sel(rf)
    if kind == "lifecycle":
        return rf.first(MANAGER + "/LogServices/Lclog/Entries" + EXPAND, MANAGER + "/Logs/Lclog" + EXPAND)
    raise HTTPException(404, "There is no such log.")


def log_csv(entries: list) -> str:
    """Log entries as a CSV file that opens in a spreadsheet: time, severity, message id, description."""
    import csv
    import io
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(["Time", "Severity", "Message ID", "Description"])

    def cell(value) -> str:                    # a spreadsheet must not read anything from a log as a formula
        text = str(value if value is not None else "")
        return "'" + text if text[:1] in "\t\r\n" or text.lstrip()[:1] in ("=", "+", "-", "@") else text

    for e in entries:
        writer.writerow([cell(e["time"]), cell(e["severity"]), cell(e["message_id"]), cell(e["message"])])
    return out.getvalue()


@router.get("/api/hardware/{name}/logs/{kind}/download")
def download_log(name: str, kind: str, request: Request):
    server = server_for(request, name)
    found = read_log(client(server, timeout=60), kind)
    if found is None:
        raise HTTPException(502, "This controller did not hand out that log.")
    filename = f"{name}-{server.get('service_tag') or 'server'}-{'event-log' if kind == 'sel' else 'lifecycle-log'}-{time.strftime('%Y%m%d-%H%M')}.csv"
    return core.Response(content="﻿" + log_csv(log_entries(found, 100000)), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.post("/api/hardware/{name}/logs/sel/clear")
def clear_sel(name: str, request: Request):
    rf = client(server_for(request, name))
    status, parsed = rf.request("POST", MANAGER + "/LogServices/Sel/Actions/LogService.ClearLog", {})
    if status >= 400:
        status, parsed = rf.request("POST", MANAGER + "/Actions/Oem/DellManager.ClearSel", {})
    if status >= 400:
        raise HTTPException(502, "The log could not be cleared: " + rf.reason(parsed))
    return {"ok": True}


@router.get("/api/hardware/{name}/jobs")
def jobs(name: str, request: Request):
    found = read_jobs(client(server_for(request, name)))
    if found is None:
        raise HTTPException(502, "This controller did not hand out its job queue.")
    return [dict(job, group=job_group(job["state"])) for job in job_list(found)]


@router.delete("/api/hardware/{name}/jobs/{job_id}")
def delete_job(name: str, job_id: str, request: Request):
    if not re.match(r"^[A-Za-z0-9_.-]{1,40}$", job_id):
        raise HTTPException(400, "That is not a job of this server.")
    client(server_for(request, name)).call("DELETE", f"{MANAGER}/Jobs/{job_id}")
    return {"ok": True}


# ---------------------------------------------------------------- notes ---
# iDRAC's "work notes" are kept in the portal: every administrator of the portal sees them, whatever controller the server has.
class Note(BaseModel):
    text: str


@router.post("/api/hardware/{name}/notes")
def add_note(name: str, body: Note, request: Request):
    server_for(request, name)
    text = body.text.strip()
    if not 1 <= len(text) <= 500:
        raise HTTPException(400, "A note has 1 to 500 characters.")
    with core._data_lock:
        notes = core.load_json(NOTES_FILE, {})
        notes.setdefault(name, []).insert(0, {"id": secrets.token_hex(4), "time": time.strftime("%Y-%m-%d %H:%M"), "by": request.state.user["user"], "text": text})
        del notes[name][50:]
        core.save_json(NOTES_FILE, notes)
    return notes[name]


@router.delete("/api/hardware/{name}/notes/{note_id}")
def delete_note(name: str, note_id: str, request: Request):
    server_for(request, name)
    with core._data_lock:
        notes = core.load_json(NOTES_FILE, {})
        notes[name] = [note for note in notes.get(name, []) if note["id"] != note_id]
        core.save_json(NOTES_FILE, notes)
    return notes[name]
