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
    if cached and not fresh and time.time() - cached[0] < SUMMARY_SECONDS:
        return cached[1]
    try:
        system = client(server, timeout=6).get(SYSTEM)
        data = {"online": True, "power": str(system.get("PowerState") or "").lower(), "health": health(system.get("Status")), "host_name": system.get("HostName") or ""}
    except HTTPException as exc:
        data = {"online": False, "power": "unknown", "health": "unknown", "host_name": "", "error": exc.detail}
    _summaries[name] = (time.time(), data)
    return data


def public(name: str, server: dict) -> dict:
    return {"name": name, **{key: server.get(key) or "" for key in ("host", "user", "region", "node", "model", "service_tag", "controller", "firmware", "generation", "created", "created_by")}}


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
    host, user = check_address(body.host or server["host"], body.user or server["user"])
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
