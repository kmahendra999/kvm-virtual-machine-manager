"""KVM portal backend.

Runs on a KVM node (the "controller"), or in a container (PORTAL_REMOTE_ONLY=1).
Talks to libvirt on this node directly (not in a container) and to further
nodes over qemu+ssh, provisions guests with provision-vm.sh and
proxies VNC consoles to the browser (noVNC) over a WebSocket.
"""
import asyncio
import base64
import contextvars
import copy
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import shlex
import socket
import subprocess
import tempfile
import threading
import time
import urllib.parse
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, List, Optional
from xml.sax.saxutils import escape as xml_escape

import libvirt
import libvirt_qemu
from fastapi import FastAPI, HTTPException, Request, Response, WebSocket
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("PORTAL_DATA", Path.home() / ".kvm-portal"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
for _kept in DATA_DIR.iterdir():               # files written before they were made private to the portal
    try:
        if _kept.is_file():
            _kept.chmod(0o600)
    except OSError:
        pass
NODES_FILE = DATA_DIR / "nodes.json"
REMOTE_ONLY = os.environ.get("PORTAL_REMOTE_ONLY") == "1"
PROVISION_SCRIPT = ROOT / "node" / "provision-vm.sh"
NOVNC_DIR = Path("/usr/share/novnc")
SPICE_DIR = Path("/usr/share/spice-html5")
IMAGE_DIR = "/var/lib/libvirt/images"
DISK_FOLDER, ISO_FOLDER = "VMs", "ISO"      # on a storage disk such as /pool1: instance disks in /pool1/VMs, images and ISOs in /pool1/ISO
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=10"]

LINUX_NOTE, WINDOWS_NOTE = "Ready in about a minute", "Unattended install, 10-60 minutes"
IMAGES = [
    {"id": "ubuntu-24.04", "os": "Ubuntu", "version": "24.04 LTS", "label": "Ubuntu Server 24.04 LTS",
     "family": "linux", "login": "labadmin", "min_memory_mb": 1024, "min_disk_gb": 10, "note": LINUX_NOTE},
    {"id": "ubuntu-22.04", "os": "Ubuntu", "version": "22.04 LTS", "label": "Ubuntu Server 22.04 LTS",
     "family": "linux", "login": "labadmin", "min_memory_mb": 1024, "min_disk_gb": 10, "note": LINUX_NOTE},
    {"id": "almalinux-9", "os": "AlmaLinux", "version": "9", "label": "AlmaLinux 9",
     "family": "linux", "login": "labadmin", "min_memory_mb": 1536, "min_disk_gb": 10, "note": LINUX_NOTE},
    {"id": "centos-stream-9", "os": "CentOS", "version": "Stream 9", "label": "CentOS Stream 9",
     "family": "linux", "login": "labadmin", "min_memory_mb": 1536, "min_disk_gb": 10, "note": LINUX_NOTE},
    {"id": "windows-2022", "os": "Windows Server", "version": "2022", "label": "Windows Server 2022 (evaluation)",
     "family": "windows", "login": "Administrator", "min_memory_mb": 4096, "min_disk_gb": 40, "note": WINDOWS_NOTE},
    {"id": "windows-2019", "os": "Windows Server", "version": "2019", "label": "Windows Server 2019 (evaluation)",
     "family": "windows", "login": "Administrator", "min_memory_mb": 4096, "min_disk_gb": 40, "note": WINDOWS_NOTE},
    {"id": "windows-11", "os": "Windows", "version": "11 Enterprise", "label": "Windows 11 Enterprise (evaluation)",
     "family": "windows", "login": "labadmin", "min_memory_mb": 4096, "min_disk_gb": 64, "note": WINDOWS_NOTE},
]
OS_LABELS = {
    "http://ubuntu.com/ubuntu/24.04": "Ubuntu 24.04",
    "http://ubuntu.com/ubuntu/22.04": "Ubuntu 22.04",
    "http://almalinux.org/almalinux/9": "AlmaLinux 9",
    "http://centos.org/centos-stream/9": "CentOS Stream 9",
    "http://microsoft.com/win/2k22": "Windows Server 2022",
    "http://microsoft.com/win/2k19": "Windows Server 2019",
    "http://microsoft.com/win/11": "Windows 11",
}
STATES = {0: "unknown", 1: "running", 2: "blocked", 3: "paused", 4: "stopping",
          5: "stopped", 6: "crashed", 7: "suspended"}
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,29}$")
NET_RE = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")
CIDR_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}/\d{1,2}$")
HOST_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,79}$")      # never starts with '-': it becomes an argument of ssh
OSINFO_NS = "{http://libosinfo.org/xmlns/libvirt/domain/1.0}"

libvirt.registerErrorHandler(lambda *_: None, None)   # keep libvirt errors out of stderr
app = FastAPI(title="KVM Portal", docs_url=None, redoc_url=None, openapi_url=None)


# ------------------------------------------------------------------- auth ---
# Accounts live in users.json (scrypt hashes). Sessions are kept in memory, so a
# portal restart signs everyone out. The first visitor creates the first account.
USERS_FILE = DATA_DIR / "users.json"
COOKIE = "kvm_session"
SESSION_TTL = 12 * 3600
USER_RE = re.compile(r"^[a-z0-9_.-]{3,32}$")
MIN_PASSWORD = 10
MAX_FAILURES, LOCKOUT_SECONDS = 5, 60                   # per visitor and account
USER_MAX_FAILURES, USER_LOCKOUT_SECONDS = 20, 600      # per account, wherever the attempts come from
MAX_BODY = 8 * 1024 * 1024                             # a request that is not a file upload is never larger
STREAMED_RE = re.compile(r"/api/(uploads/file|admin/logo|firmware/upload|hardware/[^/]+/firmware/upload)")
sessions: dict = {}
failures: dict = {}


def write_synced(path: Path, text: str):
    """Writes a file and waits until it is on disk, so a crash or power cut right after cannot leave it empty."""
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as handle:      # for the portal's account only
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())


def load_users() -> dict:
    return json.loads(USERS_FILE.read_text()) if USERS_FILE.exists() else {}


def save_users(users: dict):
    tmp = USERS_FILE.with_suffix(".tmp")
    tmp.touch(mode=0o600)
    write_synced(tmp, json.dumps(users, indent=2))
    tmp.replace(USERS_FILE)


def hash_password(password: str, salt: Optional[bytes] = None) -> dict:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1)
    return {"salt": salt.hex(), "hash": digest.hex()}


def check_password(username: str, password: str) -> bool:
    record = load_users().get(username)
    if record is None:
        hash_password(password)                    # same work for unknown users
        return False
    candidate = hash_password(password, bytes.fromhex(record["salt"]))
    return hmac.compare_digest(candidate["hash"], record["hash"])


def session_user(token: Optional[str]) -> Optional[str]:
    session = sessions.get(token or "")
    if session is None:
        return None
    if session["expires"] < time.time():
        sessions.pop(token, None)
        return None
    return session["user"]


def start_session(response: Response, username: str, request: Optional[Request] = None):
    token = secrets.token_urlsafe(32)
    sessions[token] = {"user": username, "expires": time.time() + SESSION_TTL}
    https = request is not None and "https" in (request.url.scheme, request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower())
    response.set_cookie(COOKIE, token, max_age=SESSION_TTL, httponly=True, samesite="strict", secure=https)


def end_sessions(username: str, keep: Optional[str] = None):
    for token in [t for t, s in sessions.items() if s["user"] == username and t != keep]:
        del sessions[token]


# ------------------------------------------------- who did what, and when ---
# Every item remembers who created it and when ("created", "created_by"), and every
# change made through the portal is written to an activity log for super administrators.
ACTIVITY_FILE = DATA_DIR / "activity.log"
acting_user: contextvars.ContextVar = contextvars.ContextVar("acting_user", default="")
_activity_lock = threading.Lock()


def stamp(user: Optional[str] = None) -> dict:
    return {"created": time.strftime("%Y-%m-%d %H:%M"), "created_by": user or acting_user.get() or "unknown"}


def record(user: str, action: str, target: str = "", ok: bool = True):
    line = json.dumps({"time": time.strftime("%Y-%m-%d %H:%M:%S"), "user": user or "unknown", "action": action[:200], "target": str(target)[:300], "ok": ok})
    with _activity_lock:
        try:
            if ACTIVITY_FILE.exists() and ACTIVITY_FILE.stat().st_size > 5 * 1024 * 1024:      # keep one older file
                ACTIVITY_FILE.replace(ACTIVITY_FILE.with_suffix(".log.1"))
            with ACTIVITY_FILE.open("a") as handle:
                handle.write(line + "\n")
        except OSError:
            pass


VM_ACTIONS = {"start": "Started instance", "shutdown": "Stopped instance", "reboot": "Rebooted instance",
              "poweroff": "Forced instance off", "delete": "Terminated instance"}
ACTIVITY_RULES = [      # method, path pattern, what it is called; {names} come from the path, b[...] from the request
    ("POST", r"/api/vms", lambda g, b: ("Launched instance", f"{b.get('name')} on {b.get('node')} from {b.get('image')}")),
    ("POST", r"/api/vms/(?P<n>[^/]+)/(?P<v>[^/]+)/action", lambda g, b: (VM_ACTIONS.get(b.get("action"), "Instance action"), f"{g['v']} on {g['n']}")),
    ("POST", r"/api/vms/(?P<n>[^/]+)/(?P<v>[^/]+)/image", lambda g, b: ("Created image from instance", f"{b.get('name')} from {g['v']} on {g['n']}")),
    ("POST", r"/api/vms/(?P<n>[^/]+)/(?P<v>[^/]+)/users/(?P<u>[^/]+)/password", lambda g, b: ("Reset password of a user inside instance", f"{g['u']} in {g['v']}")),
    ("POST", r"/api/vms/(?P<n>[^/]+)/(?P<v>[^/]+)/users", lambda g, b: ("Added or updated a user inside instance", f"{b.get('username')} in {g['v']}")),
    ("POST", r"/api/vms/(?P<n>[^/]+)/(?P<v>[^/]+)/volumes", lambda g, b: ("Added volume", f"{b.get('size_gb')} GB to {g['v']}")),
    ("DELETE", r"/api/vms/(?P<n>[^/]+)/(?P<v>[^/]+)/volumes/(?P<x>[^/]+)", lambda g, b: ("Removed volume", f"{g['x']} from {g['v']}")),
    ("POST", r"/api/vms/(?P<n>[^/]+)/(?P<v>[^/]+)/interfaces", lambda g, b: ("Added network interface", f"{b.get('network')} to {g['v']}")),
    ("DELETE", r"/api/vms/(?P<n>[^/]+)/(?P<v>[^/]+)/interfaces/(?P<x>[^/]+)", lambda g, b: ("Removed network interface", f"{g['x']} from {g['v']}")),
    ("POST", r"/api/vms/(?P<n>[^/]+)/(?P<v>[^/]+)/ip", lambda g, b: ("Changed IP address", f"{g['v']} to {b.get('ip') or 'next from pool'}")),
    ("PUT", r"/api/vms/(?P<n>[^/]+)/(?P<v>[^/]+)/size", lambda g, b: ("Changed instance size", f"{g['v']} to {b.get('vcpus')} vCPU, {b.get('memory_mb')} MB")),
    ("PUT", r"/api/vms/(?P<n>[^/]+)/(?P<v>[^/]+)/tenant", lambda g, b: ("Moved instance to tenant", f"{g['v']} to {b.get('tenant')}")),
    ("PUT", r"/api/vms/(?P<n>[^/]+)/(?P<v>[^/]+)/firewall", lambda g, b: ("Changed instance firewall", g["v"])),
    ("DELETE", r"/api/vms/(?P<n>[^/]+)/(?P<v>[^/]+)/firewall", lambda g, b: ("Turned instance firewall off", g["v"])),
    ("POST", r"/api/vms/(?P<n>[^/]+)/(?P<v>[^/]+)/media", lambda g, b: ("Removed setup discs", g["v"])),
    ("POST", r"/api/vms/(?P<n>[^/]+)/(?P<v>[^/]+)/migrate", lambda g, b: ("Moved instance to another node", f"{g['v']} from {g['n']} to {b.get('target')}")),
    ("POST", r"/api/uploads(/file)?", lambda g, b: ("Added image", f"{b.get('name')} on {b.get('node')}")),
    ("DELETE", r"/api/images/(?P<n>[^/]+)/(?P<x>[^/]+)", lambda g, b: ("Deleted image", f"{g['x']} on {g['n']}")),
    ("POST", r"/api/nodes/inspect", lambda g, b: ("Inspected a server before adding it", f"{b.get('user')}@{b.get('host')}")),
    ("POST", r"/api/nodes", lambda g, b: ("Added node", f"{b.get('name')} ({b.get('user')}@{b.get('host')})")),
    ("DELETE", r"/api/nodes/(?P<x>[^/]+)", lambda g, b: ("Removed node", g["x"])),
    ("PUT", r"/api/nodes/(?P<x>[^/]+)/region", lambda g, b: ("Moved node to region", f"{g['x']} to {b.get('region')}")),
    ("POST", r"/api/storage/(?P<n>[^/]+)", lambda g, b: ("Added storage", f"{b.get('name')} ({b.get('path')}) on {g['n']}")),
    ("DELETE", r"/api/storage/(?P<n>[^/]+)/(?P<x>[^/]+)", lambda g, b: ("Removed storage", f"{g['x']} on {g['n']}")),
    ("POST", r"/api/networks/(?P<n>[^/]+)", lambda g, b: ("Added VLAN network", f"{'vlan' + str(b['vlan']) if b.get('vlan') else b.get('name')} on {g['n']}")),
    ("DELETE", r"/api/networks/(?P<n>[^/]+)/(?P<x>[^/]+)", lambda g, b: ("Removed VLAN network", f"{g['x']} on {g['n']}")),
    ("PUT", r"/api/pools/(?P<r>[^/]+)/(?P<x>[^/]+)", lambda g, b: ("Saved IP pool", f"{g['x']} in region {g['r']}")),
    ("DELETE", r"/api/pools/(?P<r>[^/]+)/(?P<x>[^/]+)", lambda g, b: ("Deleted IP pool", f"{g['x']} in region {g['r']}")),
    ("PUT", r"/api/firewall-groups/(?P<x>[^/]+)", lambda g, b: ("Saved firewall group", g["x"])),
    ("DELETE", r"/api/firewall-groups/(?P<x>[^/]+)", lambda g, b: ("Deleted firewall group", g["x"])),
    ("PUT", r"/api/directories/(?P<x>[^/]+)", lambda g, b: ("Saved Active Directory domain", f"{g['x']} ({b.get('domain')})")),
    ("DELETE", r"/api/directories/(?P<x>[^/]+)", lambda g, b: ("Deleted Active Directory domain", g["x"])),
    ("POST", r"/api/(?P<k>tenants|regions|keys|scripts)", lambda g, b: (f"Created {g['k'][:-1].replace('key', 'key pair').replace('script', 'startup script')}", str(b.get("name")))),
    ("PUT", r"/api/(?P<k>tenants|regions|scripts)/(?P<x>[^/]+)", lambda g, b: (f"Changed {g['k'][:-1].replace('script', 'startup script')}", g["x"])),
    ("DELETE", r"/api/(?P<k>tenants|regions|keys|scripts)/(?P<x>[^/]+)", lambda g, b: (f"Deleted {g['k'][:-1].replace('key', 'key pair').replace('script', 'startup script')}", g["x"])),
    ("POST", r"/api/users", lambda g, b: ("Added user", f"{b.get('username')} as {b.get('role')}")),
    ("PUT", r"/api/users/(?P<x>[^/]+)", lambda g, b: ("Changed user access", f"{g['x']} to {b.get('role')}")),
    ("DELETE", r"/api/users/(?P<x>[^/]+)", lambda g, b: ("Deleted user", g["x"])),
    ("POST", r"/api/roles", lambda g, b: ("Created role", str(b.get("label")))),
    ("PUT", r"/api/roles/(?P<x>[^/]+)", lambda g, b: ("Changed role", g["x"])),
    ("DELETE", r"/api/roles/(?P<x>[^/]+)", lambda g, b: ("Deleted or reset role", g["x"])),
    ("POST", r"/api/admin/logo", lambda g, b: ("Changed the portal logo", "")),
    ("DELETE", r"/api/admin/logo", lambda g, b: ("Restored the original portal logo", "")),
    ("PUT", r"/api/admin/title", lambda g, b: ("Changed the portal title", str(b.get("title") or "(back to the original)")[:80])),
    ("POST", r"/api/admin/security/scan", lambda g, b: ("Ran the security check", "")),
    ("POST", r"/api/admin/ssh-key/rotate", lambda g, b: ("Rotated the portal SSH key", "")),
    ("POST", r"/api/auth/login", lambda g, b: ("Signed in", "")),
    ("POST", r"/api/auth/setup", lambda g, b: ("Created the first account", "")),
    ("POST", r"/api/auth/password", lambda g, b: ("Changed own password", "")),
]


def describe(method: str, path: str, body: dict) -> Optional[tuple]:
    for rule_method, pattern, text in ACTIVITY_RULES:
        found = re.fullmatch(pattern, path) if rule_method == method else None
        if found:
            try:
                return text(found.groupdict(), body)
            except Exception:                                  # a log line must never break a request
                return f"{method} {path}", ""
    return None


# ---------------------------------------------------------- access control ---
# Who may do what, and where. A user has one role (a set of permissions) and a
# scope: the regions and tenants they may touch ("*" = all). Every instance
# belongs to one tenant. The table below is the single place that says which
# permission each API route needs; routes not listed are super-admin only.
PERMISSIONS = {
    "instances.view": "See instances, their details and the dashboard",
    "instances.operate": "Start, stop, reboot, open the console and see login details",
    "instances.create": "Launch new instances",
    "instances.modify": "Change addresses, disks, interfaces, size, users and firewall of an instance",
    "instances.delete": "Terminate instances",
    "images.manage": "Create and delete custom images",
    "network.manage": "Manage IP pools and firewall groups",
    "infra.manage": "Manage nodes, regions and Active Directory domains",
    "directories.join": "Launch instances that join an Active Directory domain",
    "access.manage": "Manage users, tenants and who can reach what",
}
ROLES = {
    "viewer": {"label": "Viewer", "description": "Can only look: instances and their details.",
               "permissions": ["instances.view"]},
    "operator": {"label": "Operator", "description": "Viewer, plus start/stop/reboot, console and login details.",
                 "permissions": ["instances.view", "instances.operate"]},
    "member": {"label": "Member", "description": "Operator, plus launch, change and terminate instances and manage images.",
               "permissions": ["instances.view", "instances.operate", "instances.create", "instances.modify",
                               "instances.delete", "images.manage"]},
    "admin": {"label": "Administrator", "description": "Member, plus IP pools, firewall groups and joining instances to Active Directory.",
              "permissions": ["instances.view", "instances.operate", "instances.create", "instances.modify",
                              "instances.delete", "images.manage", "network.manage", "directories.join"]},
    "superadmin": {"label": "Super administrator", "description": "Everything, in every region and tenant, including users, tenants, nodes and regions.",
                   "permissions": list(PERMISSIONS)},
}
ROUTE_PERMS = [
    ("GET", r"/api/(me|roles|tenants|regions|nodes|networks|pools|firewall-groups|directories|images|os-types|jobs|vms|keys|storage|scripts)", "instances.view"),
    ("*", r"/api/directories/.+", "infra.manage"),
    ("*", r"/api/scripts(/[^/]+)?", "instances.create"),
    ("GET", r"/api/vms/[^/]+/[^/]+/startup-log", "instances.operate"),
    ("*", r"/api/storage/[^/]+(/.*)?", "infra.manage"),
    ("*", r"/api/uploads(/.*)?", "images.manage"),
    ("GET", r"/api/host-interfaces", "infra.manage"),
    ("GET", r"/api/node-vlans", "infra.manage"),
    ("*", r"/api/networks/[^/]+(/[^/]+)?", "infra.manage"),
    ("*", r"/api/keys(/[^/]+)?", "instances.create"),
    ("DELETE", r"/api/jobs/[^/]+", "instances.view"),
    ("POST", r"/api/vms", "instances.create"),
    ("POST", r"/api/vms/[^/]+/[^/]+/action", "instances.operate"),       # terminate is checked again in the handler
    ("GET", r"/api/vms/[^/]+/[^/]+/(credentials|console-kind)", "instances.operate"),
    ("GET", r"/api/vms/[^/]+/[^/]+/firewall", "instances.view"),
    ("POST", r"/api/vms/[^/]+/[^/]+/image", "images.manage"),
    ("POST", r"/api/vms/[^/]+/[^/]+/migrate", "infra.manage"),
    ("GET", r"/api/vms/[^/]+/[^/]+/users", "instances.operate"),
    ("POST", r"/api/vms/[^/]+/[^/]+/users/[^/]+/password", "instances.modify"),
    ("PUT", r"/api/vms/[^/]+/[^/]+/tenant", "access.manage"),
    ("*", r"/api/vms/[^/]+/[^/]+/(firewall|ip|users|volumes|interfaces|size|media)(/[^/]+)?", "instances.modify"),
    ("DELETE", r"/api/images/[^/]+/[^/]+", "images.manage"),
    ("*", r"/api/pools/[^/]+/[^/]+", "network.manage"),
    ("*", r"/api/firewall-groups/[^/]+", "network.manage"),
    ("*", r"/api/(nodes|regions)(/.*)?", "infra.manage"),
    ("GET", r"/api/pubkey", "infra.manage"),
    ("*", r"/api/(users|tenants)(/.*)?", "access.manage"),
]
# The services an account can be given. Staff accounts made before services existed have all of them.
SERVICES = {"kvm": "KVM virtual machines", "k8s": "VMs on Kubernetes"}
# What only a KVM account may use (the lists /api/vms and /api/nodes answer empty instead).
KVM_PATHS = re.compile(r"/api/(vms/.+|images(/.*)?|uploads(/.*)?|networks(/.*)?|storage(/.*)?|pools/.+|node-vlans|host-interfaces)")
TENANTS_FILE = DATA_DIR / "tenants.json"
ROLES_FILE = DATA_DIR / "roles.json"
DEFAULT_TENANT = "default"
PORTAL_NS = "https://kvm-portal.local/instance/1"
SUPERADMIN_ONLY_PERMS = {"access.manage"}       # never part of a custom role: it would let its holder grant anything
QUOTA_LABELS = {"instances": "instances", "vcpus": "vCPUs", "memory_gb": "GB of memory", "disk_gb": "GB of disk"}
launch_lock = threading.Lock()                  # one quota check and reservation at a time


def load_tenants() -> list:
    if TENANTS_FILE.exists():
        return json.loads(TENANTS_FILE.read_text())
    return [{"name": DEFAULT_TENANT, "description": "Default tenant"}]


def all_roles() -> dict:
    """The built-in roles (as changed on the Roles page, except super administrator) plus the ones created there."""
    custom = json.loads(ROLES_FILE.read_text()) if ROLES_FILE.exists() else {}
    roles = {}
    for name, info in ROLES.items():
        changed = name in custom and name != "superadmin"
        roles[name] = dict(custom[name] if changed else info, builtin=True, changed=changed)
    for name, info in custom.items():
        if name not in ROLES:
            roles[name] = dict(info, builtin=False, changed=False)
    return roles


def profile(username: Optional[str]) -> Optional[dict]:
    """The signed-in user's role and scope. Accounts from before roles existed are super admins."""
    record = load_users().get(username or "")
    if record is None:
        return None
    role = record.get("role") or "superadmin"
    everything = role == "superadmin"
    info = all_roles().get(role) or {"label": role, "permissions": []}      # a role that no longer exists allows nothing
    return {"user": username, "role": role, "role_label": info["label"],
            "permissions": info["permissions"],
            "regions": ["*"] if everything else record.get("regions") or [],
            "tenants": ["*"] if everything else record.get("tenants") or [],
            "services": list(SERVICES) if everything or record.get("services") is None else [x for x in record["services"] if x in SERVICES],
            "customer": bool(record.get("customer"))}


def can(user: dict, permission: str) -> bool:
    return permission in user["permissions"]


def allowed(scope: list, item: str) -> bool:
    return "*" in scope or item in scope


def require(request: Request, permission: str):
    if not can(request.state.user, permission):
        raise HTTPException(403, "Your role does not allow this.")


def check_access(user: dict, method: str, path: str, query_node: Optional[str]) -> Optional[str]:
    """Returns why the request is refused, or None when it may proceed."""
    needed = "superadmin-only"
    for route_method, pattern, permission in ROUTE_PERMS:
        if route_method in ("*", method) and re.fullmatch(pattern, path):
            needed = permission
            break
    if needed == "superadmin-only" and user["role"] != "superadmin" or needed != "superadmin-only" and not can(user, needed):
        return "Your role does not allow this."
    if "kvm" not in user["services"] and (KVM_PATHS.fullmatch(path) or method != "GET" and path == "/api/vms"):
        return "Your account does not include KVM virtual machines."
    known_nodes = {n["name"] for n in load_nodes()}
    vm_path = re.match(r"/api/vms/([^/]+)/([^/]+)", path)
    other = re.match(r"/api/(?:images|nodes|storage|networks)/([^/]+)", path)
    in_path = vm_path.group(1) if vm_path else other.group(1) if other and other.group(1) in known_nodes else None
    node_name = in_path or query_node
    for named in {in_path, query_node}:               # a node in the address and one named beside it: both must be within reach
        if named in known_nodes and not allowed(user["regions"], node_region(named)):
            return "This is outside the regions you have access to."
    pool_path = re.match(r"/api/pools/([^/]+)/", path)
    if pool_path and not allowed(user["regions"], pool_path.group(1)):
        return "This is outside the regions you have access to."
    if vm_path and node_name in known_nodes and "*" not in user["tenants"]:
        try:
            dom = connect(get_node(node_name)).lookupByName(vm_path.group(2))
        except libvirt.libvirtError:
            return None                                # the handler answers "not found"
        if not allowed(user["tenants"], vm_tenant(dom)):
            return "This instance belongs to a tenant you have no access to."
    return None


@app.middleware("http")
async def require_login(request: Request, call_next):
    path = request.url.path
    # For the activity log: the names in a change request (never the whole body; passwords are not kept).
    changing = path.startswith("/api/") and request.method in ("POST", "PUT", "DELETE")
    signed_in = session_user(request.cookies.get(COOKIE))
    signing_in = path in ("/api/auth/login", "/api/auth/setup")
    known = bool(signed_in) or signing_in        # only these are read and written down: a stranger cannot fill the log or the memory
    sent = dict(request.query_params) if changing and known else {}
    if changing and not STREAMED_RE.fullmatch(path):
        length = request.headers.get("content-length") or "0"
        if not length.isdigit() or int(length) > (MAX_BODY if signed_in else 20000):
            return secured(JSONResponse({"detail": "The request is too large."}, status_code=413))
        if known:
            body = await limited_body(request, MAX_BODY if signed_in else 20000)
            if body is None:
                return secured(JSONResponse({"detail": "The request is too large."}, status_code=413))
            if "json" in request.headers.get("content-type", "") and len(body) <= 200000:
                try:
                    parsed = json.loads(body or b"{}")
                    sent.update(parsed if isinstance(parsed, dict) else {})
                except ValueError:
                    pass
    what = describe(request.method, path, sent) if changing and known else None
    who = signed_in or (str(sent.get("username") or "").strip().lower()[:40] if signing_in else "")
    acting_user.set(who)
    response = await guarded(request, call_next, path)
    if changing and known:
        forget_seen()                      # after any change the next look asks the nodes afresh
    if what:
        record(who, what[0] if response.status_code < 400 else f"{what[0]} (refused or failed)", what[1], response.status_code < 400)
    return secured(response)


async def limited_body(request: Request, most: int) -> Optional[bytes]:
    """Reads the body of a request up to a limit, also when it comes without a length. None when it is larger."""
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > most:
            return None
        chunks.append(chunk)
    request._body = b"".join(chunks)          # what the handler reads afterwards
    return request._body


CONTENT_POLICY = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; media-src 'self' data: blob:; "
                  "font-src 'self' data:; connect-src 'self' ws: wss:; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'self'")


def secured(response):
    """What every answer tells the browser: no guessing of file types, no framing by other sites, scripts only from the portal."""
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("Content-Security-Policy", CONTENT_POLICY)
    return response


async def guarded(request: Request, call_next, path: str):
    if path.startswith("/api/") and not path.startswith("/api/auth/"):
        user = profile(session_user(request.cookies.get(COOKIE)))
        if user is None:
            return JSONResponse({"detail": "Sign in required."}, status_code=401)
        request.state.user = user
        refusal = await run_in_threadpool(check_access, user, request.method, path, request.query_params.get("node"))
        if refusal:
            return JSONResponse({"detail": refusal}, status_code=403)
    response = await call_next(request)
    if not path.startswith(("/api/", "/novnc/")):
        response.headers["Cache-Control"] = "no-cache"      # browsers re-check the portal's pages after every update
    return response


def vm_tenant(dom, root=None) -> str:
    """The tenant an instance belongs to: stored in its libvirt metadata."""
    root = ET.fromstring(dom.XMLDesc(0)) if root is None else root
    found = root.findtext(f"metadata/{{{PORTAL_NS}}}instance/{{{PORTAL_NS}}}tenant")   # libvirt prefixes the children too
    if found:
        return found
    name = dom.name()
    pending = next((j.get("tenant") for j in jobs.values() if j["name"] == name and j.get("tenant")), None)
    return pending or DEFAULT_TENANT       # an instance still being created belongs to its job's tenant


def vm_meta(dom, root=None) -> dict:
    """What the portal noted on an instance (in its libvirt metadata): tenant, created, created_by."""
    root = ET.fromstring(dom.XMLDesc(0)) if root is None else root
    element = root.find(f"metadata/{{{PORTAL_NS}}}instance")
    return {child.tag.split("}")[-1]: child.text or "" for child in element} if element is not None else {}


def set_vm_meta(dom, **values):
    """Adds to or changes the portal's notes on an instance, keeping the ones not named."""
    meta = vm_meta(dom, ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)))
    meta.update(values)
    flags = libvirt.VIR_DOMAIN_AFFECT_CONFIG | (libvirt.VIR_DOMAIN_AFFECT_LIVE if dom.isActive() else 0)
    body = "".join(f"<{key}>{xml_escape(str(value))}</{key}>" for key, value in meta.items() if value)
    dom.setMetadata(libvirt.VIR_DOMAIN_METADATA_ELEMENT, f"<instance>{body}</instance>", "portal", PORTAL_NS, flags)


def set_vm_tenant(dom, tenant: str):
    set_vm_meta(dom, tenant=tenant)


def visible(user: dict, region: str, tenant: Optional[str] = None) -> bool:
    """Whether a KVM instance (or job) of this region and tenant is within the user's reach."""
    return "kvm" in user["services"] and allowed(user["regions"], region) and (tenant is None or allowed(user["tenants"], tenant))


@app.get("/api/me")
def me(request: Request):
    return request.state.user


@app.get("/api/roles")
def list_roles():
    holders: dict = {}
    for record in load_users().values():
        role = record.get("role") or "superadmin"
        holders[role] = holders.get(role, 0) + 1
    return [{"id": role, "label": info["label"], "description": info["description"], "builtin": info["builtin"],
             "changed": info["changed"], "editable": role != "superadmin", "permissions": info["permissions"], "users": holders.get(role, 0)} for role, info in all_roles().items()]


@app.get("/api/permissions")
def list_permissions():
    return [{"id": name, "description": text, "custom": name not in SUPERADMIN_ONLY_PERMS}
            for name, text in PERMISSIONS.items()]


class RoleSpec(BaseModel):
    label: str
    description: str = ""
    permissions: List[str] = []


def check_role(body: RoleSpec) -> dict:
    label = re.sub(r"\s+", " ", body.label).strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _.-]{1,39}", label):
        raise HTTPException(400, "Role name: 2-40 letters, digits, spaces, '-', '_' or '.'.")
    if any(p not in PERMISSIONS for p in body.permissions):
        raise HTTPException(400, "Unknown permission.")
    if SUPERADMIN_ONLY_PERMS & set(body.permissions):
        raise HTTPException(400, "Managing users, tenants and access is reserved for super administrators.")
    chosen = set(body.permissions) | {"instances.view"}            # every role can at least look
    return {"label": label, "description": COMMENT_RE.sub("", body.description).strip()[:160],
            "permissions": [p for p in PERMISSIONS if p in chosen]}


@app.post("/api/roles")
def add_role(body: RoleSpec):
    role = check_role(body)
    role_id = re.sub(r"[^a-z0-9]+", "-", role["label"].lower()).strip("-")[:30]
    roles = all_roles()
    if not role_id or role_id in roles or any(r["label"].lower() == role["label"].lower() for r in roles.values()):
        raise HTTPException(409, "A role with this name already exists.")
    custom = load_json(ROLES_FILE, {})
    custom[role_id] = dict(role, **stamp())
    save_json(ROLES_FILE, custom)
    return {"id": role_id}


@app.put("/api/roles/{role_id}")
def update_role(role_id: str, body: RoleSpec):
    """Changes any role except super administrator. Users who hold it get the new permissions on their next request."""
    custom = load_json(ROLES_FILE, {})
    if role_id == "superadmin":
        raise HTTPException(400, "The super administrator role cannot be changed.")
    if role_id not in ROLES and role_id not in custom:
        raise HTTPException(404, "Unknown role.")
    role = check_role(body)
    if any(r["label"].lower() == role["label"].lower() for name, r in all_roles().items() if name != role_id):
        raise HTTPException(409, "A role with this name already exists.")
    custom[role_id] = role
    save_json(ROLES_FILE, custom)
    return {"ok": True}


@app.delete("/api/roles/{role_id}")
def delete_role(role_id: str):
    custom = load_json(ROLES_FILE, {})
    if role_id in ROLES:
        if role_id == "superadmin" or role_id not in custom:
            raise HTTPException(400, "Built-in roles cannot be deleted.")
        del custom[role_id]                        # a changed built-in role goes back to its original permissions
        save_json(ROLES_FILE, custom)
        return {"ok": True, "reset": True}
    if role_id not in custom:
        raise HTTPException(404, "Unknown role.")
    holders = sorted(name for name, record in load_users().items() if record.get("role") == role_id)
    if holders:
        raise HTTPException(409, "These users still have this role: " + ", ".join(holders) + ".")
    del custom[role_id]
    save_json(ROLES_FILE, custom)
    return {"ok": True}


class Quota(BaseModel):
    instances: int = 0                 # 0 = no limit
    vcpus: int = 0
    memory_gb: int = 0
    disk_gb: int = 0


class TenantSpec(BaseModel):
    name: str = ""
    description: str = ""
    quota: Quota = Quota()


class TenantMove(BaseModel):
    tenant: str


def check_quota_spec(quota: Quota) -> dict:
    values = quota.dict()
    if any(not 0 <= value <= 1000000 for value in values.values()):
        raise HTTPException(400, "Quota limits must be 0 (no limit) or a positive number.")
    return values


def vm_footprint(vm: dict) -> dict:
    return {"instances": 1, "vcpus": vm["vcpus"], "memory_gb": vm["memory_mb"] / 1024,
            "disk_gb": sum(d["size_gb"] or 0 for d in vm["disks"] if d["device"] == "disk")}


def tenant_usage(vms: Optional[list] = None) -> dict:
    """What each tenant holds now. An instance still being created counts at the size that was asked for."""
    pending = {(j["node"], j["name"]): j for j in jobs.values() if j["status"] == "running" and j.get("reserve")}
    usage: dict = {}

    def add(tenant: str, amounts: dict):
        total = usage.setdefault(tenant, dict.fromkeys(QUOTA_LABELS, 0))
        for key in QUOTA_LABELS:
            total[key] = round(total[key] + amounts[key], 1)

    for vm in all_vms() if vms is None else vms:
        if (vm["node"], vm["name"]) not in pending:
            add(vm["tenant"], vm_footprint(vm))
    for job in pending.values():
        add(job["tenant"], job["reserve"])
    return usage


def check_quota(tenant: str, extra: dict):
    """Refuses a change that would take a tenant past one of its limits. Shrinking is always allowed."""
    quota = next((t.get("quota") or {} for t in load_tenants() if t["name"] == tenant), {})
    if not any(quota.values()):
        return
    used = tenant_usage().get(tenant) or dict.fromkeys(QUOTA_LABELS, 0)
    for key, label in QUOTA_LABELS.items():
        limit, more = quota.get(key) or 0, extra.get(key) or 0
        if limit and more > 0 and used[key] + more > limit:
            raise HTTPException(409, f"Tenant '{tenant}' has a quota of {limit} {label}: {used[key]:g} in use, "
                                     f"this needs {more:g} more. Ask a super administrator to raise the quota.")


@app.get("/api/tenants")
def list_tenants(request: Request):
    user = request.state.user
    usage = tenant_usage()
    users = load_users()
    return [dict(tenant, quota=dict(dict.fromkeys(QUOTA_LABELS, 0), **(tenant.get("quota") or {})),
                 usage=usage.get(tenant["name"]) or dict.fromkeys(QUOTA_LABELS, 0),
                 instances=(usage.get(tenant["name"]) or {}).get("instances", 0),
                 users=sorted(name for name, record in users.items()
                              if tenant["name"] in (record.get("tenants") or [])) if can(user, "access.manage") else [])
            for tenant in load_tenants() if allowed(user["tenants"], tenant["name"])]


@app.post("/api/tenants")
def add_tenant(body: TenantSpec):
    if not NAME_RE.match(body.name):
        raise HTTPException(400, "Tenant name: lowercase letters, digits and '-', at most 30 characters.")
    tenants = load_tenants()
    if any(t["name"] == body.name for t in tenants):
        raise HTTPException(409, "A tenant with this name already exists.")
    tenants.append({"name": body.name, "description": body.description.strip()[:120], "quota": check_quota_spec(body.quota), **stamp()})
    save_json(TENANTS_FILE, tenants)
    return {"ok": True}


@app.put("/api/tenants/{name}")
def update_tenant(name: str, body: TenantSpec):
    """Changes a tenant's description and quota. A quota below current use only blocks further growth."""
    tenants = load_tenants()
    tenant = next((t for t in tenants if t["name"] == name), None)
    if tenant is None:
        raise HTTPException(404, "Unknown tenant.")
    tenant.update(description=body.description.strip()[:120], quota=check_quota_spec(body.quota))
    save_json(TENANTS_FILE, tenants)
    return {"ok": True}


@app.delete("/api/tenants/{name}")
def delete_tenant(name: str):
    if name == DEFAULT_TENANT:
        raise HTTPException(400, "The default tenant cannot be deleted.")
    owned = [vm["name"] for vm in all_vms() if vm["tenant"] == name]
    if owned:
        raise HTTPException(409, "This tenant still owns instances: " + ", ".join(owned) + ".")
    holders = [user for user, record in load_users().items() if name in (record.get("tenants") or [])]
    if holders:
        raise HTTPException(409, "These users still have access to this tenant: " + ", ".join(holders) + ".")
    save_json(TENANTS_FILE, [t for t in load_tenants() if t["name"] != name])
    return {"ok": True}


@app.put("/api/vms/{node_name}/{vm_name}/tenant")
def move_vm_tenant(node_name: str, vm_name: str, body: TenantMove):
    _node, dom = lookup(node_name, vm_name)
    if body.tenant not in [t["name"] for t in load_tenants()]:
        raise HTTPException(400, "Unknown tenant.")
    try:
        with launch_lock:
            if vm_tenant(dom) != body.tenant:
                check_quota(body.tenant, vm_footprint(vm_info(node_name, dom)))
            set_vm_tenant(dom, body.tenant)
    except libvirt.libvirtError as exc:
        raise HTTPException(409, exc.get_error_message())
    return {"ok": True}


class Credentials(BaseModel):
    username: str
    password: str


class PasswordChange(BaseModel):
    current: str
    new: str


@app.get("/api/auth/status")
def auth_status(request: Request):
    user = profile(session_user(request.cookies.get(COOKIE)))
    return dict(user or {"user": None}, setup_required=not load_users(), logo_custom=custom_logo() is not None, title=portal_title())


@app.post("/api/auth/setup")
def auth_setup(body: Credentials, request: Request, response: Response):
    """Creates the first account. Refused once any account exists."""
    if load_users():
        raise HTTPException(409, "The portal is already set up. Sign in instead.")
    username = body.username.strip().lower()
    if not USER_RE.match(username):
        raise HTTPException(400, "User name: 3-32 lowercase letters, digits, '.', '_' or '-'.")
    if len(body.password) < MIN_PASSWORD:
        raise HTTPException(400, f"Password must be at least {MIN_PASSWORD} characters.")
    save_users({username: dict(hash_password(body.password), role="superadmin", **stamp(username))})
    start_session(response, username, request)
    return profile(username)


def visitor_address(request: Request) -> str:
    """The visitor's own address: behind the public link or a proxy that is the forwarded one, not the proxy's."""
    forwarded = request.headers.get("cf-connecting-ip") or request.headers.get("x-forwarded-for", "").split(",")[0]
    return forwarded.strip()[:45] or (request.client.host if request.client else "unknown")


def signup_note(username: str, password: str) -> Optional[str]:
    """Replaced by the sign-up module: what to tell someone whose sign-up is not approved yet."""
    return None


@app.post("/api/auth/login")
def auth_login(body: Credentials, request: Request, response: Response):
    # Counted per visitor and account, so that one visitor's mistakes do not lock out everyone who comes through the
    # same address (a public link, a proxy), and per account, so that many addresses cannot keep guessing one password.
    now = time.time()
    username = body.username.strip().lower()[:64]
    client = (visitor_address(request), username)
    account = ("*", username)
    count, last = failures.get(client, (0, 0.0))
    total, since = failures.get(account, (0, now))
    if now - since >= USER_LOCKOUT_SECONDS:
        total, since = 0, now
    if count >= MAX_FAILURES and now - last < LOCKOUT_SECONDS:
        raise HTTPException(429, "Too many failed attempts. Wait a minute and try again.")
    if total >= USER_MAX_FAILURES:
        raise HTTPException(429, "Too many failed attempts for this account. Wait ten minutes and try again.")
    if not check_password(username, body.password):
        note = signup_note(username, body.password)      # a sign-up still waiting: say so instead of "wrong password"
        if note:
            raise HTTPException(403, note)
        if len(failures) > 20000:
            failures.clear()
        failures[client] = (count + 1 if now - last < LOCKOUT_SECONDS else 1, now)
        failures[account] = (total + 1, since)
        raise HTTPException(401, "Wrong user name or password.")
    failures.pop(client, None)
    failures.pop(account, None)
    start_session(response, username, request)
    return profile(username)


@app.post("/api/auth/logout")
def auth_logout(request: Request, response: Response):
    sessions.pop(request.cookies.get(COOKIE) or "", None)
    response.delete_cookie(COOKIE)
    return {"ok": True}


@app.post("/api/auth/password")
def auth_password(body: PasswordChange, request: Request):
    token = request.cookies.get(COOKIE)
    username = session_user(token)
    if username is None:
        raise HTTPException(401, "Sign in required.")
    if not check_password(username, body.current):
        raise HTTPException(403, "Current password is wrong.")
    if len(body.new) < MIN_PASSWORD:
        raise HTTPException(400, f"Password must be at least {MIN_PASSWORD} characters.")
    users = load_users()
    users[username].update(hash_password(body.new))
    save_users(users)
    end_sessions(username, keep=token)             # sign out this user's other sessions
    return {"ok": True}


class UserSpec(BaseModel):
    username: str = ""
    password: Optional[str] = None
    role: str = "viewer"
    regions: List[str] = []
    tenants: List[str] = []
    services: Optional[List[str]] = None           # None: all services (staff)


def check_user_access(body: UserSpec) -> dict:
    """Validates a role and scope and returns them in stored form."""
    if body.role not in all_roles():
        raise HTTPException(400, "Unknown role.")
    if body.role == "superadmin":
        return {"role": "superadmin", "regions": ["*"], "tenants": ["*"], "services": None}
    if body.services is not None and any(x not in SERVICES for x in body.services):
        raise HTTPException(400, "Unknown service.")
    regions, tenants = {r["name"] for r in load_regions()}, {t["name"] for t in load_tenants()}
    if any(r != "*" and r not in regions for r in body.regions) or any(t != "*" and t not in tenants for t in body.tenants):
        raise HTTPException(400, "Unknown region or tenant.")
    if not body.regions or not body.tenants:
        raise HTTPException(400, "Give the user access to at least one region and one tenant.")
    return {"role": body.role, "regions": ["*"] if "*" in body.regions else sorted(set(body.regions)),
            "tenants": ["*"] if "*" in body.tenants else sorted(set(body.tenants)),
            "services": None if body.services is None else [x for x in SERVICES if x in body.services]}


def superadmins(users: dict) -> list:
    return [name for name, record in users.items() if (record.get("role") or "superadmin") == "superadmin"]


@app.get("/api/users")
def list_users(request: Request):
    me_name = request.state.user["user"]
    users = load_users()
    return [dict(profile(name), username=name, current=name == me_name, created=users[name].get("created"),
                 created_by=users[name].get("created_by")) for name in sorted(users)]


@app.post("/api/users")
def add_user(body: UserSpec):
    username = body.username.strip().lower()
    if not USER_RE.match(username):
        raise HTTPException(400, "User name: 3-32 lowercase letters, digits, '.', '_' or '-'.")
    if len(body.password or "") < MIN_PASSWORD:
        raise HTTPException(400, f"Password must be at least {MIN_PASSWORD} characters.")
    access = check_user_access(body)
    users = load_users()
    if username in users:
        raise HTTPException(409, f"User '{username}' already exists.")
    users[username] = dict(hash_password(body.password), **access, **stamp())
    save_users(users)
    return {"username": username}


@app.put("/api/users/{username}")
def update_user(username: str, body: UserSpec, request: Request):
    """Changes a user's role and scope, and optionally resets the password."""
    users = load_users()
    if username not in users:
        raise HTTPException(404, f"Unknown user '{username}'.")
    access = check_user_access(body)
    if username == request.state.user["user"] and access["role"] != "superadmin":
        raise HTTPException(400, "You cannot reduce your own access.")
    if access["role"] != "superadmin" and superadmins(users) == [username]:
        raise HTTPException(409, "At least one super administrator must remain.")
    if body.password:
        if len(body.password) < MIN_PASSWORD:
            raise HTTPException(400, f"Password must be at least {MIN_PASSWORD} characters.")
        users[username].update(hash_password(body.password))
    if body.services is None and access["role"] != "superadmin":      # not sent: the services stay as they are
        access["services"] = users[username].get("services")
    users[username].update(access)
    save_users(users)
    if body.password:                              # a reset password signs the user out wherever the old one was used
        end_sessions(username, keep=request.cookies.get(COOKIE) if username == request.state.user["user"] else None)
    return {"ok": True}


@app.delete("/api/users/{username}")
def delete_user(username: str, request: Request):
    if username == request.state.user["user"]:
        raise HTTPException(400, "You cannot delete the account you are signed in with.")
    users = load_users()
    if username not in users:
        raise HTTPException(404, f"Unknown user '{username}'.")
    if superadmins(users) == [username]:
        raise HTTPException(409, "At least one super administrator must remain.")
    del users[username]
    save_users(users)
    for token in [t for t, s in sessions.items() if s["user"] == username]:
        del sessions[token]                        # sign the removed user out everywhere
    return {"ok": True}


# ------------------------------------------------------------------ nodes ---
def load_nodes() -> list:
    if NODES_FILE.exists():
        return json.loads(NODES_FILE.read_text())
    if REMOTE_ONLY:                     # in a container there is no KVM on "this server": every node is added over SSH
        return []
    nodes = [{"name": socket.gethostname(), "host": None, "user": None}]
    save_json(NODES_FILE, nodes)        # replaced in one step, so a reader never sees a half-written file
    return nodes


REGIONS_FILE = DATA_DIR / "regions.json"
DEFAULT_REGION = "default"


def load_regions() -> list:
    if REGIONS_FILE.exists():
        return json.loads(REGIONS_FILE.read_text())
    return [{"name": DEFAULT_REGION, "description": "Default region"}]


def node_region(node_name: str) -> str:
    for node in load_nodes():
        if node["name"] == node_name:
            return node.get("region") or DEFAULT_REGION
    return DEFAULT_REGION


def get_node(name: str) -> dict:
    for node in load_nodes():
        if node["name"] == name:
            return node
    raise HTTPException(404, f"Unknown node '{name}'")


def node_uri(node: dict) -> str:
    if not node.get("host"):
        return "qemu:///system"
    return f"qemu+ssh://{node['user']}@{node['host']}/system"


_conns: dict = {}
_conn_lock = threading.Lock()


def connect(node: dict):
    with _conn_lock:
        conn = _conns.get(node["name"])
        if conn is not None:
            try:
                if conn.isAlive():
                    return conn
            except libvirt.libvirtError:
                pass
        conn = libvirt.open(node_uri(node))
        _conns[node["name"]] = conn
        return conn


def node_run(node: dict, argv: list, timeout: int = 30, input_text: Optional[str] = None):
    """Run a command in the service account's home on a node (locally or over ssh)."""
    if node.get("host"):
        argv = ["ssh", *SSH_OPTS, f"{node['user']}@{node['host']}", shlex.join(argv)]
    return subprocess.run(argv, input=input_text, stdin=None if input_text is not None else subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=timeout, cwd=str(Path.home()))


def lookup(node_name: str, vm_name: str):
    node = get_node(node_name)
    try:
        return node, connect(node).lookupByName(vm_name)
    except libvirt.libvirtError as exc:
        raise HTTPException(404, f"VM '{vm_name}' not found on {node_name}: {exc.get_error_message()}")


# ------------------------------------------------------------------- GPUs ---
GPU_CLASSES = ("0x0300", "0x0302", "0x0380")      # VGA, 3D and other display controllers
PCI_RE = re.compile(r"^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]$")
GPU_CACHE_SECONDS = 30
_gpu_cache: dict = {}


def parse_gpu(xml: str) -> Optional[dict]:
    """Returns a GPU record for a libvirt node-device XML, or None if it is not a GPU."""
    root = ET.fromstring(xml)
    cap = root.find("capability[@type='pci']")
    if cap is None or not (cap.findtext("class") or "").lower().startswith(GPU_CLASSES):
        return None
    domain, bus, slot, function = (int(cap.findtext(k) or "0", 0) for k in ("domain", "bus", "slot", "function"))
    vendor, product, group = cap.find("vendor"), cap.find("product"), cap.find("iommuGroup")
    name = " ".join(filter(None, [vendor.text if vendor is not None else None,
                                  (product.text or product.get("id")) if product is not None else None]))
    return {"address": f"{domain:04x}:{bus:02x}:{slot:02x}.{function:x}", "name": name or "Unknown GPU",
            "driver": root.findtext("driver/name"),
            # Passthrough needs the IOMMU (VT-d / AMD-Vi) switched on in the node's firmware and kernel.
            "ready": group is not None}


def hostdev_addresses(root) -> list:
    out = []
    for addr in root.findall("devices/hostdev[@type='pci']/source/address"):
        domain, bus, slot, function = (int(addr.get(k, "0"), 0) for k in ("domain", "bus", "slot", "function"))
        out.append(f"{domain:04x}:{bus:02x}:{slot:02x}.{function:x}")
    return out


def node_gpus(node: dict, conn) -> list:
    """GPUs of a node with the VM each one is assigned to (hardware list cached briefly)."""
    cached = _gpu_cache.get(node["name"])
    if cached is None or time.time() - cached[0] > GPU_CACHE_SECONDS:
        gpus = []
        for dev in conn.listAllDevices(libvirt.VIR_CONNECT_LIST_NODE_DEVICES_CAP_PCI_DEV):
            try:
                gpu = parse_gpu(dev.XMLDesc(0))
            except (libvirt.libvirtError, ET.ParseError, ValueError):
                continue
            if gpu:
                gpus.append(gpu)
        cached = (time.time(), sorted(gpus, key=lambda g: g["address"]))
        _gpu_cache[node["name"]] = cached
    used = {}
    for dom in conn.listAllDomains():
        try:
            for address in hostdev_addresses(ET.fromstring(dom.XMLDesc(0))):
                used[address] = dom.name()
        except libvirt.libvirtError:
            pass
    return [dict(gpu, used_by=used.get(gpu["address"])) for gpu in cached[1]]


# --------------------------------------------------------------- IP pools ---
# One pool per network name (a VLAN keeps its name on every node): a range of
# addresses the portal hands out. An address counts as used when the portal
# allocated it or when any instance on that network is seen using it.
POOLS_FILE = DATA_DIR / "ip_pools.json"
GROUPS_FILE = DATA_DIR / "firewall_groups.json"
_data_lock = threading.RLock()
MAX_POOL_SIZE = 4096


def load_json(path: Path, default):
    return json.loads(path.read_text()) if path.exists() else default


def save_json(path: Path, data):
    tmp = path.with_suffix(".tmp")
    write_synced(tmp, json.dumps(data, indent=2))
    tmp.replace(path)


def pool_range(pool: dict):
    first, last = int(ipaddress.IPv4Address(pool["start"])), int(ipaddress.IPv4Address(pool["end"]))
    return (str(ipaddress.IPv4Address(n)) for n in range(first, last + 1))


def pool_key(node_name: str, network: str) -> str:
    """Pools belong to a region: a VLAN is one network across the nodes of a region."""
    return f"{node_region(node_name)}/{network}"


def observed_addresses() -> dict:
    """{"region/network": {ip: (vm, node)}} as currently seen on running instances."""
    seen: dict = {}
    for vm in all_vms():
        for nic in vm["nics"]:
            for ip in nic["ips"]:
                seen.setdefault(f"{vm['region']}/{nic['network']}", {})[ip] = (vm["name"], vm["node"])
    return seen


def pool_used(network: str, pool: dict, seen: dict) -> dict:
    used = {ip: {"vm": a["vm"], "node": a["node"], "source": "allocated"} for ip, a in pool["allocations"].items()}
    for ip, (vm, node) in seen.get(network, {}).items():
        used.setdefault(ip, {"vm": vm, "node": node, "source": "seen in use"})
    return used


def next_free(network: str, pool: dict, seen: dict) -> Optional[str]:
    used = pool_used(network, pool, seen)
    return next((ip for ip in pool_range(pool) if ip not in used and ip != pool.get("gateway")), None)


def release_ips(node_name: str, vm_name: str, network: Optional[str] = None, keep: Optional[str] = None):
    with _data_lock:
        pools = load_json(POOLS_FILE, {})
        for name, pool in pools.items():      # the pool of any region: an instance moved between regions keeps its record in the old one
            if network is None or name.split("/", 1)[-1] == network:
                pool["allocations"] = {ip: a for ip, a in pool["allocations"].items()
                                       if ip == keep or not (a["vm"] == vm_name and a["node"] == node_name)}
        save_json(POOLS_FILE, pools)


def claim_ip(network: str, node_name: str, vm_name: str, wanted: Optional[str] = None, seen: Optional[dict] = None) -> dict:
    """Reserves an address on a network for an instance: the next free one, or a specific one.

    Returns {"ip": "a.b.c.d/prefix", "gateway": ..., "dns": ...}. A specific address on a
    network without a pool is simply accepted."""
    with _data_lock:
        pools = load_json(POOLS_FILE, {})
        network, label = pool_key(node_name, network), network
        pool = pools.get(network)
        if pool is None:
            if wanted is None:
                raise HTTPException(400, f"Network '{label}' has no IP pool in this region to take an address from.")
            return {"ip": wanted, "gateway": "", "dns": ""}
        seen = observed_addresses() if seen is None else seen
        prefix = pool["cidr"].split("/")[1]
        if wanted is None:
            address = next_free(network, pool, seen)
            if address is None:
                raise HTTPException(409, f"The IP pool of '{label}' has no free address left.")
        else:
            address = wanted.split("/")[0]
            subnet = ipaddress.IPv4Network(pool["cidr"])
            if ipaddress.IPv4Address(address) not in subnet:
                raise HTTPException(400, f"{address} is not in the subnet of '{label}' ({pool['cidr']}).")
            if "/" in wanted and wanted.split("/")[1] != prefix:
                raise HTTPException(400, f"'{label}' uses the prefix /{prefix}: write {address}/{prefix}.")
            holder = pool_used(network, pool, seen).get(address)
            if holder and not (holder["vm"] == vm_name and holder["node"] == node_name):
                raise HTTPException(409, f"{address} is already used by '{holder['vm']}'.")
        if ipaddress.IPv4Address(address) in ipaddress.IPv4Network(pool["cidr"]):
            pool["allocations"][address] = {"vm": vm_name, "node": node_name}
            save_json(POOLS_FILE, pools)
        return {"ip": wanted or f"{address}/{prefix}", "gateway": pool.get("gateway") or "", "dns": pool.get("dns") or ""}


class PoolSpec(BaseModel):
    cidr: str
    start: str
    end: str
    gateway: Optional[str] = None
    dns: Optional[str] = None


@app.get("/api/pools")
def list_pools(request: Request):
    user = request.state.user
    pools, seen, out = load_json(POOLS_FILE, {}), observed_addresses(), []
    for network, pool in sorted(pools.items()):
        if not allowed(user["regions"], network.split("/", 1)[0]):
            continue
        used = pool_used(network, pool, seen)
        in_range = set(pool_range(pool))
        out.append({"region": network.split("/", 1)[0], "network": network.split("/", 1)[1], "cidr": pool["cidr"], "start": pool["start"], "end": pool["end"],
                    "gateway": pool.get("gateway") or "", "dns": pool.get("dns") or "",
                    "total": len(in_range), "used": len([ip for ip in used if ip in in_range]),
                    "next": next_free(network, pool, seen),
                    # which instance holds which address is only for those who manage the network
                    "addresses": [dict(info, ip=ip) for ip, info in
                                  sorted(used.items(), key=lambda kv: int(ipaddress.IPv4Address(kv[0])))]
                    if can(user, "network.manage") else []})
    return out


@app.put("/api/pools/{region}/{network}")
def save_pool(region: str, network: str, body: PoolSpec):
    if not NET_RE.match(network) or region not in [r["name"] for r in load_regions()]:
        raise HTTPException(400, "Unknown region or invalid network name.")
    network = f"{region}/{network}"
    try:
        subnet = ipaddress.IPv4Network(body.cidr, strict=False)
        start, end = ipaddress.IPv4Address(body.start), ipaddress.IPv4Address(body.end)
        gateway = str(ipaddress.IPv4Address(body.gateway)) if body.gateway else ""
        dns = str(ipaddress.IPv4Address(body.dns)) if body.dns else ""
    except ValueError:
        raise HTTPException(400, "Use a subnet like 10.10.10.0/24 and plain IPv4 addresses for the range, gateway and DNS.")
    if start not in subnet or end not in subnet or start > end:
        raise HTTPException(400, f"The first and last address must lie inside {subnet} and be in order.")
    if int(end) - int(start) + 1 > MAX_POOL_SIZE:
        raise HTTPException(400, f"A pool can hold at most {MAX_POOL_SIZE} addresses.")
    with _data_lock:
        pools = load_json(POOLS_FILE, {})
        made = {key: pools[network][key] for key in ("created", "created_by") if key in pools.get(network, {})} or stamp()
        pools[network] = {"cidr": str(subnet), "start": str(start), "end": str(end), "gateway": gateway, "dns": dns,
                          "allocations": pools.get(network, {}).get("allocations", {}), **made}
        save_json(POOLS_FILE, pools)
    return {"ok": True}


@app.delete("/api/pools/{region}/{network}")
def delete_pool(region: str, network: str):
    with _data_lock:
        pools = load_json(POOLS_FILE, {})
        pools.pop(f"{region}/{network}", None)
        save_json(POOLS_FILE, pools)
    return {"ok": True}


# --------------------------------------------------------------- firewall ---
# Each VM can have a libvirt network filter "portal-<vm>" on all its interfaces. Rules are inbound (who may
# connect to the instance) or outbound (where the instance may connect to); replies to an allowed connection
# always pass, everything else is dropped in both directions. The filter itself is the stored form of the rules.
# Filters made before outbound rules existed carry one "everything out" rule instead, and still work as before.
FW_PROTOCOLS = ("tcp", "udp", "icmp", "all")
FW_DIRECTIONS = ("in", "out")
DEFAULT_OUTBOUND = [{"direction": "out", "protocol": "all", "port_from": None, "port_to": None, "source": "0.0.0.0/0",
                     "description": "All traffic"}]
FW_RULE_PRIORITY, FW_MAX_RULES = 200, 50
COMMENT_RE = re.compile(r"[^A-Za-z0-9 _.,/()-]")


class FwRule(BaseModel):
    direction: str = "in"                  # in: source = who may connect; out: source = where the instance may connect to
    protocol: str
    port_from: Optional[int] = None
    port_to: Optional[int] = None
    source: str = "0.0.0.0/0"
    description: str = ""


class Firewall(BaseModel):
    rules: List[FwRule] = []
    groups: List[str] = []                 # at most one firewall group per instance


class FirewallGroup(BaseModel):
    description: str = ""
    rules: List[FwRule] = []


GROUP_PREFIX = "portal-sg-"


def filter_name(vm_name: str) -> str:
    return f"portal-{vm_name}"


def rule_dict(rule) -> dict:
    if isinstance(rule, dict):
        return dict(rule, direction=rule.get("direction") or "in")
    return {"direction": rule.direction, "protocol": rule.protocol, "port_from": rule.port_from,
            "port_to": rule.port_to, "source": rule.source, "description": rule.description}


def group_rules(group: dict) -> list:
    """A stored group's rules, inbound and outbound. A group saved before outbound rules existed lets everything out."""
    rules = [rule_dict(r) for r in group.get("rules", [])]
    if not group.get("outbound_set"):
        rules += [dict(r) for r in DEFAULT_OUTBOUND]
    return rules


def check_rules(rules: List[FwRule]):
    if len(rules) > FW_MAX_RULES:
        raise HTTPException(400, f"At most {FW_MAX_RULES} firewall rules.")
    for rule in rules:
        if rule.direction not in FW_DIRECTIONS:
            raise HTTPException(400, "Firewall rule direction must be in (inbound) or out (outbound).")
        if rule.protocol not in FW_PROTOCOLS:
            raise HTTPException(400, "Firewall protocol must be tcp, udp, icmp or all.")
        if not CIDR_RE.match(rule.source) or int(rule.source.split("/")[1]) > 32:
            raise HTTPException(400, f"Firewall {'source' if rule.direction == 'in' else 'destination'} '{rule.source}' must look like 10.10.10.0/24 (0.0.0.0/0 = anywhere).")
        if rule.protocol in ("tcp", "udp"):
            first, last = rule.port_from, rule.port_to or rule.port_from
            if first is None or not (1 <= first <= last <= 65535):
                raise HTTPException(400, "TCP and UDP rules need a port or port range between 1 and 65535.")


def build_filter_xml(name: str, rules: list, uuid_text: Optional[str] = None, groups: Optional[list] = None,
                     group_only: bool = False) -> str:
    """An instance's filter (base rules, its groups, its own rules, final drop), or with
    group_only a firewall group's filter: just the accept rules, to be referenced by instances."""
    root = ET.Element("filter", name=name, chain="root")
    if uuid_text:
        ET.SubElement(root, "uuid").text = uuid_text

    def add(action, direction, priority, protocol, **attrs):
        rule = ET.SubElement(root, "rule", action=action, direction=direction, priority=str(priority))
        ET.SubElement(rule, protocol, {k: str(v) for k, v in attrs.items()})

    if not group_only:
        add("accept", "in", 150, "udp", srcportstart=67, srcportend=67, dstportstart=68, dstportend=68)   # DHCP answers
        add("accept", "out", 150, "udp", srcportstart=68, srcportend=68, dstportstart=67, dstportend=67)  # DHCP requests
        for group in groups or []:
            ET.SubElement(root, "filterref", filter=GROUP_PREFIX + group)
    for index, rule in enumerate(rule_dict(r) for r in rules):
        address, prefix = rule["source"].split("/")
        side = "src" if rule["direction"] == "in" else "dst"             # the other end: who connects in, or where it goes out to
        attrs = {f"{side}ipaddr": address, f"{side}ipmask": prefix}
        if rule["protocol"] in ("tcp", "udp"):
            attrs.update(dstportstart=rule["port_from"], dstportend=rule["port_to"] or rule["port_from"])
        comment = COMMENT_RE.sub("", rule.get("description") or "")[:60]
        if comment:
            attrs["comment"] = comment
        add("accept", rule["direction"], FW_RULE_PRIORITY + index, rule["protocol"], **attrs)
    if not group_only:
        add("drop", "in", 1000, "all")
        add("drop", "out", 1000, "all")
    return ET.tostring(root, encoding="unicode")


def filter_groups(xml: str) -> list:
    return [ref.get("filter")[len(GROUP_PREFIX):] for ref in ET.fromstring(xml).findall("filterref")
            if ref.get("filter", "").startswith(GROUP_PREFIX)]


def parse_filter_xml(xml: str) -> list:
    rules = []
    for rule in ET.fromstring(xml).findall("rule"):
        direction = rule.get("direction")
        if direction == "out" and rule.get("action") == "accept" and rule.get("priority") == "100":
            rules += [dict(r) for r in DEFAULT_OUTBOUND]       # a filter from before outbound rules: everything goes out
            continue
        if direction not in FW_DIRECTIONS or rule.get("action") != "accept" \
                or not FW_RULE_PRIORITY <= int(rule.get("priority", "0")) < 1000 or not len(rule):
            continue
        proto, side = rule[0], "src" if direction == "in" else "dst"
        first, last = proto.get("dstportstart"), proto.get("dstportend")
        rules.append({"direction": direction, "protocol": proto.tag, "port_from": int(first) if first else None,
                      "port_to": int(last) if last else None,
                      "source": f"{proto.get(side + 'ipaddr', '0.0.0.0')}/{proto.get(side + 'ipmask', '0')}",
                      "description": proto.get("comment", "")})
    return rules


def filter_uuid(conn, name: str) -> Optional[str]:
    try:
        return conn.nwfilterLookupByName(name).UUIDString()
    except libvirt.libvirtError:
        return None


def define_group(conn, group: str, rules: list):
    name = GROUP_PREFIX + group
    conn.nwfilterDefineXML(build_filter_xml(name, rules, filter_uuid(conn, name), group_only=True))


def define_filter(conn, vm_name: str, rules: list, groups: Optional[list] = None):
    stored = load_json(GROUPS_FILE, {})
    for group in groups or []:
        if group not in stored:
            raise HTTPException(400, f"Unknown firewall group '{group}'.")
        define_group(conn, group, group_rules(stored[group]))   # make sure this node has the group
    name = filter_name(vm_name)
    conn.nwfilterDefineXML(build_filter_xml(name, rules, filter_uuid(conn, name), groups))   # live VMs pick it up at once


def undefine_filter(conn, vm_name: str):
    try:
        conn.nwfilterLookupByName(filter_name(vm_name)).undefine()
    except libvirt.libvirtError:
        pass


def has_firewall(root, vm_name: str) -> bool:
    refs = [ref.get("filter") for ref in root.findall("devices/interface/filterref")]
    return filter_name(vm_name) in refs


def set_interface_filters(dom, enable: bool):
    """Adds or removes the VM's filter on every interface, live and in the saved definition."""
    name = filter_name(dom.name())
    passes = [(libvirt.VIR_DOMAIN_XML_INACTIVE, libvirt.VIR_DOMAIN_AFFECT_CONFIG)]
    if dom.isActive():
        passes.append((0, libvirt.VIR_DOMAIN_AFFECT_LIVE))
    for xml_flag, affect in passes:
        for iface in ET.fromstring(dom.XMLDesc(xml_flag)).findall("devices/interface"):
            for ref in iface.findall("filterref"):
                iface.remove(ref)
            if enable:
                ET.SubElement(iface, "filterref", filter=name)
            dom.updateDeviceFlags(ET.tostring(iface, encoding="unicode"), affect)


BRIDGE_FILTER_CMD = ("test -e /proc/sys/net/bridge/bridge-nf-call-iptables || "
                     "{ sudo modprobe br_netfilter && echo br_netfilter | sudo tee /etc/modules-load.d/kvm-portal-firewall.conf >/dev/null; }")


@app.get("/api/vms/{node_name}/{vm_name}/firewall")
def get_firewall(node_name: str, vm_name: str):
    node, dom = lookup(node_name, vm_name)
    if not has_firewall(ET.fromstring(dom.XMLDesc(0)), vm_name):
        return {"enabled": False, "rules": [], "groups": []}
    try:
        xml = connect(node).nwfilterLookupByName(filter_name(vm_name)).XMLDesc(0)
    except libvirt.libvirtError:
        return {"enabled": False, "rules": [], "groups": []}
    return {"enabled": True, "rules": parse_filter_xml(xml), "groups": filter_groups(xml)}


@app.put("/api/vms/{node_name}/{vm_name}/firewall")
def put_firewall(node_name: str, vm_name: str, body: Firewall):
    if len(body.groups) > 1:
        raise HTTPException(400, "Choose one firewall group.")
    check_rules(body.rules)
    node, dom = lookup(node_name, vm_name)
    conn = connect(node)
    try:
        define_filter(conn, vm_name, body.rules, body.groups)
        if not has_firewall(ET.fromstring(dom.XMLDesc(0)), vm_name):
            result = node_run(node, ["sh", "-c", BRIDGE_FILTER_CMD])
            if result.returncode != 0:
                raise HTTPException(502, "Could not enable packet filtering on the node: " + result.stderr.strip())
            set_interface_filters(dom, True)
    except libvirt.libvirtError as exc:
        raise HTTPException(409, exc.get_error_message())
    xml = conn.nwfilterLookupByName(filter_name(vm_name)).XMLDesc(0)
    return {"enabled": True, "rules": parse_filter_xml(xml), "groups": filter_groups(xml)}


@app.delete("/api/vms/{node_name}/{vm_name}/firewall")
def delete_firewall(node_name: str, vm_name: str):
    node, dom = lookup(node_name, vm_name)
    try:
        set_interface_filters(dom, False)
    except libvirt.libvirtError as exc:
        raise HTTPException(409, exc.get_error_message())
    undefine_filter(connect(node), vm_name)
    return {"enabled": False, "rules": [], "groups": []}


def group_users() -> dict:
    """{group: ["vm @ node", ...]} for every instance filter that references a group."""
    users: dict = {}
    for node in load_nodes():
        try:
            for nwfilter in connect(node).listAllNWFilters():
                name = nwfilter.name()
                if name.startswith("portal-") and not name.startswith(GROUP_PREFIX):
                    for group in filter_groups(nwfilter.XMLDesc(0)):
                        users.setdefault(group, []).append(f"{name[len('portal-'):]} @ {node['name']}")
        except libvirt.libvirtError:
            pass
    return users


@app.get("/api/firewall-groups")
def list_groups(request: Request):
    users = group_users() if can(request.state.user, "network.manage") else {}
    return [{"name": name, "description": group.get("description", ""), "rules": group_rules(group),
             "created": group.get("created"), "created_by": group.get("created_by"),
             "used_by": sorted(users.get(name, []))}
            for name, group in sorted(load_json(GROUPS_FILE, {}).items())]


@app.put("/api/firewall-groups/{name}")
def save_group(name: str, body: FirewallGroup):
    if not NAME_RE.match(name):
        raise HTTPException(400, "Group name: lowercase letters, digits and '-', at most 30 characters.")
    check_rules(body.rules)
    rules = [rule_dict(rule) for rule in body.rules]
    with _data_lock:
        groups = load_json(GROUPS_FILE, {})
        made = {key: groups[name][key] for key in ("created", "created_by") if key in groups.get(name, {})} or stamp()
        groups[name] = {"description": body.description.strip()[:120], "rules": rules, "outbound_set": True, **made}
        save_json(GROUPS_FILE, groups)
    for node in load_nodes():           # nodes that already use the group get the new rules at once
        try:
            conn = connect(node)
            if filter_uuid(conn, GROUP_PREFIX + name):
                define_group(conn, name, rules)
        except libvirt.libvirtError:
            pass
    return {"ok": True}


@app.delete("/api/firewall-groups/{name}")
def delete_group(name: str):
    users = group_users().get(name)
    if users:
        raise HTTPException(409, "This group is still applied to: " + ", ".join(sorted(users)) + ".")
    with _data_lock:
        groups = load_json(GROUPS_FILE, {})
        groups.pop(name, None)
        save_json(GROUPS_FILE, groups)
    for node in load_nodes():
        try:
            connect(node).nwfilterLookupByName(GROUP_PREFIX + name).undefine()
        except libvirt.libvirtError:
            pass
    return {"ok": True}


# ------------------------------------------------------ Active Directory ---
# A directory is one Active Directory domain the portal knows: its name servers and an account that may join
# computers to it. A Windows instance launched "with" a directory sets those name servers, joins the domain during
# its first start and lets the chosen domain groups sign in, so no local users have to be created on it.
DIRECTORIES_FILE = DATA_DIR / "directories.json"
DOMAIN_RE = re.compile(r"^(?=.{3,253}$)[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$")
AD_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@\\$-]{0,103}$")
AD_GROUP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._$-]{0,63}$")
AD_OU_RE = re.compile(r"^(OU|CN)=[A-Za-z0-9 ._,=-]{1,200}$", re.I)
AD_PORTS = {53: "DNS", 88: "Kerberos", 389: "LDAP", 445: "SMB"}


class Directory(BaseModel):
    description: str = ""
    domain: str
    dns: List[str]                                  # name servers of the domain: the primary one first, then the backups
    join_user: str
    join_password: Optional[str] = None             # None when editing = keep the stored one
    ou: str = ""                                    # where new computers go; empty = the domain's default (Computers)
    login_groups: List[str] = ["Domain Users"]      # domain groups that may sign in over Remote Desktop
    admin_groups: List[str] = []                    # domain groups that are administrators of the instance


def load_directories() -> dict:
    return load_json(DIRECTORIES_FILE, {})


@app.get("/api/directories")
def list_directories(request: Request):
    """The directories, without their join password. Who may not manage them sees only what the launch form shows."""
    manager = can(request.state.user, "infra.manage")
    if not manager and not can(request.state.user, "directories.join"):
        return []
    out = []
    for name, d in sorted(load_directories().items()):
        item = {"name": name, "description": d.get("description", ""), "domain": d["domain"], "dns": d["dns"],
                "login_groups": d.get("login_groups", []), "admin_groups": d.get("admin_groups", [])}
        if manager:
            item.update(join_user=d["join_user"], ou=d.get("ou", ""), created=d.get("created"), created_by=d.get("created_by"))
        out.append(item)
    return out


@app.put("/api/directories/{name}")
def save_directory(name: str, body: Directory):
    if not NAME_RE.match(name):
        raise HTTPException(400, "Name: lowercase letters, digits and '-', at most 30 characters.")
    domain = body.domain.strip().lower()
    if not DOMAIN_RE.match(domain):
        raise HTTPException(400, "Domain: the full name of the Active Directory domain, for example corp.example.com.")
    servers = [s.strip() for s in body.dns if s and s.strip()]
    try:
        servers = [str(ipaddress.IPv4Address(s)) for s in servers]
    except ValueError:
        raise HTTPException(400, "Name servers must be plain IPv4 addresses, for example 10.10.10.5.")
    if not 1 <= len(servers) <= 4 or len(set(servers)) != len(servers):
        raise HTTPException(400, "Give one to four different name servers: the primary one first, then the backups.")
    join_user = body.join_user.strip()
    if not AD_ACCOUNT_RE.match(join_user):
        raise HTTPException(400, "Join account: a domain account such as svc-join, svc-join@corp.example.com or CORP\\svc-join.")
    ou = body.ou.strip()
    if ou and not AD_OU_RE.match(ou):
        raise HTTPException(400, "Organisational unit: its full name, for example OU=Servers,DC=corp,DC=example,DC=com.")
    groups = {}
    for label, given in (("login_groups", body.login_groups), ("admin_groups", body.admin_groups)):
        groups[label] = list(dict.fromkeys(g.strip() for g in given if g and g.strip()))
        if len(groups[label]) > 10 or any(not AD_GROUP_RE.match(g) for g in groups[label]):
            raise HTTPException(400, "Groups: up to 10 group names of the domain, such as Domain Users or Server Admins "
                                     "(letters, digits, spaces, '.', '-', '_').")
    with _data_lock:
        directories = load_directories()
        old = directories.get(name, {})
        password = body.join_password if body.join_password else old.get("join_password")
        if old and not body.join_password and (old.get("domain"), old.get("dns")) != (domain, servers):
            # the saved password is handed to the machines that the name servers point to: never to new ones without typing it again
            raise HTTPException(400, "The domain or its name servers changed: type the password of the join account again.")
        if not password:
            raise HTTPException(400, "Give the password of the join account.")
        if len(password) > 127 or any(ord(ch) < 32 for ch in password):
            raise HTTPException(400, "The password of the join account has characters that cannot be used (or is longer than 127).")
        made = {key: old[key] for key in ("created", "created_by") if key in old} or stamp()
        directories[name] = {"description": body.description.strip()[:120], "domain": domain, "dns": servers, "join_user": join_user,
                             "join_password": password, "ou": ou, **groups, **made}
        save_json(DIRECTORIES_FILE, directories)
        os.chmod(DIRECTORIES_FILE, 0o600)          # holds the join account's password: readable by the portal's account only
    return {"ok": True}


@app.delete("/api/directories/{name}")
def delete_directory(name: str):
    with _data_lock:
        directories = load_directories()
        if directories.pop(name, None) is None:
            raise HTTPException(404, "That directory does not exist.")
        save_json(DIRECTORIES_FILE, directories)
        os.chmod(DIRECTORIES_FILE, 0o600)
    return {"ok": True}                            # instances that joined stay in the domain; only new launches are affected


@app.post("/api/directories/{name}/check")
def check_directory(name: str):
    """Tries the name servers of a directory from every node: can the node reach the ports a domain join needs?
    An instance on a VLAN may see a different network than its node, so this is a first check, not a promise."""
    directory = load_directories().get(name)
    if directory is None:
        raise HTTPException(404, "That directory does not exist.")
    probe = "".join(f"for p in {' '.join(str(p) for p in AD_PORTS)}; do timeout 3 bash -c \"</dev/tcp/{ip}/$p\" 2>/dev/null "
                    f"&& echo {ip} $p open || echo {ip} $p closed; done; " for ip in directory["dns"])
    out = []
    for node in load_nodes():
        try:
            done = node_run(node, ["bash", "-c", probe], timeout=20 * len(directory["dns"]))
            seen = {(parts[0], int(parts[1])): parts[2] == "open" for parts in (line.split() for line in done.stdout.splitlines()) if len(parts) == 3}
            out.append({"node": node["name"], "servers": [{"ip": ip, "ports": [{"port": port, "service": service, "open": seen.get((ip, port), False)}
                                                                                 for port, service in AD_PORTS.items()]} for ip in directory["dns"]]})
        except (subprocess.SubprocessError, OSError):
            out.append({"node": node["name"], "error": "The node did not answer."})
    return out


# -------------------------------------------------------------------- VMs ---
def vm_info(node_name: str, dom) -> dict:
    state, max_kb, _mem, vcpus, _cpu = dom.info()
    root = ET.fromstring(dom.XMLDesc(0))

    os_el = root.find(f"metadata/{OSINFO_NS}libosinfo/{OSINFO_NS}os")
    os_id = os_el.get("id") if os_el is not None else ""
    os_label = OS_LABELS.get(os_id) or (" ".join(os_id.rstrip("/").split("/")[-2:]) if os_id else "Unknown")

    disks = []
    for disk in root.findall("devices/disk"):
        source, target = disk.find("source"), disk.find("target")
        path = source.get("file") if source is not None else None
        size_gb = None
        if path and disk.get("device") == "disk":
            try:
                size_gb = round(dom.blockInfo(target.get("dev"))[0] / 1024 ** 3, 1)
            except libvirt.libvirtError:
                pass
        disks.append({"dev": target.get("dev"), "bus": target.get("bus"), "device": disk.get("device"),
                      "file": os.path.basename(path) if path else None, "path": path, "size_gb": size_gb})

    ips: dict = {}
    if state == libvirt.VIR_DOMAIN_RUNNING:
        for src in (libvirt.VIR_DOMAIN_INTERFACE_ADDRESSES_SRC_LEASE,
                    libvirt.VIR_DOMAIN_INTERFACE_ADDRESSES_SRC_AGENT):
            try:
                for iface in dom.interfaceAddresses(src, 0).values():
                    for addr in iface.get("addrs") or []:
                        if addr["type"] == libvirt.VIR_IP_ADDR_TYPE_IPV4 and not addr["addr"].startswith(("127.", "169.254.")):
                            ips.setdefault((iface.get("hwaddr") or "").lower(), set()).add(addr["addr"])
            except libvirt.libvirtError:
                pass

    nics = []
    for iface in root.findall("devices/interface"):
        mac = iface.find("mac").get("address").lower()
        source, model = iface.find("source"), iface.find("model")
        nics.append({"mac": mac,
                     "network": (source.get("network") or source.get("bridge")) if source is not None else None,
                     "model": model.get("type") if model is not None else None,
                     "ips": sorted(ips.get(mac, []))})

    vnc = root.find("devices/graphics[@type='vnc']")
    root_disk = next((d["path"] for d in disks if d["device"] == "disk" and d["path"]), None)
    noted = vm_meta(dom, root)
    return {"node": node_name, "folder": os.path.dirname(root_disk) if root_disk else None, "region": node_region(node_name), "tenant": vm_tenant(dom, root),
            "created": noted.get("created") or None, "created_by": noted.get("created_by") or None,
            "adopted": noted.get("adopted") or None, "adopted_by": noted.get("adopted_by") or None,
            "directory": noted.get("directory") or None, "directory_state": noted.get("directory_state") or None,
            "name": dom.name(), "state": STATES.get(state, "unknown"),
            "vcpus": vcpus, "memory_mb": max_kb // 1024, "os": os_label,
            "family": "windows" if "microsoft" in os_id else "linux",
            "disks": disks, "nics": nics, "gpus": hostdev_addresses(root), "firewall": has_firewall(root, dom.name()),
            "console": vnc is not None or root.find("devices/graphics[@type='spice']") is not None,
            "autostart": bool(dom.autostart())}


@app.get("/api/vms")
def list_vms(request: Request, fresh: bool = False):
    user = request.state.user
    if fresh and time.time() - _seen["vms"][0] > FRESH_SECONDS:      # the Refresh button: ask the nodes now
        forget_seen()
    vms = [vm for vm in all_vms() if visible(user, vm["region"], vm["tenant"])]
    if not can(user, "infra.manage"):              # where things lie on a node is shown only to those who manage it
        for vm in vms:
            vm["folder"] = None
            for disk in vm["disks"]:
                disk["path"] = None
    return vms


# The portal asks the nodes only when someone is looking, and several questions within a few seconds share one
# answer: nothing runs on the nodes or inside instances on the portal's behalf between requests.
CACHE_SECONDS = 8
FRESH_SECONDS = 2                          # a Refresh is answered from an answer this young: nobody can keep the nodes busy with it
_seen_lock = threading.Lock()
_seen = {"vms": (0.0, None), "nodes": (0.0, None)}


def forget_seen():
    _seen["vms"] = _seen["nodes"] = (0.0, None)


def all_vms() -> list:
    with _seen_lock:                       # many looks at the same moment share one question to the nodes
        at, kept = _seen["vms"]
        if kept is None or time.time() - at > CACHE_SECONDS:
            kept = query_vms()
            _seen["vms"] = (time.time(), kept)
    return copy.deepcopy(kept)


def query_vms() -> list:
    vms = []
    for node in load_nodes():
        try:
            for dom in connect(node).listAllDomains():
                try:
                    vms.append(vm_info(node["name"], dom))
                except libvirt.libvirtError:
                    pass          # VM vanished while listing
        except libvirt.libvirtError:
            pass                  # node offline; reported by /api/nodes
    return sorted(vms, key=lambda v: (v["node"], v["name"]))


class Action(BaseModel):
    action: str
    keep_disks: bool = False           # with "delete": remove the instance but leave its disks on the node


@app.post("/api/vms/{node_name}/{vm_name}/action")
def vm_action(node_name: str, vm_name: str, body: Action, request: Request):
    if body.action == "delete":
        require(request, "instances.delete")
    node, dom = lookup(node_name, vm_name)
    try:
        if body.action == "start":
            if not dom.isActive():
                check_capacity(node, dom.info()[3], dom.info()[1] // 1024, skip=vm_name)
            dom.create()
        elif body.action == "shutdown":
            dom.shutdown()
        elif body.action == "reboot":
            dom.reboot()
        elif body.action == "poweroff":
            dom.destroy()
        elif body.action == "delete":
            return {"ok": True, "kept": delete_vm(node, dom, keep_disks=body.keep_disks)}
        else:
            raise HTTPException(400, f"Unknown action '{body.action}'")
    except libvirt.libvirtError as exc:
        raise HTTPException(409, exc.get_error_message())
    return {"ok": True}


def pool_for_dir(conn, folder: str):
    """The storage whose own folder this is (not a sub-folder such as uploads/ or iso/), or None."""
    listed = {s["path"] for s in node_storage(None, conn)}
    return next((pool for pool, path in dir_pools(conn) if path == folder and path in listed and pool.isActive()), None)


def instance_files(conn, dom, disks: bool = True) -> list:
    """The files that belong to this instance alone and go where it goes: its disks, whatever they are called (unless
    read-only, shared, or also attached to another instance), and the discs made for it (named after it). Shared
    installer discs and images stay. This also covers instances that were not made by the portal."""
    name = dom.name()
    used_elsewhere = set()
    for other in conn.listAllDomains():
        if other.name() != name:
            try:
                used_elsewhere |= {s.get("file") for s in ET.fromstring(other.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)).findall("devices/disk/source")}
            except libvirt.libvirtError:
                pass
    files = []
    for disk in ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)).findall("devices/disk"):
        source = disk.find("source")
        path = source.get("file") if source is not None else None
        if not path or path in used_elsewhere:
            continue
        base = os.path.basename(path)
        if disk.get("device") == "disk":
            if disks and disk.find("readonly") is None and disk.find("shareable") is None:
                files.append(path)
        elif base.startswith(name + ".") or base.startswith(name + "-"):
            files.append(path)
    return files


def delete_vm(node: dict, dom, keep_disks: bool = False) -> list:
    """Removes an instance. Its disks go with it unless they are to be kept; the small discs the portal made for its
    first start (they hold its first password) always go. Returns the disk files that were left on the node."""
    name = dom.name()
    conn = connect(node)
    everything = instance_files(conn, dom)
    paths = instance_files(conn, dom, disks=not keep_disks)
    kept = [path for path in everything if path not in paths]
    if dom.isActive():
        dom.destroy()
    dom.undefineFlags(libvirt.VIR_DOMAIN_UNDEFINE_MANAGED_SAVE | libvirt.VIR_DOMAIN_UNDEFINE_SNAPSHOTS_METADATA
                      | libvirt.VIR_DOMAIN_UNDEFINE_NVRAM)
    for path in paths:
        pool = pool_for_dir(conn, os.path.dirname(path))
        try:
            if pool is None:
                raise libvirt.libvirtError("not in a storage of the portal")
            pool.refresh(0)
            conn.storageVolLookupByPath(path).delete(0)
        except libvirt.libvirtError:                   # a folder the portal does not list as storage: remove the file directly
            node_run(node, ["sudo", "rm", "-f", path])
    undefine_filter(conn, name)
    release_ips(node["name"], name)
    node_run(node, ["rm", "-f", f"vm-secrets/{name}.txt"])
    return kept


@app.get("/api/vms/{node_name}/{vm_name}/credentials")
def vm_credentials(node_name: str, vm_name: str):
    node, _dom = lookup(node_name, vm_name)
    result = node_run(node, ["cat", f"vm-secrets/{vm_name}.txt"])
    if result.returncode != 0:
        raise HTTPException(404, "No stored credentials for this VM.")
    creds = dict(line.split(": ", 1) for line in result.stdout.splitlines() if ": " in line)
    return {"user": creds.get("user"), "password": creds.get("password")}


# ------------------------------------------------------------ provisioning ---
class NetSpec(BaseModel):
    network: str
    ip: Optional[str] = None
    auto: bool = False            # take the next free address from the network's IP pool


def forget_ip(node_name: str, network: str, address: str):
    with _data_lock:
        pools = load_json(POOLS_FILE, {})
        pool = pools.get(pool_key(node_name, network))
        if pool and pool["allocations"].pop(address.split("/")[0], None):
            save_json(POOLS_FILE, pools)


# -------------------------------------------- changes on a running instance ---
# Settings inside the guest (addresses, users, formatting a new volume) are made
# through the QEMU guest agent, which every portal-created instance runs.
MAC_RE = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")
IPV4_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")
ANY_USER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,30}$")
KEY_CHARS_RE = re.compile(r"^[A-Za-z0-9+/=@ ._:-]+$")


def vm_family(dom) -> str:
    os_el = ET.fromstring(dom.XMLDesc(0)).find(f"metadata/{OSINFO_NS}libosinfo/{OSINFO_NS}os")
    return "windows" if os_el is not None and "microsoft" in os_el.get("id", "") else "linux"


def agent_call(dom, command: str, arguments: Optional[dict] = None, timeout: int = 15):
    try:
        reply = libvirt_qemu.qemuAgentCommand(
            dom, json.dumps({"execute": command, "arguments": arguments or {}}), timeout, 0)
    except libvirt.libvirtError as exc:
        raise HTTPException(409, "The instance's guest agent did not answer. The instance must be running, fully "
                                 f"booted and created by the portal. ({exc.get_error_message()})")
    return json.loads(reply)["return"]


def guest_script(dom, family: str, script: str, stdin: Optional[str] = None, wait: int = 120) -> str:
    """Runs a shell (Linux) or PowerShell (Windows) script as root/SYSTEM inside the guest."""
    if family == "windows":
        full = '$ProgressPreference="SilentlyContinue"; $ErrorActionPreference="Stop"; ' + script
        path, argv = "powershell.exe", ["-NoProfile", "-NonInteractive", "-EncodedCommand",
                                         base64.b64encode(full.encode("utf-16-le")).decode()]
    else:       # the agent starts commands with a minimal PATH
        path, argv = "/bin/sh", ["-c", "export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\n" + script]
    arguments = {"path": path, "arg": argv, "capture-output": True}
    if stdin is not None:
        arguments["input-data"] = base64.b64encode(stdin.encode()).decode()
    pid = agent_call(dom, "guest-exec", arguments)["pid"]
    deadline = time.time() + wait
    while time.time() < deadline:
        status = agent_call(dom, "guest-exec-status", {"pid": pid})
        if status["exited"]:
            text = "".join(base64.b64decode(status.get(key, "")).decode(errors="replace")
                           for key in ("out-data", "err-data"))
            text = "\n".join(line for line in text.splitlines()
                             if line.strip() and not line.startswith(("#< CLIXML", "<Objs"))).strip()
            if status.get("exitcode", 1) != 0:
                raise HTTPException(502, "The change failed inside the instance: " + (text[-500:] or "no output"))
            return text
        time.sleep(0.5)
    raise HTTPException(504, "The instance did not finish the change in time.")


LINUX_SET_IP = r"""set -e
MAC='{mac}'; IP='{ip}'; GW='{gw}'; DNS='{dns}'
IF=$(ip -o link | grep -i "$MAC" | awk -F': ' '{{print $2}}' | cut -d@ -f1 | head -1)
[ -n "$IF" ] || {{ echo "No interface with MAC $MAC inside the instance."; exit 1; }}
if command -v nmcli >/dev/null 2>&1 && systemctl is-active -q NetworkManager; then
    CON=$(nmcli -g GENERAL.CONNECTION device show "$IF" 2>/dev/null || true)
    if [ -z "$CON" ] || [ "$CON" = "--" ]; then
        CON="portal-$IF"
        nmcli con add type ethernet ifname "$IF" con-name "$CON" >/dev/null
    fi
    nmcli con mod "$CON" ipv4.method manual ipv4.addresses "$IP" ipv4.gateway "$GW" ipv4.dns "$DNS"
    nmcli device reapply "$IF" >/dev/null 2>&1 || nmcli con up "$CON" >/dev/null
elif command -v netplan >/dev/null 2>&1; then
    python3 - "$IF" "$MAC" "$IP" "$GW" "$DNS" <<'PY'
import glob, os, sys, yaml
ifname, mac, ip, gw, dns = sys.argv[1:6]
found = None
for path in sorted(glob.glob('/etc/netplan/*.yaml')):
    doc = yaml.safe_load(open(path)) or {{}}
    for key, cfg in ((doc.get('network') or {{}}).get('ethernets') or {{}}).items():
        if key == ifname or str((cfg.get('match') or {{}}).get('macaddress', '')).lower() == mac:
            found = (path, doc, cfg)
if found is None:
    path = '/etc/netplan/90-portal.yaml'
    doc = (yaml.safe_load(open(path)) if os.path.exists(path) else None) or {{'network': {{'version': 2}}}}
    cfg = doc['network'].setdefault('ethernets', {{}}).setdefault(ifname, {{'match': {{'macaddress': mac}}, 'set-name': ifname}})
    found = (path, doc, cfg)
path, doc, cfg = found
for key in ('dhcp4', 'addresses', 'routes', 'gateway4', 'nameservers'):
    cfg.pop(key, None)
cfg['dhcp4'] = False
cfg['addresses'] = [ip]
if gw:
    cfg['routes'] = [{{'to': 'default', 'via': gw}}]
if dns:
    cfg['nameservers'] = {{'addresses': [dns]}}
with open(path, 'w') as handle:
    yaml.safe_dump(doc, handle, default_flow_style=False)
os.chmod(path, 0o600)
PY
    netplan apply
else
    echo "This Linux system uses neither NetworkManager nor netplan."; exit 1
fi
ip -br -4 addr show "$IF"
"""

WINDOWS_SET_IP = r"""
$a = Get-NetAdapter | Where-Object MacAddress -eq '{winmac}'
if (-not $a) {{ throw 'No network adapter with MAC {winmac} inside the instance.' }}
Set-NetIPInterface -InterfaceIndex $a.ifIndex -Dhcp Disabled
Get-NetIPAddress -InterfaceIndex $a.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue | Remove-NetIPAddress -Confirm:$false -ErrorAction SilentlyContinue
Get-NetRoute -InterfaceIndex $a.ifIndex -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue | Remove-NetRoute -Confirm:$false -ErrorAction SilentlyContinue
$params = @{{ InterfaceIndex = $a.ifIndex; IPAddress = '{address}'; PrefixLength = {prefix} }}
if ('{gw}') {{ $params.DefaultGateway = '{gw}' }}
New-NetIPAddress @params | Out-Null
if ('{dns}') {{ Set-DnsClientServerAddress -InterfaceIndex $a.ifIndex -ServerAddresses '{dns}' }}
(Get-NetIPAddress -InterfaceIndex $a.ifIndex -AddressFamily IPv4).IPAddress
"""


def set_guest_ip(dom, mac: str, ip: str, gateway: str = "", dns: str = "") -> str:
    family = vm_family(dom)
    if family == "windows":
        address, prefix = ip.split("/")
        script = WINDOWS_SET_IP.format(winmac=mac.upper().replace(":", "-"), address=address, prefix=prefix,
                                       gw=gateway, dns=dns)
    else:
        script = LINUX_SET_IP.format(mac=mac, ip=ip, gw=gateway, dns=dns)
    return guest_script(dom, family, script)


class IpChange(BaseModel):
    mac: str
    ip: Optional[str] = None
    auto: bool = False            # take the next free address from the network's IP pool
    gateway: Optional[str] = None
    dns: Optional[str] = None


def check_ip_change(body) -> tuple:
    gateway, dns = (body.gateway or "").strip(), (body.dns or "").strip()
    if not body.auto and (not body.ip or not CIDR_RE.match(body.ip) or int(body.ip.split("/")[1]) > 32):
        raise HTTPException(400, "IP address must look like 10.10.10.21/24.")
    if (gateway and not IPV4_RE.match(gateway)) or (dns and not IPV4_RE.match(dns)):
        raise HTTPException(400, "Gateway and DNS server must be plain IPv4 addresses, for example 10.10.10.1.")
    return gateway, dns


@app.post("/api/vms/{node_name}/{vm_name}/ip")
def change_ip(node_name: str, vm_name: str, body: IpChange):
    _node, dom = lookup(node_name, vm_name)
    mac = body.mac.lower()
    nets = {i.find("mac").get("address", "").lower(): i.find("source").get("network")
            for i in ET.fromstring(dom.XMLDesc(0)).findall("devices/interface")}
    if not MAC_RE.match(mac) or mac not in nets:
        raise HTTPException(400, "This instance has no such network interface.")
    gateway, dns = check_ip_change(body)
    network = nets[mac]
    claim = claim_ip(network, node_name, vm_name, None if body.auto else body.ip)
    gateway, dns = gateway or claim["gateway"], dns or claim["dns"]          # an address from the pool comes with its gateway and DNS
    try:
        result = set_guest_ip(dom, mac, claim["ip"], gateway, dns)
    except HTTPException:
        forget_ip(node_name, network, claim["ip"])
        raise
    if list(nets.values()).count(network) == 1:      # this interface's previous address is free again
        release_ips(node_name, vm_name, network, keep=claim["ip"].split("/")[0])
    return {"ok": True, "ip": claim["ip"], "result": result}


def check_windows_password(password: str, username: str):
    """Windows refuses simple passwords; say why here instead of failing inside the instance."""
    kinds = sum(bool(re.search(pattern, password)) for pattern in (r"[a-z]", r"[A-Z]", r"[0-9]", r"[^A-Za-z0-9]"))
    if kinds < 3 or (len(username) > 2 and username.lower() in password.lower()):
        raise HTTPException(400, "Windows needs a stronger password: at least 8 characters with three of these four - "
                                 "a lowercase letter, a capital letter, a digit, a symbol - and it must not contain the user name.")


class GuestUser(BaseModel):
    username: str
    password: Optional[str] = None
    ssh_key: Optional[str] = None
    admin: bool = False


@app.post("/api/vms/{node_name}/{vm_name}/users")
def guest_user(node_name: str, vm_name: str, body: GuestUser):
    """Creates the user inside the instance, or resets the password of an existing one."""
    _node, dom = lookup(node_name, vm_name)
    family = vm_family(dom)
    name, key = body.username.strip(), check_ssh_key(body.ssh_key)
    if not ANY_USER_RE.match(name) or name.lower() == "root":
        raise HTTPException(400, "User name: start with a letter, then letters, digits, '-' or '_' (not root).")
    if body.password and not GUEST_PASSWORD_RE.match(body.password):
        raise HTTPException(400, "Password: 8-64 characters, no spaces.")
    if key and not KEY_CHARS_RE.match(key):
        raise HTTPException(400, "The SSH key contains unexpected characters.")
    if family == "windows":
        if not body.password:
            raise HTTPException(400, "A Windows user needs a password.")
        check_windows_password(body.password, name)
        script = f"""
try {{
    $secure = ConvertTo-SecureString ([Console]::In.ReadLine()) -AsPlainText -Force
    if (Get-LocalUser -Name '{name}' -ErrorAction SilentlyContinue) {{ Set-LocalUser -Name '{name}' -Password $secure; 'Password reset for {name}.' }}
    else {{
        New-LocalUser -Name '{name}' -Password $secure -PasswordNeverExpires | Out-Null
        Add-LocalGroupMember -Group 'Users' -Member '{name}' -ErrorAction SilentlyContinue
        Add-LocalGroupMember -Group 'Remote Desktop Users' -Member '{name}' -ErrorAction SilentlyContinue
        'User {name} created.'
    }}
    {f"Add-LocalGroupMember -Group 'Administrators' -Member '{name}' -ErrorAction SilentlyContinue" if body.admin else ""}
}} catch {{ [Console]::Out.WriteLine($_.Exception.Message); exit 1 }}
"""
        return {"ok": True, "result": guest_script(dom, family, script, stdin=body.password + "\n")}
    if not body.password and not key:
        raise HTTPException(400, "Give a password, an SSH key, or both.")
    script = f"""set -e
U='{name}'
if id "$U" >/dev/null 2>&1; then echo "User $U updated."; else useradd -m -s /bin/bash "$U"; echo "User $U created."; fi
{'chpasswd' if body.password else 'true'}
if [ '{'yes' if body.admin else 'no'}' = yes ]; then G=sudo; getent group sudo >/dev/null || G=wheel; usermod -aG "$G" "$U"; fi
KEY='{key}'
if [ -n "$KEY" ]; then
    H=$(getent passwd "$U" | cut -d: -f6)
    install -d -m 700 -o "$U" -g "$U" "$H/.ssh"
    grep -qxF "$KEY" "$H/.ssh/authorized_keys" 2>/dev/null || echo "$KEY" >> "$H/.ssh/authorized_keys"
    chown "$U:$U" "$H/.ssh/authorized_keys"; chmod 600 "$H/.ssh/authorized_keys"
fi
"""
    return {"ok": True, "result": guest_script(dom, family, script,
                                               stdin=f"{name}:{body.password}\n" if body.password else None)}


# The accounts that exist inside an instance, read through its guest agent.
LINUX_LIST_USERS = r"""
getent passwd | while IFS=: read -r n _ uid _ _ home shell; do
    if [ "$uid" -eq 0 ] || { [ "$uid" -ge 1000 ] && [ "$uid" -lt 60000 ]; }; then
        groups="$(id -nG "$n" 2>/dev/null)"
        admin=no; [ "$uid" -eq 0 ] && admin=yes
        for g in $groups; do case "$g" in sudo|wheel|admin) admin=yes ;; esac; done
        grep -qsE "^[[:space:]]*$n[[:space:]]" /etc/sudoers /etc/sudoers.d/* 2>/dev/null && admin=yes
        state="$(passwd -S "$n" 2>/dev/null | awk '{print $2}')"
        keys=0; [ -s "$home/.ssh/authorized_keys" ] && keys="$(grep -cvE '^[[:space:]]*(#|$)' "$home/.ssh/authorized_keys")"
        echo "$n|$uid|$groups|$admin|$state|$shell|$keys"
    fi
done
"""
WINDOWS_LIST_USERS = r"""
$admins = @(); try { $admins = @(Get-LocalGroupMember -SID 'S-1-5-32-544' | ForEach-Object { $_.SID.Value }) } catch { }
$groups = @{}
foreach ($g in Get-LocalGroup) {
    try { foreach ($m in @(Get-LocalGroupMember -Group $g.Name)) { $groups[$m.SID.Value] = @($groups[$m.SID.Value]) + $g.Name } } catch { }
}
Get-LocalUser | ForEach-Object {
    '{0}|{1}|{2}|{3}|{4}' -f $_.Name, $_.Enabled, ($admins -contains $_.SID.Value), (@($groups[$_.SID.Value] | Where-Object { $_ }) -join ','), $_.Description
}
"""
GUEST_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9 ._-]{0,31}$")
WINDOWS_HIDDEN_USERS = {"DefaultAccount", "WDAGUtilityAccount"}


@app.get("/api/vms/{node_name}/{vm_name}/users")
def list_guest_users(node_name: str, vm_name: str):
    """The accounts inside a running instance, with their rights. Needs the guest agent."""
    _node, dom = lookup(node_name, vm_name)
    family, users = vm_family(dom), []
    output = guest_script(dom, family, WINDOWS_LIST_USERS if family == "windows" else LINUX_LIST_USERS, wait=60)
    for line in output.splitlines():
        parts = line.split("|", 4 if family == "windows" else 6)
        if family == "windows" and len(parts) == 5 and parts[0] not in WINDOWS_HIDDEN_USERS:
            groups = [g for g in parts[3].split(",") if g]
            users.append({"name": parts[0], "admin": parts[2] == "True", "enabled": parts[1] == "True", "groups": groups,
                          "password": "set", "keys": 0, "builtin": parts[0] in ("Administrator", "Guest"),
                          "note": parts[4].strip()})
        elif family != "windows" and len(parts) == 7:
            state = parts[4].upper()
            login = not parts[5].endswith(("nologin", "/false"))
            users.append({"name": parts[0], "admin": parts[3] == "yes", "enabled": login,
                          "groups": parts[2].split(), "builtin": parts[1] == "0", "keys": int(parts[6]) if parts[6].isdigit() else 0,
                          "password": "locked" if state.startswith("L") else "none" if state.startswith("N") else "set",
                          "note": "" if login else "Cannot sign in (no login shell)"})
    return {"family": family, "users": sorted(users, key=lambda u: (not u["admin"], u["name"].lower()))}


class PasswordReset(BaseModel):
    password: str
    enable: bool = False               # also switch a disabled account back on


@app.post("/api/vms/{node_name}/{vm_name}/users/{username}/password")
def reset_guest_password(node_name: str, vm_name: str, username: str, body: PasswordReset):
    """Sets a new password for an account that exists inside the instance (also root or Administrator)."""
    _node, dom = lookup(node_name, vm_name)
    family = vm_family(dom)
    if not GUEST_ACCOUNT_RE.match(username):
        raise HTTPException(400, "This user name cannot be handled from the portal.")
    if not GUEST_PASSWORD_RE.match(body.password):
        raise HTTPException(400, "Password: 8-64 characters, no spaces.")
    if family == "windows":
        check_windows_password(body.password, username)
        script = f"""
try {{
    $secure = ConvertTo-SecureString ([Console]::In.ReadLine()) -AsPlainText -Force
    if (-not (Get-LocalUser -Name '{username}' -ErrorAction SilentlyContinue)) {{ throw "There is no user '{username}' in this instance." }}
    Set-LocalUser -Name '{username}' -Password $secure
    {f"Enable-LocalUser -Name '{username}'" if body.enable else ""}
    'Password of {username} was reset{" and the account enabled" if body.enable else ""}.'
}} catch {{ [Console]::Out.WriteLine($_.Exception.Message); exit 1 }}
"""
        return {"ok": True, "result": guest_script(dom, family, script, stdin=body.password + "\n")}
    script = f"""U='{username}'
id "$U" >/dev/null 2>&1 || {{ echo "There is no user '$U' in this instance."; exit 1; }}
chpasswd || exit 1
{'usermod -U "$U" 2>/dev/null || passwd -u "$U" >/dev/null 2>&1 || true' if body.enable else 'true'}
echo "Password of $U was reset."
"""
    return {"ok": True, "result": guest_script(dom, family, script, stdin=f"{username}:{body.password}\n")}


HOST_RESERVE_MB = 1024             # memory left to the node itself; instances never get it


def check_capacity(node: dict, vcpus: int, memory_mb: int, skip: Optional[str] = None):
    """Refuses an instance the node cannot carry. Memory is never promised twice: when instances together ask for
    more than the node has, the node's kernel kills one of them, which looks like a crash."""
    conn = connect(node)
    _arch, total_mb, cpus = conn.getInfo()[:3]
    if vcpus > cpus:
        raise HTTPException(409, f"{node['name']} has {cpus} CPU cores, so an instance there can have at most {cpus} vCPUs.")
    held = sum(d.info()[1] for d in conn.listAllDomains(libvirt.VIR_CONNECT_LIST_DOMAINS_ACTIVE) if d.name() != skip) // 1024
    held += sum(int(j["reserve"]["memory_gb"] * 1024) for j in jobs.values()
                if j["status"] == "running" and j["node"] == node["name"] and j["name"] != skip and j.get("reserve"))
    room = max(total_mb - HOST_RESERVE_MB - held, 0)
    if memory_mb > room:
        raise HTTPException(409, f"Not enough memory on {node['name']}: it has {total_mb / 1024:.0f} GB, running instances hold {held / 1024:.1f} GB "
                                 f"and 1 GB is kept for the node itself, so {room / 1024:.1f} GB is free. This instance needs {memory_mb / 1024:.1f} GB.")


class SizeChange(BaseModel):
    vcpus: int
    memory_mb: int


@app.put("/api/vms/{node_name}/{vm_name}/size")
def change_size(node_name: str, vm_name: str, body: SizeChange):
    node, dom = lookup(node_name, vm_name)
    if not (1 <= body.vcpus <= 64 and 512 <= body.memory_mb <= 262144):
        raise HTTPException(400, "CPU or memory size out of range.")
    check_capacity(node, body.vcpus, body.memory_mb, skip=vm_name)
    config, kib = libvirt.VIR_DOMAIN_AFFECT_CONFIG, body.memory_mb * 1024
    _state, max_kb, _mem, vcpus, _cpu = dom.info()
    check_quota(vm_tenant(dom), {"vcpus": body.vcpus - vcpus, "memory_gb": (kib - max_kb) / 1024 ** 2})
    try:
        dom.setVcpusFlags(body.vcpus, config | libvirt.VIR_DOMAIN_VCPU_MAXIMUM)
        dom.setVcpusFlags(body.vcpus, config)
        dom.setMemoryFlags(kib, config | libvirt.VIR_DOMAIN_MEM_MAXIMUM)
        dom.setMemoryFlags(kib, config)
    except libvirt.libvirtError as exc:
        raise HTTPException(409, exc.get_error_message())
    return {"ok": True, "restart_required": bool(dom.isActive())}


class VolumeAdd(BaseModel):
    size_gb: int


@app.post("/api/vms/{node_name}/{vm_name}/volumes")
def add_volume(node_name: str, vm_name: str, body: VolumeAdd):
    node, dom = lookup(node_name, vm_name)
    if not 1 <= body.size_gb <= 2000:
        raise HTTPException(400, "Volume size must be 1-2000 GB.")
    check_quota(vm_tenant(dom), {"disk_gb": body.size_gb})
    conn, family = connect(node), vm_family(dom)
    root = ET.fromstring(dom.XMLDesc(0))
    used = {t.get("dev") for t in root.findall("devices/disk/target")}
    target = next((f"vd{c}" for c in "bcdefghijklmnop" if f"vd{c}" not in used), None)
    if target is None:
        raise HTTPException(409, "This instance has no free disk slot.")
    try:
        root_disk = root.find("devices/disk[@device='disk']/source")                 # the new volume goes next to the root disk
        pool = (pool_for_dir(conn, os.path.dirname(root_disk.get("file") or "")) if root_disk is not None else None) \
            or conn.storagePoolLookupByName("default")
        pool.refresh(0)
        names, index = set(pool.listVolumes()), 1
        while f"{vm_name}-data{index}.qcow2" in names:
            index += 1
        volume = pool.createXML(f"<volume><name>{vm_name}-data{index}.qcow2</name>"
                                f"<capacity unit='G'>{body.size_gb}</capacity>"
                                "<target><format type='qcow2'/></target></volume>", 0)
        serial = f"portal{index}"
        flags = libvirt.VIR_DOMAIN_AFFECT_CONFIG | (libvirt.VIR_DOMAIN_AFFECT_LIVE if dom.isActive() else 0)
        dom.attachDeviceFlags(f"<disk type='file' device='disk'><driver name='qemu' type='qcow2'/>"
                              f"<source file='{volume.path()}'/><target dev='{target}' bus='virtio'/>"
                              f"<serial>{serial}</serial></disk>", flags)
    except libvirt.libvirtError as exc:
        raise HTTPException(409, exc.get_error_message())
    note = "Attached. Start the instance, then format the new disk inside it."
    if dom.isActive():
        try:
            if family == "windows":
                guest_script(dom, family, "Start-Sleep 5; Get-Disk | Where-Object PartitionStyle -eq 'RAW' | "
                             "Initialize-Disk -PartitionStyle GPT -PassThru | New-Partition -AssignDriveLetter "
                             "-UseMaximumSize | Format-Volume -FileSystem NTFS -NewFileSystemLabel Data -Confirm:$false | Out-Null")
                note = "Attached and formatted with a new drive letter."
            else:
                where = guest_script(dom, family, f"""set -e
D=/dev/disk/by-id/virtio-{serial}
for i in 1 2 3 4 5 6 7 8 9 10; do [ -e "$D" ] && break; sleep 1; done
N=1; MP=/data; while mountpoint -q "$MP" || grep -q " $MP " /etc/fstab; do N=$((N+1)); MP=/data$N; done
mkfs.ext4 -q -L "vol-{serial}" "$D"
mkdir -p "$MP"; echo "LABEL=vol-{serial} $MP ext4 defaults,nofail 0 2" >> /etc/fstab; mount "$MP"; echo "$MP"
""")
                note = f"Attached, formatted and mounted on {where.splitlines()[-1]}."
        except HTTPException as exc:
            note = f"Attached, but it could not be formatted automatically: {exc.detail}"
    return {"ok": True, "result": note}


class InterfaceAdd(BaseModel):
    network: str
    ip: Optional[str] = None
    auto: bool = False
    gateway: Optional[str] = None
    dns: Optional[str] = None


@app.post("/api/vms/{node_name}/{vm_name}/interfaces")
def add_interface(node_name: str, vm_name: str, body: InterfaceAdd):
    node, dom = lookup(node_name, vm_name)
    if not NET_RE.match(body.network):
        raise HTTPException(400, "Invalid network name.")
    gateway, dns = check_ip_change(body) if (body.ip or body.auto) else ("", "")
    root, family = ET.fromstring(dom.XMLDesc(0)), vm_family(dom)
    try:
        connect(node).networkLookupByName(body.network)
    except libvirt.libvirtError:
        raise HTTPException(400, f"Network '{body.network}' does not exist on {node_name}.")
    if body.ip or body.auto:
        claim = claim_ip(body.network, node_name, vm_name, None if body.auto else body.ip)
        body.ip = claim["ip"]
        gateway, dns = gateway or claim["gateway"], dns or claim["dns"]      # an address from the pool comes with its gateway and DNS
    mac = "52:54:00:" + ":".join(f"{secrets.randbelow(256):02x}" for _ in range(3))
    model = "e1000e" if family == "windows" else "virtio"
    filterref = f"<filterref filter='{filter_name(vm_name)}'/>" if has_firewall(root, vm_name) else ""
    flags = libvirt.VIR_DOMAIN_AFFECT_CONFIG | (libvirt.VIR_DOMAIN_AFFECT_LIVE if dom.isActive() else 0)
    try:
        dom.attachDeviceFlags(f"<interface type='network'><mac address='{mac}'/><source network='{body.network}'/>"
                              f"<model type='{model}'/>{filterref}</interface>", flags)
    except libvirt.libvirtError as exc:
        if body.ip:
            forget_ip(node_name, body.network, body.ip)
        message = exc.get_error_message()
        if dom.isActive() and re.search(r"PCI slots|hotplug", message, re.I):
            message = (f"{vm_name} has no free slot for another network card while it is running. "
                       "Stop the instance, add the interface, then start it again.")
        raise HTTPException(409, message)
    note = "Interface attached."
    if body.ip and dom.isActive():
        try:
            time.sleep(6)                                  # let the guest discover the new card
            set_guest_ip(dom, mac, body.ip, gateway, dns)
            note = f"Interface attached with address {body.ip}."
        except HTTPException as exc:
            note = f"Interface attached, but the address could not be set: {exc.detail}"
    elif body.ip:
        note = "Interface attached. Set its address after the instance has started."
    return {"ok": True, "mac": mac, "result": note}


def detach_devices(dom, kind: str, match) -> int:
    """Detaches matching devices from the running instance and from its saved definition."""
    passes = [(libvirt.VIR_DOMAIN_XML_INACTIVE, libvirt.VIR_DOMAIN_AFFECT_CONFIG)]
    if dom.isActive():
        passes.append((0, libvirt.VIR_DOMAIN_AFFECT_LIVE))
    count = 0
    for xml_flag, affect in passes:
        for device in ET.fromstring(dom.XMLDesc(xml_flag)).findall(f"devices/{kind}"):
            if match(device):
                dom.detachDeviceFlags(ET.tostring(device, encoding="unicode"), affect)
                count += 1
    return count


@app.delete("/api/vms/{node_name}/{vm_name}/interfaces/{mac}")
def remove_interface(node_name: str, vm_name: str, mac: str):
    _node, dom = lookup(node_name, vm_name)
    mac = mac.lower()
    nets = {i.find("mac").get("address", "").lower(): i.find("source").get("network")
            for i in ET.fromstring(dom.XMLDesc(0)).findall("devices/interface")}
    if mac not in nets:
        raise HTTPException(404, "This instance has no such network interface.")
    if len(nets) < 2:
        raise HTTPException(409, "An instance must keep at least one network interface.")
    try:
        detach_devices(dom, "interface", lambda dev: dev.find("mac").get("address", "").lower() == mac)
    except libvirt.libvirtError as exc:
        raise HTTPException(409, exc.get_error_message())
    if list(nets.values()).count(nets[mac]) == 1:        # its pool address is free again
        release_ips(node_name, vm_name, nets[mac])
    return {"ok": True}


@app.delete("/api/vms/{node_name}/{vm_name}/volumes/{dev}")
def remove_volume(node_name: str, vm_name: str, dev: str):
    node, dom = lookup(node_name, vm_name)
    disks = [d for d in ET.fromstring(dom.XMLDesc(0)).findall("devices/disk") if d.get("device") == "disk"]
    targets = [d.find("target").get("dev") for d in disks]
    if dev not in targets:
        raise HTTPException(404, "This instance has no such volume.")
    if dev == targets[0]:
        raise HTTPException(409, "The root volume cannot be removed.")
    source = disks[targets.index(dev)].find("source")
    path = source.get("file") if source is not None else None
    try:
        detach_devices(dom, "disk", lambda d: d.find("target").get("dev") == dev)
        conn = connect(node)
        pool = pool_for_dir(conn, os.path.dirname(path)) if path else None
        if pool is not None and os.path.basename(path).startswith(vm_name + "-"):
            pool.refresh(0)
            conn.storageVolLookupByPath(path).delete(0)
    except libvirt.libvirtError as exc:
        raise HTTPException(409, exc.get_error_message())
    return {"ok": True}


class ExtraUser(BaseModel):
    username: str
    password: Optional[str] = None
    ssh_key: Optional[str] = None
    key_name: Optional[str] = None                 # a saved key pair, instead of a pasted key
    admin: bool = False


# ------------------------------------------------------------- key pairs ---
# SSH keys kept in the portal so a launch only has to pick one. The portal stores
# the public half; a generated private key is shown once and never saved.
KEYS_FILE = DATA_DIR / "keys.json"
KEY_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$")


class KeySpec(BaseModel):
    name: str
    public_key: Optional[str] = None               # empty = generate a new pair


def keys_for(user: dict) -> dict:
    """The key pairs a user may pick: their own, or all of them for a super administrator."""
    return {name: key for name, key in load_json(KEYS_FILE, {}).items()
            if user["role"] == "superadmin" or key["owner"] == user["user"]}


def saved_key(user: dict, name: str) -> str:
    key = keys_for(user).get(name)
    if key is None:
        raise HTTPException(400, f"Key pair '{name}' does not exist.")
    return key["public_key"]


def key_fingerprint(public_key: str) -> tuple:
    """(fingerprint, type) of a public key, or a 400 when it is not a valid one."""
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "key.pub"
        path.write_text(public_key + "\n")
        result = subprocess.run(["ssh-keygen", "-lf", str(path)], capture_output=True, text=True, timeout=10)
    parts = result.stdout.split()
    if result.returncode != 0 or len(parts) < 2:
        raise HTTPException(400, "This is not a valid SSH public key.")
    return parts[1], parts[-1].strip("()")


@app.get("/api/keys")
def list_keys(request: Request):
    return [dict(key, name=name) for name, key in sorted(keys_for(request.state.user).items())]


@app.post("/api/keys")
def add_key(body: KeySpec, request: Request):
    """Saves an uploaded public key, or generates a pair and returns its private key this one time."""
    name = body.name.strip()
    if not KEY_NAME_RE.match(name):
        raise HTTPException(400, "Key pair name: letters, digits, '-', '_' or '.', at most 40 characters.")
    private_key = None
    if (body.public_key or "").strip():
        public_key = " ".join(check_ssh_key(body.public_key).split())
        if not KEY_CHARS_RE.match(public_key):
            raise HTTPException(400, "This is not a valid SSH public key.")
    else:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "key"
            made = subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", str(path)],
                                  capture_output=True, text=True, timeout=20)
            if made.returncode != 0:
                raise HTTPException(500, "Could not generate a key pair: " + made.stderr.strip()[:200])
            private_key, public_key = path.read_text(), path.with_suffix(".pub").read_text().strip()
    fingerprint, kind = key_fingerprint(public_key)
    with _data_lock:
        keys = load_json(KEYS_FILE, {})
        if name in keys:
            raise HTTPException(409, "A key pair with this name already exists.")
        keys[name] = {"public_key": public_key, "fingerprint": fingerprint, "type": kind,
                      "owner": request.state.user["user"], "created": time.strftime("%Y-%m-%d")}
        save_json(KEYS_FILE, keys)
    return {"name": name, "fingerprint": fingerprint, "private_key": private_key}


@app.delete("/api/keys/{name}")
def delete_key(name: str, request: Request):
    """Forgets a key pair. Instances already launched with it keep working."""
    with _data_lock:
        keys = load_json(KEYS_FILE, {})
        if name not in keys_for(request.state.user):
            raise HTTPException(404, "Unknown key pair.")
        del keys[name]
        save_json(KEYS_FILE, keys)
    return {"ok": True}


# --------------------------------------------------------- startup scripts ---
# Commands an instance runs once, by itself, at the end of its first start: as root on
# Linux (bash unless the script names another interpreter), as administrator in PowerShell
# on Windows. Saved scripts can be picked at launch; "shared" ones are offered to everyone.
SCRIPTS_FILE = DATA_DIR / "scripts.json"
MAX_SCRIPT_BYTES = 64 * 1024


class ScriptSpec(BaseModel):
    name: str = ""
    family: str = "linux"
    description: str = ""
    content: str = ""
    shared: bool = False


def scripts_for(user: dict) -> dict:
    return {name: script for name, script in load_json(SCRIPTS_FILE, {}).items()
            if user["role"] == "superadmin" or script["owner"] == user["user"] or script.get("shared")}


def check_script(body: ScriptSpec) -> dict:
    content = body.content.replace("\r\n", "\n").strip() + "\n"
    if body.family not in ("linux", "windows"):
        raise HTTPException(400, "Choose Linux or Windows.")
    if not content.strip():
        raise HTTPException(400, "The script is empty.")
    if len(content.encode()) > MAX_SCRIPT_BYTES:
        raise HTTPException(400, "The script is too long (64 KB at most). Have it download larger installers instead.")
    return {"family": body.family, "description": COMMENT_RE.sub("", body.description).strip()[:160],
            "content": content, "shared": body.shared}


@app.get("/api/scripts")
def list_scripts(request: Request):
    me_name, top = request.state.user["user"], request.state.user["role"] == "superadmin"
    return [dict(script, name=name, editable=top or script["owner"] == me_name)
            for name, script in sorted(scripts_for(request.state.user).items())]


@app.post("/api/scripts")
def add_script(body: ScriptSpec, request: Request):
    name = body.name.strip()
    if not KEY_NAME_RE.match(name):
        raise HTTPException(400, "Script name: letters, digits, '-', '_' or '.', at most 40 characters.")
    script = check_script(body)
    with _data_lock:
        scripts = load_json(SCRIPTS_FILE, {})
        if name in scripts:
            raise HTTPException(409, "A script with this name already exists.")
        scripts[name] = dict(script, owner=request.state.user["user"], created=time.strftime("%Y-%m-%d"))
        save_json(SCRIPTS_FILE, scripts)
    return {"name": name}


def own_script(request: Request, scripts: dict, name: str) -> dict:
    script = scripts.get(name)
    if script is None or name not in scripts_for(request.state.user):
        raise HTTPException(404, "Unknown script.")
    if request.state.user["role"] != "superadmin" and script["owner"] != request.state.user["user"]:
        raise HTTPException(403, "Only its owner or a super administrator can change this script.")
    return script


@app.put("/api/scripts/{name}")
def update_script(name: str, body: ScriptSpec, request: Request):
    changed = check_script(body)
    with _data_lock:
        scripts = load_json(SCRIPTS_FILE, {})
        own_script(request, scripts, name).update(changed)
        save_json(SCRIPTS_FILE, scripts)
    return {"ok": True}


@app.delete("/api/scripts/{name}")
def delete_script(name: str, request: Request):
    with _data_lock:
        scripts = load_json(SCRIPTS_FILE, {})
        own_script(request, scripts, name)
        del scripts[name]
        save_json(SCRIPTS_FILE, scripts)
    return {"ok": True}


def startup_script(user: dict, family: str, names: list, inline: Optional[str]) -> str:
    """The one script an instance runs at first start: the picked saved scripts in order, then what was typed."""
    available, parts = scripts_for(user), []
    for name in dict.fromkeys(names):
        script = available.get(name)
        if script is None:
            raise HTTPException(400, f"Startup script '{name}' does not exist.")
        if script["family"] != family:
            raise HTTPException(400, f"Startup script '{name}' is for {script['family'].capitalize()}, not for this image.")
        parts.append(script["content"])
    if (inline or "").strip():
        parts.append(inline.replace("\r\n", "\n").strip() + "\n")
    if not parts:
        return ""
    # A single script keeps its own first line (it may name an interpreter); several are joined as plain commands.
    combined = parts[0] if len(parts) == 1 else "\n".join(p if i == 0 else re.sub(r"\A#!.*\n", "", p) for i, p in enumerate(parts))
    if len(combined.encode()) > MAX_SCRIPT_BYTES:
        raise HTTPException(400, "The startup scripts together are too long (64 KB at most).")
    return combined


@app.get("/api/vms/{node_name}/{vm_name}/startup-log")
def startup_log(node_name: str, vm_name: str):
    """What the startup script printed inside the instance (read through the guest agent)."""
    _node, dom = lookup(node_name, vm_name)
    family = vm_family(dom)
    if family == "windows":
        script = ("$f = 'C:\\ProgramData\\kvm-portal\\startup.log'; if (Test-Path $f) { Get-Content $f -Tail 400 | Out-String } "
                  "elseif (Test-Path 'C:\\ProgramData\\kvm-portal\\startup.ps1') { 'The startup script is still running.' } "
                  "else { 'This instance was launched without a startup script.' }")
    else:
        script = ("f=/var/log/kvm-portal-startup.log; if [ -f $f ]; then tail -n 400 $f; "
                  "elif [ -f /var/lib/kvm-portal/startup.sh ]; then echo 'The startup script has not finished yet (or has not started).'; "
                  "else echo 'This instance was launched without a startup script.'; fi")
    return {"log": guest_script(dom, family, script, wait=30)}


class VMCreate(BaseModel):
    node: str
    name: str
    image: str
    vcpus: int = 2
    memory_mb: int = 2048
    disk_gb: int = 20
    data_disks: List[int] = []
    networks: List[NetSpec] = []
    gpus: List[str] = []
    ssh_key: Optional[str] = None
    firewall: Optional[List[FwRule]] = None        # None = no firewall, [] = block all inbound
    firewall_groups: List[str] = []                # reusable rule sets applied in addition
    tenant: Optional[str] = None                   # owner of the instance (default: the user's only tenant)
    key_name: Optional[str] = None                 # saved key pair for the login account, instead of ssh_key
    storage: Optional[str] = None                  # storage of the node that holds the disks (default: "default")
    remove_setup_discs: bool = True                # Windows: take the installer discs out once setup has finished (one restart)
    scripts: List[str] = []                        # saved startup scripts to run at first start, in this order
    startup_script: Optional[str] = None           # further commands typed on the launch form
    extra_user: Optional[ExtraUser] = None
    extra_users: List[ExtraUser] = []
    ssh_password_login: bool = False
    directory: Optional[str] = None                # Windows: join this Active Directory domain; its users sign in, no local users are made


GUEST_USER_RE = re.compile(r"^[a-z][a-z0-9_-]{0,30}$")
GUEST_PASSWORD_RE = re.compile(r"^[\x21-\x7e]{8,64}$")
RESERVED_USERS = {"root", "labadmin", "administrator", "admin", "guest"}
jobs: dict = {}


def check_ssh_key(key: Optional[str]) -> str:
    key = (key or "").strip()
    if key and (re.search(r"[\x00-\x1f\x7f]", key) or not key.startswith(("ssh-", "ecdsa-", "sk-"))):
        raise HTTPException(400, "SSH key must be a single public key line (ssh-ed25519 ..., ssh-rsa ...).")
    return key


def remove_setup_media(node: dict, dom, restart: bool) -> str:
    """Takes the installer, driver and answer-file discs out of an instance, so only its own drives remain.
    The discs leave the saved definition at once; a running instance still shows empty drives until it has
    been stopped and started, which 'restart' does. A Linux instance's cloud-init disc is left alone."""
    name, config = dom.name(), libvirt.VIR_DOMAIN_AFFECT_CONFIG
    removed, files = 0, []
    for disk in ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)).findall("devices/disk"):
        source = disk.find("source")
        path = source.get("file") if source is not None else None
        if disk.get("device") != "cdrom" or (path or "").endswith("-seed.iso"):
            continue
        dom.detachDeviceFlags(ET.tostring(disk, encoding="unicode"), config)
        removed += 1
        if path:
            files.append(path)
    if not removed:
        return "There are no setup discs to remove."
    note = "They disappear inside the instance the next time it is stopped and started."
    if dom.isActive():
        for disk in ET.fromstring(dom.XMLDesc(0)).findall("devices/disk"):      # eject the media from the running instance
            target, source = disk.find("target"), disk.find("source")
            if disk.get("device") == "cdrom" and source is not None and not (source.get("file") or "").endswith("-seed.iso"):
                try:
                    dom.updateDeviceFlags(f"<disk type='file' device='cdrom'><driver name='qemu' type='raw'/>"
                                          f"<target dev='{target.get('dev')}' bus='{target.get('bus')}'/><readonly/></disk>",
                                          libvirt.VIR_DOMAIN_AFFECT_LIVE | libvirt.VIR_DOMAIN_DEVICE_MODIFY_FORCE)
                except libvirt.libvirtError:
                    pass
        if restart:
            if stop_and_wait(dom, 300):
                dom.create()
                note = "The instance was restarted once, so the empty drives are gone."
            else:
                note = "The instance did not shut down by itself; stop and start it to make the empty drives disappear."
    else:
        note = "They are gone at the next start."
    in_use = {s.get("file") for s in ET.fromstring(dom.XMLDesc(0)).findall("devices/disk/source")}
    for path in files:                     # the answer-file disc holds the first password: delete it once nothing uses it
        if os.path.basename(path).startswith(name + "-") and path.endswith("-unattend.iso") and path not in in_use:
            node_run(node, ["sudo", "rm", "-f", path])
    return f"{removed} setup disc{'s' if removed != 1 else ''} removed. {note}"


def finish_setup(job: dict, node: dict):
    """After a Windows launch: waits until Windows has finished setting itself up (and the startup script
    has run), then removes the setup discs. Runs in the background; the job is already shown as done."""
    deadline = time.time() + 3 * 3600
    while time.time() < deadline:
        time.sleep(30)
        try:
            dom = connect(node).lookupByName(job["name"])
            if not dom.isActive():
                continue
            if guest_script(dom, "windows", "if (Test-Path C:\\firstlogon-done.txt) { 'done' } else { 'wait' }", wait=20).strip().endswith("done"):
                if job.get("directory"):           # what the join step noted inside the instance; the restart below completes a join
                    noted = guest_script(dom, "windows", "Get-Content C:\\ProgramData\\kvm-portal\\ad-join.log -ErrorAction SilentlyContinue | Out-String", wait=20)
                    result = next((line.split("RESULT ", 1)[1].strip() for line in reversed(noted.splitlines()) if "RESULT " in line), "failed: the join step left no result")
                    joined = result.startswith("joined")
                    job["log"].append(f"Active Directory: joined {job['directory']}; its users can sign in after the restart." if joined
                                      else f"Active Directory: joining {job['directory']} {result}")
                    for line in noted.splitlines():
                        if "WARNING" in line:
                            job["log"].append("Active Directory: " + line.split("WARNING", 1)[1].strip())
                    set_vm_meta(dom, directory_state="joined" if joined else "failed")
                    record(job.get("by") or "", "join Active Directory domain " + job["directory"], f"{job['name']} @ {node['name']}", joined)
                job["log"].append("Windows finished its setup. " + remove_setup_media(node, dom, restart=True))
                return
        except libvirt.libvirtError:
            return                         # the instance was terminated meanwhile
        except HTTPException:
            pass                           # the guest agent is not up yet


class MediaRemoval(BaseModel):
    restart: bool = False


@app.post("/api/vms/{node_name}/{vm_name}/media")
def eject_media(node_name: str, vm_name: str, body: MediaRemoval):
    node, dom = lookup(node_name, vm_name)
    try:
        return {"ok": True, "result": remove_setup_media(node, dom, body.restart)}
    except libvirt.libvirtError as exc:
        raise HTTPException(409, exc.get_error_message())


# -------------------------------------------------------------- migration ---
# Moving an instance to another node. The nodes share no storage, so the instance is shut down, its disks
# are copied (as self-contained files, no longer depending on a base image), it is defined on the target
# with the same identity, checked, and only then removed from the source. Nothing is deleted before the copy is proven.
def node_shell(node: dict, command: str) -> list:
    """argv that runs a shell command as root on a node, from the controller."""
    argv = ["sudo", "sh", "-c", command]
    return ["ssh", *SSH_OPTS, f"{node['user']}@{node['host']}", shlex.join(argv)] if node.get("host") else argv


def copy_between(source: dict, source_path: str, target: dict, target_path: str):
    """Streams one file from a node to another through the controller."""
    reader = subprocess.Popen(node_shell(source, f"cat {shlex.quote(source_path)}"), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    writer = subprocess.Popen(node_shell(target, f"cat > {shlex.quote(target_path)}"), stdin=reader.stdout, stderr=subprocess.PIPE)
    reader.stdout.close()
    problem = writer.communicate()[1].decode(errors="replace").strip()
    if reader.wait() != 0 or writer.returncode != 0:
        raise RuntimeError(f"Copying {os.path.basename(source_path)} failed. {problem[-200:]}")


def migrate_vm(job: dict, source: dict, target: dict, vm_name: str, target_dir: str, start_after: bool):
    acting_user.set(job.get("by") or "")
    log = job["log"].append
    made, temporary = [], []                    # files created on the target / on the source, for clean-up
    src, dst = connect(source), connect(target)
    defined, was_running = False, False
    try:
        dom = src.lookupByName(vm_name)
        was_running = bool(dom.isActive())
        if was_running:
            log("Shutting the instance down ...")
            if not stop_and_wait(dom, 300):
                raise RuntimeError("The instance did not shut down by itself. Stop it (or force it off) and try again.")
        root = ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE | libvirt.VIR_DOMAIN_XML_SECURE))
        log("Preparing the firewall on the target node ...")
        for name in sorted({ref.get("filter") for ref in root.findall("devices/interface/filterref")}):     # once per filter, however many interfaces use it
            xml = src.nwfilterLookupByName(name).XMLDesc(0)
            for group in filter_groups(xml):
                define_group(dst, group, group_rules(load_json(GROUPS_FILE, {}).get(group) or {"outbound_set": True}))
            known = filter_uuid(dst, name)             # a filter of that name already on the target is replaced, keeping its identity there
            dst.nwfilterDefineXML(re.sub(r"<uuid>.*?</uuid>", f"<uuid>{known}</uuid>" if known else "", xml))
        node_run(target, ["sudo", "mkdir", "-p", target_dir])
        for disk in root.findall("devices/disk"):
            source_el = disk.find("source")
            path = source_el.get("file") if source_el is not None else None
            if not path:
                continue
            base = os.path.basename(path)
            own = base.startswith(vm_name + ".") or base.startswith(vm_name + "-")
            if disk.get("device") == "cdrom" and not own:      # a shared installer or driver disc: keep it if the target has the same file
                if node_run(target, ["sudo", "test", "-e", path]).returncode != 0:
                    log(f"The disc {base} is not on {target['name']}: its drive arrives empty.")
                    disk.remove(source_el)
                continue
            new_path = f"{target_dir}/{base}"
            if node_run(target, ["sudo", "test", "-e", new_path]).returncode == 0:
                raise RuntimeError(f"A file named {base} already exists in {target_dir} on {target['name']}.")
            if disk.get("device") == "disk":
                log(f"Copying disk {base} ...")
                flat = f"{path}.moving"
                temporary.append(flat)
                packed = node_run(source, ["sudo", "qemu-img", "convert", "-O", "qcow2", path, flat], timeout=6 * 3600)
                if packed.returncode != 0:
                    raise RuntimeError("Preparing the disk failed: " + packed.stderr.strip()[-200:])
                made.append(new_path)
                copy_between(source, flat, target, new_path)
                node_run(source, ["sudo", "rm", "-f", flat])
                driver = disk.find("driver")
                if driver is not None:
                    driver.set("type", "qcow2")
                for stale in disk.findall("backingStore"):
                    disk.remove(stale)
            else:
                log(f"Copying disc {base} ...")
                made.append(new_path)
                copy_between(source, path, target, new_path)
            source_el.set("file", new_path)
            same = node_run(source, ["sudo", "qemu-img", "info", "--output=json", path]).stdout, node_run(target, ["sudo", "qemu-img", "info", "--output=json", new_path]).stdout
            if disk.get("device") == "disk" and json.loads(same[0] or "{}").get("virtual-size") != json.loads(same[1] or "{}").get("virtual-size"):
                raise RuntimeError(f"The copy of {base} does not match the original.")
        nvram = root.find("os/nvram")
        if nvram is not None and nvram.text:
            log("Copying the firmware settings ...")
            made.append(nvram.text)
            node_run(target, ["sudo", "mkdir", "-p", os.path.dirname(nvram.text)])
            copy_between(source, nvram.text, target, nvram.text)
        log(f"Registering the instance on {target['name']} ...")
        moved = dst.defineXML(ET.tostring(root, encoding="unicode"))
        defined = True
        moved.setAutostart(dom.autostart())
        secret = node_run(source, ["cat", f"vm-secrets/{vm_name}.txt"])
        if secret.returncode == 0:
            node_run(target, ["sh", "-c", f"mkdir -p ~/vm-secrets && chmod 700 ~/vm-secrets && umask 077 && cat > ~/vm-secrets/{vm_name}.txt"], input_text=secret.stdout)
        log(f"Removing the instance from {source['name']} ...")
        old_files = instance_files(src, dom)               # what was copied: the originals go once the instance is registered on the target
        dom.undefineFlags(libvirt.VIR_DOMAIN_UNDEFINE_MANAGED_SAVE | libvirt.VIR_DOMAIN_UNDEFINE_SNAPSHOTS_METADATA | libvirt.VIR_DOMAIN_UNDEFINE_NVRAM)
        for path in old_files:
            node_run(source, ["sudo", "rm", "-f", path])
        undefine_filter(src, vm_name)
        node_run(source, ["rm", "-f", f"vm-secrets/{vm_name}.txt"])
        with _data_lock:                                   # addresses it holds from IP pools now belong to it on the new node
            pools = load_json(POOLS_FILE, {})
            for pool in pools.values():
                for holder in pool.get("allocations", {}).values():
                    if holder.get("vm") == vm_name and holder.get("node") == source["name"]:
                        holder["node"] = target["name"]
            save_json(POOLS_FILE, pools)
        if was_running and start_after:
            log("Starting the instance on its new node ...")
            moved.create()
        log(f"'{vm_name}' now lives on {target['name']}" + (" and is running." if was_running and start_after else "; it is stopped."))
        job["status"] = "done"
    except Exception as exc:                               # anything wrong: leave the instance where it was
        detail = exc.get_error_message() if isinstance(exc, libvirt.libvirtError) else str(getattr(exc, "detail", exc))
        log("The move failed: " + detail)
        if not defined:
            for path in made:
                node_run(target, ["sudo", "rm", "-f", path])
            restarted = False
            try:                                           # it had been shut down for the move: bring it back up where it is
                still = src.lookupByName(vm_name)
                if was_running and not still.isActive():
                    still.create()
                    restarted = True
            except libvirt.libvirtError:
                pass
            log(f"Nothing was changed: '{vm_name}' is still on {source['name']}" + (" and has been started again." if restarted else "."))
        else:
            log(f"'{vm_name}' is registered on {target['name']}, but cleaning up {source['name']} did not finish. Check both nodes.")
        for path in temporary:
            node_run(source, ["sudo", "rm", "-f", path])
        job["status"] = "failed"
    job["finished"] = time.time()


class Migration(BaseModel):
    target: str
    storage: Optional[str] = None
    start: bool = True                 # start it again on the new node if it was running


@app.post("/api/vms/{node_name}/{vm_name}/migrate")
def migrate(node_name: str, vm_name: str, body: Migration, request: Request):
    source, dom = lookup(node_name, vm_name)
    target = get_node(body.target)
    if target["name"] == source["name"]:
        raise HTTPException(400, "Choose a different node.")
    if not allowed(request.state.user["regions"], node_region(target["name"])):
        raise HTTPException(403, "The target node is outside the regions you have access to.")
    try:
        dst = connect(target)
    except libvirt.libvirtError:
        raise HTTPException(502, f"{target['name']} cannot be reached.")
    root = ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
    if root.find("devices/hostdev") is not None:
        raise HTTPException(409, "This instance has a GPU of this node attached. Detach it before moving the instance.")
    if root.find("devices/disk/shareable") is not None:
        raise HTTPException(409, "This instance has a disk that is shared with other instances. Detach the shared disk before moving the instance.")
    if root.find("devices/tpm") is not None:
        raise HTTPException(409, "Instances with a virtual TPM (Windows 11) cannot be moved yet: the TPM's contents would be lost.")
    try:
        dst.lookupByName(vm_name)
        raise HTTPException(409, f"An instance named '{vm_name}' already exists on {target['name']}.")
    except libvirt.libvirtError:
        pass
    check_capacity(target, dom.info()[3], dom.info()[1] // 1024)       # the target must have room: the instance is started there
    there = {net.name() for net in dst.listAllNetworks()}
    missing = sorted({s.get("network") for s in root.findall("devices/interface/source") if s.get("network")} - there)
    if missing:
        raise HTTPException(409, f"{target['name']} has no network named " + ", ".join(missing) + ". Add it there first (Networks page).")
    if any(j["name"] == vm_name and j["status"] == "running" for j in jobs.values()):
        raise HTTPException(409, f"'{vm_name}' is busy with another task.")
    target_dir = new_files_path(target, body.storage)
    need = sum(dom.blockInfo(d.find("target").get("dev"))[2] for d in root.findall("devices/disk") if d.get("device") == "disk" and d.find("source") is not None)
    space = next((s["free_gb"] for s in node_storage(target, dst) if s["path"] == target_dir), None)
    if space is not None and need / 1024 ** 3 > space - 2:
        raise HTTPException(409, f"Not enough room on {target['name']}: about {need / 1024 ** 3:.0f} GB needed, {space} GB free.")
    job = {"id": uuid.uuid4().hex[:12], "name": vm_name, "node": target["name"], "image": f"move from {source['name']}", "by": acting_user.get(),
           "tenant": vm_tenant(dom), "status": "running", "log": [], "started": time.time(), "finished": None}
    jobs[job["id"]] = job
    threading.Thread(target=migrate_vm, args=(job, source, target, vm_name, target_dir, body.start), daemon=True).start()
    return job


def run_job(job: dict, node: dict, args: list, secrets_env: dict, firewall: bool):
    """Feed provision-vm.sh to bash on the target node and collect its output.

    Secrets travel on stdin in front of the script, never on a command line."""
    acting_user.set(job.get("by") or "")           # this runs in its own thread: carry over who asked for it
    if node.get("host"):
        argv = ["ssh", *SSH_OPTS, f"{node['user']}@{node['host']}", "bash -s -- " + shlex.join(args)]
    else:
        argv = ["bash", "-s", "--", *args]
    preamble = "".join(f"export {key}={shlex.quote(value)}\n" for key, value in secrets_env.items())
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                cwd=str(Path.home()))
        proc.stdin.write(preamble.encode() + PROVISION_SCRIPT.read_bytes())
        proc.stdin.close()
        for raw in proc.stdout:
            job["log"].append(raw.decode(errors="replace").rstrip())
            del job["log"][:-200]
        succeeded = proc.wait() == 0
        if succeeded:                              # note the owner, the creator and the time on the instance itself
            set_vm_meta(connect(node).lookupByName(job["name"]), tenant=job.get("tenant") or DEFAULT_TENANT, **stamp(job.get("by")),
                        **({"directory": job["directory"], "directory_state": "joining"} if job.get("directory") else {}))
        job["status"] = "done" if succeeded else "failed"
        if succeeded and job.get("cleanup"):
            threading.Thread(target=finish_setup, args=(job, node), daemon=True).start()
    except Exception as exc:                                   # report any launch failure in the job
        job["log"].append(str(exc))
        job["status"] = "failed"
    if job["status"] == "failed":
        try:
            connect(node).lookupByName(job["name"])            # VM exists after all: keep its filter and addresses
        except libvirt.libvirtError:
            release_ips(node["name"], job["name"])
            if firewall:
                undefine_filter(connect(node), job["name"])
    job["finished"] = time.time()


@app.post("/api/vms")
def create_vm(body: VMCreate, request: Request):
    with launch_lock:                  # so two launches at once cannot both fit into the last of a quota
        return launch(body, request)


def launch(body: VMCreate, request: Request):
    user = request.state.user
    node = get_node(body.node)
    if not allowed(user["regions"], node_region(body.node)):
        raise HTTPException(403, "This node is outside the regions you have access to.")
    known_tenants = [t["name"] for t in load_tenants()]
    mine = [t for t in known_tenants if allowed(user["tenants"], t)]
    tenant = body.tenant or (mine[0] if len(mine) == 1 else DEFAULT_TENANT)
    if tenant not in known_tenants or not allowed(user["tenants"], tenant):
        raise HTTPException(403, "Choose a tenant you have access to.")
    custom = None
    if body.image.startswith("custom:"):
        custom = next((i for i in custom_images(node, fresh=True) if i["id"] == body.image and image_visible(user, i)), None)
        if custom is None:
            raise HTTPException(400, f"That image does not exist on {body.node}.")
    image = next((i for i in (BASES if custom else IMAGES) if i["id"] == (custom["base"] if custom else body.image)), None)
    if image is None:
        raise HTTPException(400, "Unknown image.")
    if custom:
        image = dict(image, label=custom["label"], min_disk_gb=custom["min_disk_gb"])
    from_iso = bool(custom) and custom["kind"] == "iso"
    if from_iso and (body.extra_user or body.extra_users or body.key_name or body.ssh_key):
        raise HTTPException(400, "Users and keys cannot be set up when installing from an ISO: you create them in the installer.")
    disk_dir = new_files_path(node, body.storage)
    first_start = startup_script(user, image["family"], body.scripts, body.startup_script)
    if from_iso and first_start:
        raise HTTPException(400, "A startup script cannot run when installing from an ISO.")
    if not NAME_RE.match(body.name):
        raise HTTPException(400, "Name: lowercase letters, digits and '-', at most 30 characters.")
    if not (1 <= body.vcpus <= 64 and 512 <= body.memory_mb <= 262144 and 5 <= body.disk_gb <= 2000):
        raise HTTPException(400, "CPU, memory or disk size out of range.")
    if body.memory_mb < image["min_memory_mb"] or body.disk_gb < image["min_disk_gb"]:
        raise HTTPException(400, f"{image['label']} needs at least {image['min_memory_mb']} MB memory "
                                 f"and a {image['min_disk_gb']} GB disk.")
    if len(body.data_disks) > 4 or any(not 1 <= size <= 2000 for size in body.data_disks):
        raise HTTPException(400, "Up to 4 data disks of 1-2000 GB.")
    reserve = {"instances": 1, "vcpus": body.vcpus, "memory_gb": round(body.memory_mb / 1024, 1),
               "disk_gb": body.disk_gb + sum(body.data_disks)}
    check_quota(tenant, reserve)
    check_capacity(node, body.vcpus, body.memory_mb)
    ssh_key = saved_key(user, body.key_name) if body.key_name else check_ssh_key(body.ssh_key)
    secrets_env, user_args = {}, []
    guests = ([body.extra_user] if body.extra_user is not None else []) + body.extra_users
    if len(guests) > 10:
        raise HTTPException(400, "At most 10 additional users.")
    if len({g.username for g in guests}) != len(guests):
        raise HTTPException(400, "Each additional user needs a different name.")
    directory = None
    if body.directory:
        if not can(user, "directories.join"):
            raise HTTPException(403, "Your role does not allow joining instances to an Active Directory domain.")
        directory = load_directories().get(body.directory)
        if directory is None:
            raise HTTPException(400, f"The Active Directory domain '{body.directory}' is not set up in the portal.")
        if image["family"] != "windows" or from_iso:
            raise HTTPException(400, "Only Windows instances that the portal sets up can join an Active Directory domain.")
        if guests:
            raise HTTPException(400, "This instance signs in through Active Directory, so it gets no additional local users. "
                                     "Remove them, or choose local accounts.")
        if len(body.name) > 15:
            raise HTTPException(400, "The name becomes the computer name in the domain, which allows at most 15 characters.")
        secrets_env["AD_JOIN_B64"] = base64.b64encode(json.dumps({
            "domain": directory["domain"], "dns": directory["dns"], "user": directory["join_user"], "password": directory["join_password"],
            "ou": directory.get("ou", ""), "login_groups": directory.get("login_groups", []),
            "admin_groups": directory.get("admin_groups", [])}).encode()).decode()
    for number, guest in enumerate(guests, 1):
        who = f"Additional user '{guest.username}'"
        user_key = saved_key(user, guest.key_name) if guest.key_name else check_ssh_key(guest.ssh_key)
        if not GUEST_USER_RE.match(guest.username) or guest.username in RESERVED_USERS:
            raise HTTPException(400, "Additional user name: start with a letter, then lowercase letters, digits, "
                                     "'-' or '_'; reserved names such as root or admin are not allowed.")
        if guest.password and not GUEST_PASSWORD_RE.match(guest.password):
            raise HTTPException(400, f"{who}: the password must be 8-64 characters, no spaces.")
        if image["family"] == "windows" and not guest.password:
            raise HTTPException(400, f"{who}: a Windows user needs a password.")
        if image["family"] == "windows":
            check_windows_password(guest.password, guest.username)
        if not guest.password and not user_key:
            raise HTTPException(400, f"{who}: give a password, a key, or both.")
        user_args += ["--user", guest.username] + (["--user-admin"] if guest.admin else [])
        if user_key and image["family"] == "linux":
            user_args += ["--user-key", user_key]
        if guest.password:
            secrets_env[f"EXTRA_USER_PASSWORD_{number}"] = guest.password
    if body.ssh_password_login and image["family"] == "linux":
        user_args.append("--ssh-password-login")
    if first_start:                                # travels with the passwords, never on a command line
        secrets_env["STARTUP_SCRIPT_B64"] = base64.b64encode(first_start.encode()).decode()
    if body.firewall is not None:
        check_rules(body.firewall)
    if len(body.firewall_groups) > 1:
        raise HTTPException(400, "Choose one firewall group.")
    try:
        connect(node).lookupByName(body.name)
        raise HTTPException(409, f"A VM named '{body.name}' already exists on {body.node}.")
    except libvirt.libvirtError:
        pass
    if any(j["name"] == body.name and j["node"] == body.node and j["status"] == "running" for j in jobs.values()):
        raise HTTPException(409, f"'{body.name}' is already being created.")

    args = ["--name", body.name, "--image", image["id"], "--vcpus", str(body.vcpus),
            "--memory", str(body.memory_mb), "--disk", str(body.disk_gb)]
    if custom:
        args += ["--iso" if from_iso else "--from-image", custom["path"]]
    if image_dir(node) != IMAGE_DIR:                   # the node keeps downloaded images and installers on another storage
        args += ["--image-dir", image_dir(node)]
    if disk_dir != image_dir(node):
        args += ["--disk-dir", disk_dir]
    if body.data_disks:
        args += ["--data", ",".join(str(size) for size in body.data_disks)]
    if len(body.networks) > 8:
        raise HTTPException(400, "At most 8 network interfaces.")
    nets = body.networks or [NetSpec(network="default")]
    for net in nets:
        if not NET_RE.match(net.network) or (net.ip and not net.auto and not CIDR_RE.match(net.ip)):
            raise HTTPException(400, "Invalid network or IP address (use the form 10.10.10.21/24).")
    if body.gpus:
        available = {gpu["address"]: gpu for gpu in node_gpus(node, connect(node))}
        for address in dict.fromkeys(body.gpus):
            gpu = available.get(address) if PCI_RE.match(address) else None
            if gpu is None:
                raise HTTPException(400, f"GPU {address} does not exist on {body.node}.")
            if gpu["used_by"]:
                raise HTTPException(409, f"{gpu['name']} ({address}) is already assigned to '{gpu['used_by']}'.")
            if not gpu["ready"]:
                raise HTTPException(409, f"GPU passthrough is not enabled on {body.node} (IOMMU is off).")
            args += ["--gpu", address]
    if ssh_key and image["family"] == "linux":
        args += ["--ssh-key", ssh_key]
    args += user_args
    for group in body.firewall_groups:
        if group not in load_json(GROUPS_FILE, {}):
            raise HTTPException(400, f"Unknown firewall group '{group}'.")

    # Addresses: take them from the IP pools where asked, and reserve the manual ones.
    # The pool's gateway becomes the default route only for instances without a NAT interface.
    dhcp_nets = {n["name"] for n in list_networks(body.node) if n["dhcp"]}
    route_set = any(net.network in dhcp_nets for net in nets)
    seen = observed_addresses()
    try:
        for net in nets:
            if not (net.auto or net.ip):
                args += ["--net", net.network]
                continue
            claim = claim_ip(net.network, body.node, body.name, None if net.auto else net.ip, seen)
            spec = claim["ip"]
            if claim["gateway"] and not route_set:
                spec += "@" + claim["gateway"] + ("@" + claim["dns"] if claim["dns"] else "")
                route_set = True
            args += ["--net", f"{net.network}={spec}"]
        if body.firewall is not None or body.firewall_groups:
            define_filter(connect(node), body.name, body.firewall or [], body.firewall_groups)
            args += ["--filter", filter_name(body.name)]
    except HTTPException:
        release_ips(body.node, body.name)
        raise
    except libvirt.libvirtError as exc:
        release_ips(body.node, body.name)
        raise HTTPException(502, "Could not create the firewall: " + exc.get_error_message())
    has_firewall_filter = body.firewall is not None or bool(body.firewall_groups)

    job = {"id": uuid.uuid4().hex[:12], "name": body.name, "node": body.node, "image": image["label"], "tenant": tenant, "reserve": reserve, "by": user["user"],
           # the answer-file disc of a directory launch carries the join account's password: it is always removed
           "cleanup": (body.remove_setup_discs or bool(directory)) and image["family"] == "windows" and not from_iso,
           "directory": directory["domain"] if directory else None,
           "status": "running", "log": [], "started": time.time(), "finished": None}
    jobs[job["id"]] = job
    threading.Thread(target=run_job, args=(job, node, args, secrets_env, has_firewall_filter),
                     daemon=True).start()
    return job


@app.get("/api/jobs")
def list_jobs(request: Request):
    user = request.state.user
    cutoff = time.time() - 3600
    for job_id in [k for k, j in jobs.items() if j["finished"] and j["finished"] < cutoff]:
        del jobs[job_id]
    if any(j["status"] == "running" or (j["finished"] and time.time() - j["finished"] < 20) for j in jobs.values()):
        forget_seen()                      # while something is being created or moved, every look is fresh
    return sorted((j for j in jobs.values() if visible(user, node_region(j["node"]), j.get("tenant"))),
                  key=lambda j: -j["started"])


@app.delete("/api/jobs/{job_id}")
def dismiss_job(job_id: str, request: Request):
    job = jobs.get(job_id)
    if job and job["status"] != "running" and visible(request.state.user, node_region(job["node"]), job.get("tenant")):
        jobs.pop(job_id, None)
    return {"ok": True}


# ------------------------------------------------- nodes, networks, images ---
def _version(number: int) -> str:
    return f"{number // 1000000}.{number // 1000 % 1000}.{number % 1000}"


@app.get("/api/nodes")
def list_nodes(request: Request):
    """Nodes of the user's regions. Capacity and addresses are shown only to those who manage the infrastructure."""
    user = request.state.user
    nodes = [n for n in all_nodes() if allowed(user["regions"], n["region"])] if "kvm" in user["services"] else []
    if can(user, "infra.manage"):
        return nodes
    return [{"name": n["name"], "region": n["region"], "online": n["online"], "local": n["local"],
             "gpus": n.get("gpus", []) if can(user, "instances.create") else []} for n in nodes]


def all_nodes() -> list:
    at, kept = _seen["nodes"]
    if kept is None or time.time() - at > CACHE_SECONDS:
        kept = query_nodes()
        _seen["nodes"] = (time.time(), kept)
    return copy.deepcopy(kept)


def query_nodes() -> list:
    out = []
    for node in load_nodes():
        info = {"name": node["name"], "host": node.get("host") or "this server", "local": not node.get("host"),
                "region": node.get("region") or DEFAULT_REGION, "online": False,
                "created": node.get("created"), "created_by": node.get("created_by")}
        try:
            conn = connect(node)
            arch, mem_mb, cpus = conn.getInfo()[:3]
            mem = conn.getMemoryStats(libvirt.VIR_NODE_MEMORY_STATS_ALL_CELLS, 0)
            free_mb = (mem.get("free", 0) + mem.get("buffers", 0) + mem.get("cached", 0)) // 1024
            doms = conn.listAllDomains()
            running = [d for d in doms if d.isActive()]
            info.update(online=True, cpus=cpus, cpu_arch=arch, mem_total_mb=mem_mb, mem_free_mb=free_mb,
                        vms_total=len(doms), vms_running=len(running),
                        vcpus_allocated=sum(d.info()[3] for d in running),
                        mem_allocated_mb=sum(d.info()[1] for d in running) // 1024,
                        hypervisor=f"QEMU/KVM, libvirt {_version(conn.getLibVersion())}",
                        gpus=node_gpus(node, conn))
            try:
                pool = conn.storagePoolLookupByName("default")
                pool.refresh(0)
                _state, capacity, _alloc, available = pool.info()
                info.update(disk_total_gb=round(capacity / 1024 ** 3), disk_free_gb=round(available / 1024 ** 3))
            except libvirt.libvirtError:
                pass
            try:
                info["storage"] = node_storage(node, conn)
            except libvirt.libvirtError:
                info["storage"] = []
        except libvirt.libvirtError as exc:
            info["error"] = exc.get_error_message()
        out.append(info)
    return out


class RegionPlace(BaseModel):
    description: str = ""
    place: str = ""                 # where the region is, in words: "Mumbai, India"
    lat: Optional[float] = None     # where it is drawn on the region map; both or neither
    lon: Optional[float] = None


class RegionSpec(RegionPlace):
    name: str


def region_place(body: RegionPlace) -> dict:
    """Description and location of a region, checked: a location is a latitude and a longitude, or nothing."""
    if (body.lat is None) != (body.lon is None):
        raise HTTPException(400, "Give both the latitude and the longitude, or neither.")
    if body.lat is not None and not (-90 <= body.lat <= 90 and -180 <= body.lon <= 180):
        raise HTTPException(400, "Latitude is between -90 and 90, longitude between -180 and 180.")
    out = {"description": body.description.strip()[:120], "place": body.place.strip()[:80]}
    if body.lat is not None:
        out.update(lat=round(body.lat, 4), lon=round(body.lon, 4))
    return out


class NodeRegion(BaseModel):
    region: str


@app.get("/api/regions")
def list_regions(request: Request):
    nodes = load_nodes()
    return [dict(region, nodes=[n["name"] for n in nodes if (n.get("region") or DEFAULT_REGION) == region["name"]])
            for region in load_regions() if allowed(request.state.user["regions"], region["name"])]


@app.post("/api/regions")
def add_region(body: RegionSpec):
    if not NAME_RE.match(body.name):
        raise HTTPException(400, "Region name: lowercase letters, digits and '-', at most 30 characters.")
    regions = load_regions()
    if any(r["name"] == body.name for r in regions):
        raise HTTPException(409, "A region with this name already exists.")
    regions.append({"name": body.name, **region_place(body), **stamp()})
    save_json(REGIONS_FILE, regions)
    return {"ok": True}


@app.put("/api/regions/{name}")
def change_region(name: str, body: RegionPlace):
    """Description and location of a region; its name and nodes stay."""
    regions = load_regions()
    region = next((r for r in regions if r["name"] == name), None)
    if region is None:
        raise HTTPException(404, "Unknown region.")
    region.pop("lat", None), region.pop("lon", None)
    region.update(region_place(body))
    save_json(REGIONS_FILE, regions)
    return {"ok": True}


@app.delete("/api/regions/{name}")
def delete_region(name: str):
    if name == DEFAULT_REGION:
        raise HTTPException(400, "The default region cannot be deleted.")
    if any((n.get("region") or DEFAULT_REGION) == name for n in load_nodes()):
        raise HTTPException(409, "Move this region's nodes to another region first.")
    save_json(REGIONS_FILE, [r for r in load_regions() if r["name"] != name])
    with _data_lock:
        pools = load_json(POOLS_FILE, {})
        save_json(POOLS_FILE, {key: pool for key, pool in pools.items() if not key.startswith(name + "/")})
    return {"ok": True}


@app.put("/api/nodes/{name}/region")
def set_node_region(name: str, body: NodeRegion):
    get_node(name)
    if body.region not in [r["name"] for r in load_regions()]:
        raise HTTPException(400, "Unknown region.")
    nodes = load_nodes()
    for node in nodes:
        if node["name"] == name:
            node["region"] = body.region
    save_json(NODES_FILE, nodes)        # replaced in one step, so a reader never sees a half-written file
    return {"ok": True}


class NodeStorage(BaseModel):
    name: str
    path: str                              # where the disk is mounted on the node, for example /storage/pool1
    disk_path: Optional[str] = None        # folder for instance disks (default: <path>/VMs)
    image_path: Optional[str] = None       # folder for images and installer discs (default: <path>/ISO)


class NodeCreate(BaseModel):
    name: str
    host: str
    user: str = "kvmadmin"
    region: str = DEFAULT_REGION
    password: Optional[str] = None     # used once to install the portal's key on the node; never stored
    default_tenant: Optional[str] = None           # tenant for the instances already on the node that have none noted
    tenants: Dict[str, str] = {}                   # ... and for single instances: {instance name: tenant}
    use_default: bool = True                       # use the standard folder /var/lib/libvirt/images as a storage
    storages: List[NodeStorage] = []               # the node's own storage disks
    default_storage: Optional[str] = None          # where new instances go when nothing else is chosen
    image_storage: Optional[str] = None            # where downloaded images and installer discs are kept


def setup_node_storage(node: dict, conn, body: NodeCreate):
    """Sets up the storages chosen when a node is added, and notes on the node which one new instances use and which
    one holds downloaded images. Everything is checked first; folders and storages are created only when all is right."""
    known = {pool.name(): path for pool, path in dir_pools(conn)}
    names = [s.name.strip() for s in body.storages]
    if not body.use_default and not names:
        raise HTTPException(400, "Choose at least one storage: the standard folder or one of the server's own disks.")
    if len(set(names)) != len(names) or "default" in names:
        raise HTTPException(400, "Give each storage its own name; 'default' is the name of the standard folder.")
    plans = []
    for spec, name in zip(body.storages, names):
        base = spec.path.strip().rstrip("/")
        disks = (spec.disk_path or "").strip().rstrip("/") or base + "/" + DISK_FOLDER
        images = (spec.image_path or "").strip().rstrip("/") or base + "/" + ISO_FOLDER
        if not POOL_NAME_RE.match(name):
            raise HTTPException(400, f"Storage name '{name}': letters, digits, '-', '_' or '.', at most 40 characters.")
        for label, folder in (("path", base), ("folder for instance disks", disks), ("folder for images and installer discs", images)):
            if not SAFE_PATH_RE.match(folder) or ".." in folder:
                raise HTTPException(400, f"Storage {name}: the {label} must be an absolute folder such as /storage/pool1 (letters, digits, '-', '_', '.', '+').")
        if disks == images:
            raise HTTPException(400, f"Storage {name}: use two different folders for instance disks and for images.")
        if node_run(node, ["sudo", "test", "-d", base]).returncode != 0:
            raise HTTPException(400, f"Storage {name}: the folder {base} does not exist on the server. Mount the disk there first.")
        if name in known and known[name] != disks:
            raise HTTPException(409, f"The server already has a storage called '{name}' at {known[name]}. Choose another name.")
        other = next((n for n, path in known.items() if path == disks and n != name), None)
        if other:
            raise HTTPException(409, f"{disks} is already the storage '{other}' on the server. Use that name, or another folder.")
        plans.append((name, disks, images))
    choices = (["default"] if body.use_default else []) + names
    preferred, downloads = body.default_storage or choices[0], body.image_storage or choices[0]
    if preferred not in choices or downloads not in choices:
        raise HTTPException(400, "Choose one of the storages above for new instances and for downloaded images.")
    for name, disks, images in plans:
        made = node_run(node, ["sudo", "mkdir", "-p", disks, images])
        if made.returncode != 0:
            raise HTTPException(502, f"Storage {name}: could not create its folders: {made.stderr.strip()[-200:]}")
        if name not in known:
            pool = conn.storagePoolDefineXML(f"<pool type='dir'><name>{name}</name><target><path>{disks}</path></target></pool>", 0)
            pool.setAutostart(1)
            pool.create(0)
    if body.use_default and "default" not in known:    # a fresh node: give it the standard storage
        pool = conn.storagePoolDefineXML(f"<pool type='dir'><name>default</name><target><path>{IMAGE_DIR}</path></target></pool>", 0)
        pool.setAutostart(1)
        pool.create(0)
    if not body.use_default:
        node["use_default"] = False
    if preferred != "default":
        node["default_storage"] = preferred
    if plans:
        node["storage_images"] = {name: images for name, _disks, images in plans}
    if downloads != "default":
        node["image_dir"] = node["storage_images"][downloads]


def portal_key() -> Optional[Path]:
    """The private key the portal uses to reach other nodes."""
    for name in ("id_ed25519", "id_rsa"):
        path = Path.home() / ".ssh" / name
        if path.exists() and path.with_name(name + ".pub").exists():
            return path
    return None


def authorize_command(public_key: str) -> str:
    """Shell command that adds a public key to the signed-in user's authorized_keys, once."""
    key = shlex.quote(public_key)
    return ("mkdir -p ~/.ssh && chmod 700 ~/.ssh && touch ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys && "
            f"(grep -qxF {key} ~/.ssh/authorized_keys || echo {key} >> ~/.ssh/authorized_keys)")


def install_key_with_password(host: str, user: str, password: str):
    """Signs in once with a password and authorises the portal's key. The password is handed to ssh through the
    environment (not a command line) and is not kept anywhere."""
    key = portal_key()
    if key is None:
        raise HTTPException(500, "The portal has no SSH key yet. Re-run the portal installer on the controller.")
    if "\n" in password or not password:
        raise HTTPException(400, "Enter the password of that user on the node.")
    public_key = key.with_name(key.name + ".pub").read_text().strip()
    try:
        done = subprocess.run(["sshpass", "-e", "ssh", "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=10",
                               "-o", "PreferredAuthentications=password,keyboard-interactive", "-o", "PubkeyAuthentication=no",
                               "-o", "NumberOfPasswordPrompts=1", f"{user}@{host}", authorize_command(public_key)],
                              env=dict(os.environ, SSHPASS=password), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=40)
    except FileNotFoundError:
        raise HTTPException(500, "Signing in with a password needs the 'sshpass' package on the controller. Re-run the portal installer.")
    except subprocess.TimeoutExpired:
        raise HTTPException(502, f"{host} did not answer in time.")
    reason = (done.stderr.strip().splitlines() or ["no reason given"])[-1][-200:]
    if done.returncode != 0 and "Permission denied" in reason and "password" not in reason.split("Permission denied")[-1]:
        raise HTTPException(400, f"{host} does not accept sign-in with a password, only with keys. Add the portal's public key "
                                 f"(Administration, Portal SSH key) to ~/.ssh/authorized_keys of {user} on that node, then add the node without a password.")
    if done.returncode == 5 or (done.returncode != 0 and "Permission denied" in reason):
        raise HTTPException(403, f"Wrong user name or password for {user}@{host}.")
    if done.returncode != 0:
        raise HTTPException(502, f"Could not sign in to {user}@{host}: {reason}")


@app.post("/api/nodes")
def add_node(body: NodeCreate):
    if not NAME_RE.match(body.name) or not HOST_RE.match(body.host) or not HOST_RE.match(body.user):
        raise HTTPException(400, "Invalid node name, host or user.")
    nodes = load_nodes()
    if any(n["name"] == body.name for n in nodes):
        raise HTTPException(409, "A node with this name already exists.")
    if body.region not in [r["name"] for r in load_regions()]:
        raise HTTPException(400, "Unknown region.")
    node = {"name": body.name, "host": body.host, "user": body.user, "region": body.region, **stamp()}
    if body.password:
        install_key_with_password(body.host, body.user, body.password)
        member = node_run(node, ["sh", "-c", "id -nG | tr ' ' '\\n' | grep -qx libvirt"])
        if member.returncode != 0:
            raise HTTPException(502, f"The portal's key is now installed for {body.user}@{body.host}, but that user is not in the "
                                     f"'libvirt' group. On the node run: sudo usermod -aG libvirt {body.user}  - then add the node again.")
    try:
        node_run(node, ["true"], timeout=20)           # first contact: remembers the node's host key, which libvirt's own connection requires
    except subprocess.TimeoutExpired:
        raise HTTPException(502, f"{body.host} did not answer in time.")
    try:
        first = libvirt.open(node_uri(node))
        try:
            setup_node_storage(node, first, body)
        finally:
            first.close()
        # So that plain "virsh list" on the node shows the portal's instances, without extra options.
        node_run(node, ["sudo", "sh", "-c", "echo 'export LIBVIRT_DEFAULT_URI=qemu:///system' > /etc/profile.d/kvm-portal.sh"])
    except libvirt.libvirtError as exc:
        raise HTTPException(502, "Could not connect. The portal's SSH key must be authorised for "
                                 f"{body.user}@{body.host} and libvirt must be running there. ({exc.get_error_message()})")
    known_tenants = [t["name"] for t in load_tenants()]
    wanted = {name: tenant for name, tenant in body.tenants.items() if tenant}
    for tenant in set(wanted.values()) | ({body.default_tenant} if body.default_tenant else set()):
        if tenant not in known_tenants:
            raise HTTPException(400, f"Unknown tenant '{tenant}'.")
    nodes.append(node)
    save_json(NODES_FILE, nodes)        # replaced in one step, so a reader never sees a half-written file
    # The instances already on the node: note on each which tenant it belongs to (asked for in the add-node steps).
    assigned, failed = {}, []
    if wanted or body.default_tenant:
        conn = connect(node)
        for dom in conn.listAllDomains():
            tenant = wanted.get(dom.name()) or (body.default_tenant if not vm_meta(dom).get("tenant") else None)
            if tenant:
                try:
                    set_vm_meta(dom, tenant=tenant, adopted=time.strftime("%Y-%m-%d %H:%M"), adopted_by=acting_user.get() or "unknown")
                    assigned[dom.name()] = tenant
                except libvirt.libvirtError as exc:
                    failed.append(f"{dom.name()}: {exc.get_error_message()}")
    forget_seen()
    return dict(node, assigned=assigned, not_assigned=failed)


class NodeInspect(BaseModel):
    host: str
    user: str = "kvmadmin"
    password: Optional[str] = None     # used once to install the portal's key on the node; never stored


INSPECT_SCRIPT = r"""
echo "hostname=$(hostname)"
echo "os=$(. /etc/os-release 2>/dev/null; echo "$PRETTY_NAME")"
id -nG | tr ' ' '\n' | grep -qx libvirt && echo libvirt_group=yes || echo libvirt_group=no
sudo -n true 2>/dev/null && echo sudo=yes || echo sudo=no
[ -e /dev/kvm ] && echo kvm=yes || echo kvm=no
missing=""; for tool in virsh virt-install qemu-img cloud-localds genisoimage; do command -v "$tool" >/dev/null 2>&1 || missing="$missing $tool"; done
echo "missing=$missing"
df -PT -B1 -x tmpfs -x devtmpfs -x squashfs -x overlay -x efivarfs 2>/dev/null | awk 'NR > 1 { print "fs=" $1 "|" $2 "|" $3 "|" $5 "|" $7 }'
"""


@app.post("/api/nodes/inspect")
def inspect_node(body: NodeInspect):
    """Looks at a server before it is added: can the portal work with it, and what is already on it
    (instances, networks, storage, image files). Nothing is saved, and nothing on the server is changed except that
    the portal's key is authorised when a password is given."""
    if not HOST_RE.match(body.host) or not HOST_RE.match(body.user):
        raise HTTPException(400, "Give the server's address and the user name to sign in with.")
    already = next((n["name"] for n in load_nodes() if n.get("host") == body.host), None)
    if already:
        raise HTTPException(409, f"This server is already in the portal as node '{already}'.")
    node = {"name": f"inspect-{body.host}", "host": body.host, "user": body.user}
    if body.password:
        install_key_with_password(body.host, body.user, body.password)
    try:
        facts_run = node_run(node, ["bash", "-s"], timeout=30, input_text=INSPECT_SCRIPT)
    except subprocess.TimeoutExpired:
        raise HTTPException(502, f"{body.host} did not answer in time.")
    if facts_run.returncode != 0:
        reason = (facts_run.stderr.strip().splitlines() or ["no reason given"])[-1][-200:]
        if "Permission denied" in reason:
            raise HTTPException(403, f"The portal's key is not accepted for {body.user}@{body.host}. Give that user's password, or add the portal's public key "
                                     f"(Administration, Portal SSH key) to ~/.ssh/authorized_keys of {body.user} on the server.")
        raise HTTPException(502, f"Could not reach {body.host}: {reason}")
    facts = dict(line.split("=", 1) for line in facts_run.stdout.splitlines() if "=" in line and not line.startswith("fs="))
    disks = []                                     # the mounted disks of the server, biggest first: candidates for storage
    for line in facts_run.stdout.splitlines():
        parts = line[3:].split("|") if line.startswith("fs=") else []
        if len(parts) == 5 and parts[2].isdigit() and not parts[4].startswith(("/boot", "/snap", "/run", "/dev", "/sys", "/proc")):
            disks.append({"device": parts[0], "type": parts[1], "mount": parts[4],
                          "total_gb": round(int(parts[2]) / 1024 ** 3), "free_gb": round(int(parts[3]) / 1024 ** 3)})
    disks.sort(key=lambda d: -d["total_gb"])
    standard = max((d for d in disks if IMAGE_DIR == d["mount"] or IMAGE_DIR.startswith(d["mount"].rstrip("/") + "/")),
                   key=lambda d: len(d["mount"]), default=None)
    problems = []
    if facts.get("libvirt_group") != "yes":
        problems.append({"level": "error", "text": f"The user {body.user} is not in the 'libvirt' group. On the server run: sudo usermod -aG libvirt {body.user}"})
    if facts.get("sudo") != "yes":
        problems.append({"level": "error", "text": f"The user {body.user} cannot use sudo without a password. The portal needs it to create disks, VLANs and storage."})
    if facts.get("kvm") != "yes":
        problems.append({"level": "warning", "text": "This server has no /dev/kvm: hardware virtualisation is off, so instances would be very slow or not start."})
    missing = facts.get("missing", "").split()
    if missing:
        problems.append({"level": "warning", "text": "Not installed: " + ", ".join(missing) + ". Existing instances can be managed, but new ones cannot be launched "
                                                     "until these are installed (on Ubuntu: sudo apt install virtinst cloud-image-utils genisoimage qemu-utils)."})
    result = {"host": body.host, "user": body.user, "hostname": facts.get("hostname", ""), "os": facts.get("os", ""), "problems": problems,
              "instances": [], "networks": [], "storage": [], "images": [], "tenants": [t["name"] for t in load_tenants()],
              "disks": disks, "standard_folder": {"path": IMAGE_DIR, "on": standard["mount"] if standard else "",
                                                  "total_gb": standard["total_gb"] if standard else 0, "free_gb": standard["free_gb"] if standard else 0}}
    suggested = re.sub(r"[^a-z0-9-]", "-", facts.get("hostname", "").lower()).strip("-")[:30]
    taken = {n["name"] for n in load_nodes()}
    result["suggested_name"] = suggested if NAME_RE.match(suggested or "") and suggested not in taken else ""
    try:
        conn = libvirt.open(node_uri(node))
    except libvirt.libvirtError as exc:
        problems.append({"level": "error", "text": "libvirt on this server did not accept the connection: " + exc.get_error_message()[:200]})
        return result
    try:
        _arch, memory_mb, cpus = conn.getInfo()[:3]
        result.update(cpus=cpus, memory_gb=round(memory_mb / 1024), hypervisor=f"QEMU/KVM, libvirt {_version(conn.getLibVersion())}")
        attached = set()
        for dom in conn.listAllDomains():
            state, max_kb, _mem, vcpus, _cpu = dom.info()
            root = ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
            os_el = root.find(f"metadata/{OSINFO_NS}libosinfo/{OSINFO_NS}os")
            os_id = os_el.get("id") if os_el is not None else ""
            disks, size = [], 0.0
            for disk in root.findall("devices/disk"):
                source = disk.find("source")
                path = source.get("file") if source is not None else None
                if path:
                    attached.add(path)
                if path and disk.get("device") == "disk":
                    disks.append(path)
                    try:
                        size += dom.blockInfo(disk.find("target").get("dev"))[0] / 1024 ** 3
                    except libvirt.libvirtError:
                        pass
            nets = sorted({(s.get("network") or s.get("bridge") or "") for s in root.findall("devices/interface/source")} - {""})
            noted = vm_meta(dom, root)
            result["instances"].append({
                "name": dom.name(), "state": STATES.get(state, "unknown"), "vcpus": vcpus, "memory_mb": max_kb // 1024,
                "os": OS_LABELS.get(os_id) or (" ".join(os_id.rstrip("/").split("/")[-2:]) if os_id else "Unknown"),
                "disks": len(disks), "disk_gb": round(size, 1), "folder": os.path.dirname(disks[0]) if disks else "", "networks": nets,
                "tenant": noted.get("tenant") or "", "from_portal": bool(noted.get("created")),
                "screen": "VNC" if root.find("devices/graphics[@type='vnc']") is not None else "other" if root.find("devices/graphics") is not None else "none"})
        result["instances"].sort(key=lambda i: i["name"].lower())
        for net in conn.listAllNetworks():
            root = ET.fromstring(net.XMLDesc(0))
            forward = root.find("forward")
            ip = root.find("ip")
            result["networks"].append({"name": net.name(), "active": bool(net.isActive()), "bridge": (root.find("bridge").get("name") if root.find("bridge") is not None else ""),
                                       "kind": {"nat": "NAT (internet access)", "bridge": "bridge to the network", "route": "routed"}.get(forward.get("mode") if forward is not None else "", "isolated"),
                                       "subnet": str(ipaddress.ip_interface(f"{ip.get('address')}/{ip.get('prefix') or ip.get('netmask') or 24}").network)
                                       if ip is not None and ip.get("address") else ""})
        folders = []
        pools = dir_pools(conn)
        for pool, path in pools:
            if any(path != other and path.startswith(other.rstrip("/") + "/") for _p, other in pools):
                continue                               # a folder inside another storage: libvirt lists it on its own, people think of it as one
            try:
                _st, capacity, _alloc, available = pool.info()
            except libvirt.libvirtError:
                capacity = available = 0
            folders.append(path)
            result["storage"].append({"name": pool.name(), "path": path, "active": bool(pool.isActive()),
                                      "total_gb": round(capacity / 1024 ** 3), "free_gb": round(available / 1024 ** 3)})
        if not any(net["name"] == "default" for net in result["networks"]):
            problems.append({"level": "warning", "text": "This server has no libvirt network called 'default'. Choose one of its own networks when you launch an instance."})
        if folders:
            found = node_run(node, ["sudo", "-n", "find", *folders, "-maxdepth", "2", "-type", "f", "(", "-iname", "*.iso", "-o", "-iname", "*.qcow2", "-o", "-iname", "*.img",
                                    "-o", "-iname", "*.raw", ")", "-printf", "%p\\t%s\\n"], timeout=60)
            for line in sorted(set(found.stdout.splitlines())):
                path, size_bytes = line.rsplit("\t", 1)
                if path not in attached and not path.endswith((".part", ".moving")):
                    result["images"].append({"path": path, "size_gb": round(int(size_bytes) / 1024 ** 3, 1),
                                             "kind": "installer disc" if path.lower().endswith(".iso") else "disk image"})
            result["images"].sort(key=lambda i: i["path"])
            del result["images"][200:]
    finally:
        conn.close()
    return result


@app.delete("/api/nodes/{name}")
def remove_node(name: str):
    node = get_node(name)
    if not node.get("host"):
        raise HTTPException(400, "The controller node cannot be removed.")
    save_json(NODES_FILE, [n for n in load_nodes() if n["name"] != name])
    _conns.pop(name, None)
    return {"ok": True}


@app.get("/api/networks")
def list_networks(node: str):
    try:
        target = get_node(node)
        conn = connect(target)
        # What each bridge is plugged into on the node: its uplink interface, and for a VLAN its number and trunk.
        uplinks: dict = {}
        try:
            for link in json.loads(node_run(target, ["ip", "-j", "-d", "link", "show"]).stdout or "[]"):
                info = link.get("linkinfo") or {}
                if link.get("master") and info.get("info_kind") not in ("tun", "veth") and not link.get("ifname", "").startswith("vnet"):
                    uplinks[link["master"]] = {"uplink": link.get("ifname"), "trunk": link.get("link"),
                                               "vlan": (info.get("info_data") or {}).get("id") if info.get("info_kind") == "vlan" else None}
        except ValueError:
            pass
        out = []
        for net in conn.listAllNetworks():
            root = ET.fromstring(net.XMLDesc(0))
            forward, ip = root.find("forward"), root.find("ip")
            mode = forward.get("mode") if forward is not None else "isolated"
            out.append({"name": net.name(), "active": bool(net.isActive()), "bridge": net.bridgeName(),
                        "mode": mode, "dhcp": ip is not None and ip.find("dhcp") is not None,
                        "subnet": f"{ip.get('address')}/{ip.get('netmask')}" if ip is not None else None,
                        **(uplinks.get(net.bridgeName()) or {"uplink": None, "trunk": None, "vlan": None})})
        return sorted(out, key=lambda n: n["name"])
    except libvirt.libvirtError as exc:
        raise HTTPException(502, exc.get_error_message())


# VLANs made in the portal: a tagged sub-interface (kpv<id>) of a trunk interface, joined to a bridge
# (brvlan<id>) that instances attach to. A small boot service on the node re-creates them after a restart.
IFACE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,15}$")
VLAN_SCRIPT = r"""set -e
CONF=/etc/kvm-portal/vlans; UNIT=/etc/systemd/system/kvm-portal-vlans.service; APPLY=/usr/local/sbin/kvm-portal-vlans
mkdir -p /etc/kvm-portal; touch "$CONF"
cat > "$APPLY" <<'EOS'
#!/bin/sh
# Re-creates the VLAN bridges made in the KVM portal (listed in /etc/kvm-portal/vlans as "parent id").
modprobe 8021q 2>/dev/null
while read -r parent id; do
    [ -n "$id" ] || continue
    ip link show "$parent" >/dev/null 2>&1 || continue
    ip link show "kpv$id" >/dev/null 2>&1 || ip link add link "$parent" name "kpv$id" type vlan id "$id"
    ip link show "brvlan$id" >/dev/null 2>&1 || ip link add "brvlan$id" type bridge
    ip link set "kpv$id" master "brvlan$id"
    ip link set "$parent" up; ip link set "kpv$id" up; ip link set "brvlan$id" up
done < /etc/kvm-portal/vlans
exit 0
EOS
chmod 755 "$APPLY"
if [ ! -f "$UNIT" ]; then
    cat > "$UNIT" <<'EOS'
[Unit]
Description=VLAN bridges created in the KVM portal
After=network-online.target
Before=libvirtd.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/kvm-portal-vlans

[Install]
WantedBy=multi-user.target
EOS
    systemctl daemon-reload
    systemctl enable kvm-portal-vlans.service >/dev/null 2>&1 || true
fi
case "$1" in
    add)
        ip link show "$2" >/dev/null 2>&1 || { echo "ERROR Interface $2 does not exist on this node."; exit 0; }
        ip link show "brvlan$3" >/dev/null 2>&1 && { echo "ERROR A bridge for VLAN $3 already exists on this node."; exit 0; }
        echo "$2 $3" >> "$CONF"; "$APPLY"
        ip link show "brvlan$3" >/dev/null 2>&1 || { sed -i "/^$2 $3\$/d" "$CONF"; echo "ERROR The VLAN bridge could not be created."; exit 0; }
        echo OK ;;
    del)
        if grep -q " $2\$" "$CONF"; then
            sed -i "/ $2\$/d" "$CONF"
            ip link del "kpv$2" 2>/dev/null || true; ip link del "brvlan$2" 2>/dev/null || true
        fi
        echo OK ;;
esac
"""


class NetworkSpec(BaseModel):
    vlan: Optional[int] = None         # create VLAN <id> on a trunk interface ...
    parent: Optional[str] = None
    name: Optional[str] = None         # ... or offer a bridge that already exists on the node
    bridge: Optional[str] = None


@app.get("/api/host-interfaces")
def host_interfaces(node: str):
    """Interfaces of a node that can carry VLANs (network cards, bonds), and its existing bridges."""
    listed = node_run(get_node(node), ["ip", "-j", "-d", "link", "show"])
    try:
        links = json.loads(listed.stdout)
    except ValueError:
        raise HTTPException(502, "Could not read the node's network interfaces.")
    trunks, bridges = [], []
    for link in links:
        name, kind = link.get("ifname", ""), (link.get("linkinfo") or {}).get("info_kind")
        if kind == "bridge" and not name.startswith("virbr"):
            bridges.append(name)
        elif name != "lo" and kind in (None, "bond", "team", "dummy") and not name.startswith("vnet"):
            trunks.append({"name": name, "up": "UP" in (link.get("flags") or [])})
    return {"trunks": trunks, "bridges": sorted(bridges)}


# Runs on the node as root: the VLANs its netplan files declare and those the portal created. Only VLAN and bridge
# membership leaves the node; nothing else of the netplan files (addresses of other interfaces, Wi-Fi keys) is sent.
NODE_VLANS_SCRIPT = r"""
import glob, json, subprocess
out = {"netplan": [], "portal": [], "files": 0, "links": []}
try:
    import yaml
except ImportError:
    yaml = None
for path in sorted(glob.glob("/etc/netplan/*.yaml") + glob.glob("/etc/netplan/*.yml")):
    out["files"] += 1
    if yaml is None:
        continue
    try:
        with open(path) as fh:
            net = (yaml.safe_load(fh) or {}).get("network") or {}
    except Exception:
        continue
    bridges = net.get("bridges") or {}
    for name, spec in (net.get("vlans") or {}).items():
        spec = spec or {}
        bridge = next((b for b, c in bridges.items() if str(name) in [str(i) for i in ((c or {}).get("interfaces") or [])]), None)
        out["netplan"].append({"interface": str(name), "id": spec.get("id"), "parent": spec.get("link"),
                               "bridge": bridge, "file": path.rsplit("/", 1)[-1]})
try:
    with open("/etc/kvm-portal/vlans") as fh:
        for line in fh:
            parts = line.split()
            if len(parts) == 2 and parts[1].isdigit():
                out["portal"].append({"parent": parts[0], "id": int(parts[1])})
except OSError:
    pass
try:
    out["links"] = json.loads(subprocess.run(["ip", "-j", "-d", "link", "show"], capture_output=True, text=True).stdout or "[]")
except ValueError:
    pass
print(json.dumps(out))
"""


@app.get("/api/node-vlans")
def node_vlans(node: str):
    """Every VLAN on a node, wherever it was set up: running on the node, declared in its netplan files, or made in the portal."""
    ran = node_run(get_node(node), ["sudo", "-n", "python3", "-"], input_text=NODE_VLANS_SCRIPT, timeout=30)
    try:
        found = json.loads(ran.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise HTTPException(502, "Could not read the node's VLANs.")
    vlans: Dict[str, dict] = {}
    for link in found.get("links") or []:
        info = link.get("linkinfo") or {}
        if info.get("info_kind") != "vlan":
            continue
        name = str(link.get("ifname"))
        vlans[name] = {"interface": name, "id": (info.get("info_data") or {}).get("id"), "parent": link.get("link"),
                       "bridge": link.get("master"), "up": "UP" in (link.get("flags") or []), "sources": ["running"]}
    for item in found.get("netplan") or []:
        try:
            vid = int(item.get("id"))
        except (TypeError, ValueError):
            continue
        entry = vlans.setdefault(item["interface"], {"interface": item["interface"], "id": vid, "parent": item.get("parent"),
                                                     "bridge": item.get("bridge"), "up": False, "sources": []})
        entry["sources"].append("netplan")
        entry["netplan_file"] = item.get("file")
        entry["bridge"] = entry.get("bridge") or item.get("bridge")
    for item in found.get("portal") or []:
        entry = vlans.setdefault(f"kpv{item['id']}", {"interface": f"kpv{item['id']}", "id": item["id"], "parent": item["parent"],
                                                      "bridge": f"brvlan{item['id']}", "up": False, "sources": []})
        entry["sources"].append("portal")
    return {"vlans": sorted(vlans.values(), key=lambda v: (v["id"] if isinstance(v["id"], int) else 0, v["interface"])),
            "netplan_files": found.get("files", 0)}


@app.post("/api/networks/{node_name}")
def add_network(node_name: str, body: NetworkSpec):
    node = get_node(node_name)
    conn = connect(node)
    existing = {net.name(): net.bridgeName() for net in conn.listAllNetworks()}
    if body.vlan is not None:
        if not 1 <= body.vlan <= 4094:
            raise HTTPException(400, "A VLAN number is between 1 and 4094.")
        if not IFACE_RE.match(body.parent or ""):
            raise HTTPException(400, "Choose the interface that carries the VLAN.")
        name, bridge = f"vlan{body.vlan}", f"brvlan{body.vlan}"
        if name in existing or bridge in existing.values():
            raise HTTPException(409, f"VLAN {body.vlan} already exists on {node_name}.")
        made = node_run(node, ["sudo", "bash", "-s", "--", "add", body.parent, str(body.vlan)], input_text=VLAN_SCRIPT, timeout=60)
        answer = (made.stdout.strip().splitlines() or [""])[-1]
        if answer != "OK":
            raise HTTPException(409, answer[6:] if answer.startswith("ERROR ") else "Could not create the VLAN: " + made.stderr.strip()[-200:])
    else:
        name, bridge = (body.name or "").strip(), (body.bridge or "").strip()
        if not NET_RE.match(name) or not IFACE_RE.match(bridge):
            raise HTTPException(400, "Give the network a name and choose a bridge of the node.")
        if name in existing:
            raise HTTPException(409, f"A network named '{name}' already exists on {node_name}.")
        if bridge in existing.values():
            raise HTTPException(409, f"The bridge {bridge} already belongs to a network.")
        if node_run(node, ["test", "-d", f"/sys/class/net/{bridge}/bridge"]).returncode != 0:
            raise HTTPException(400, f"{bridge} is not a bridge on {node_name}.")
    try:
        net = conn.networkDefineXML(f"<network><name>{name}</name><forward mode='bridge'/><bridge name='{bridge}'/></network>")
        net.setAutostart(1)
        net.create()
    except libvirt.libvirtError as exc:
        raise HTTPException(409, exc.get_error_message())
    return {"name": name}


@app.delete("/api/networks/{node_name}/{name}")
def remove_network(node_name: str, name: str):
    """Removes a VLAN network from a node. Networks with their own addressing (NAT) are left alone."""
    node = get_node(node_name)
    conn = connect(node)
    try:
        net = conn.networkLookupByName(name)
    except libvirt.libvirtError:
        raise HTTPException(404, "Unknown network.")
    root = ET.fromstring(net.XMLDesc(0))
    forward = root.find("forward")
    if forward is None or forward.get("mode") != "bridge":
        raise HTTPException(400, "Only VLAN networks can be removed here.")
    users = sorted({dom.name() for dom in conn.listAllDomains()
                    if any(s.get("network") == name for s in ET.fromstring(dom.XMLDesc(0)).findall("devices/interface/source"))})
    if users:
        raise HTTPException(409, "Instances are still attached to this network: " + ", ".join(users) + ".")
    bridge = net.bridgeName()
    try:
        if net.isActive():
            net.destroy()
        net.undefine()
    except libvirt.libvirtError as exc:
        raise HTTPException(409, exc.get_error_message())
    vlan = re.fullmatch(r"brvlan(\d+)", bridge or "")
    if vlan:                                            # takes the bridge down too when the portal created it
        node_run(node, ["sudo", "bash", "-s", "--", "del", vlan.group(1)], input_text=VLAN_SCRIPT, timeout=60)
    return {"ok": True}


# ----------------------------------------------------------- custom images ---
# ---------------------------------------------------------------- storage ---
# A storage is a folder on a node (for example /pool-nvme1) known to libvirt as a
# directory pool. Instance disks, uploaded images and ISOs live in storages.
SAFE_PATH_RE = re.compile(r"^/[A-Za-z0-9_.+-]+(/[A-Za-z0-9_.+-]+)*$")
POOL_NAME_RE = re.compile(r"^(?!.*\.\.)[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$")
IMAGE_FILE_TYPES = (".iso", ".qcow2", ".img", ".raw")


def dir_pools(conn) -> list:
    """Every directory pool libvirt knows on a node, as (pool, path)."""
    found = []
    for pool in conn.listAllStoragePools():
        root = ET.fromstring(pool.XMLDesc(0))
        if root.get("type") == "dir" and root.findtext("target/path"):
            found.append((pool, root.findtext("target/path").rstrip("/")))
    return found


def image_dir(node: Optional[dict]) -> str:
    """Where a node keeps the images and installer discs the portal downloads (in base/ and iso/) and the images made
    from instances (in custom/). The standard folder, unless another storage was chosen for it when the node was added."""
    return (node or {}).get("image_dir") or IMAGE_DIR


def custom_dir(node: Optional[dict]) -> str:
    return image_dir(node) + "/custom"


def uploads_dir(node: Optional[dict], storage: str, path: str) -> str:
    """Where a storage keeps the images and installer discs people add to it."""
    return ((node or {}).get("storage_images") or {}).get(storage) or path + "/uploads"


def node_storage(node: Optional[dict], conn=None) -> list:
    """The storages of a node. Folders inside another storage (libvirt adds those by itself) are left out."""
    conn = conn or connect(node)
    pools = dir_pools(conn)
    paths = [path for _pool, path in pools]
    settings = node or {}
    preferred = settings.get("default_storage") or "default"
    out = []
    for pool, path in pools:
        if any(path != other and path.startswith(other + "/") for other in paths):
            continue
        info = {"name": pool.name(), "path": path, "active": bool(pool.isActive()), "total_gb": 0, "free_gb": 0,
                "images_path": uploads_dir(node, pool.name(), path), "default": pool.name() == preferred,
                "holds_downloads": image_dir(node) in (path, uploads_dir(node, pool.name(), path)),
                # the standard folder of a node that was told not to use it: still listed, not offered for new instances
                "hidden": pool.name() == "default" and settings.get("use_default") is False}
        if info["active"]:
            try:
                _state, capacity, _alloc, available = pool.info()
                info.update(total_gb=round(capacity / 1024 ** 3), free_gb=round(available / 1024 ** 3))
            except libvirt.libvirtError:
                pass
        out.append(info)
    return sorted(out, key=lambda p: (p["name"] != "default", p["name"]))


def storage_path(node: dict, name: Optional[str]) -> str:
    name = name or node.get("default_storage") or "default"      # nothing chosen: the storage the node was set up to use
    if name == "default":
        return IMAGE_DIR
    found = next((p for p in node_storage(node) if p["name"] == name), None)
    if found is None or not found["active"]:
        raise HTTPException(400, f"Storage '{name}' does not exist on {node['name']} or is not active.")
    return found["path"]


def new_files_path(node: dict, name: Optional[str]) -> str:
    """Where new disks or images go: like storage_path, but never the standard folder of a node told not to use it."""
    chosen = name or node.get("default_storage") or "default"
    if chosen == "default" and node.get("use_default") is False:
        raise HTTPException(400, f"{node['name']} keeps nothing new in the standard folder {IMAGE_DIR}. Choose one of its own storages.")
    return storage_path(node, chosen)


def disk_owners(conn) -> dict:
    """Every file used by an instance on this node: path -> instance name."""
    owners = {}
    for dom in conn.listAllDomains():
        try:
            for source in ET.fromstring(dom.XMLDesc(0)).findall("devices/disk/source"):
                if source.get("file"):
                    owners[source.get("file")] = dom.name()
        except libvirt.libvirtError:
            pass
    return owners


class StorageSpec(BaseModel):
    name: str
    path: str
    folders: bool = True             # instance disks in <path>/VMs, images and ISOs in <path>/ISO; otherwise the folder itself
    for_instances: bool = False      # new instances on the node go to this storage
    for_images: bool = False         # downloaded images and installer discs of the node go here


def storage_root(node: dict, name: str, path: str) -> str:
    """The whole storage: /pool1 for a storage with its disks in /pool1/VMs and its images in /pool1/ISO, else its folder."""
    images = uploads_dir(node, name, path)
    parent = os.path.dirname(path)
    return parent if parent not in ("", "/") and os.path.dirname(images) == parent else path


def set_node_fields(node_name: str, **fields):
    """Changes settings of one node in the node list, replaced in one step."""
    nodes = load_nodes()
    for n in nodes:
        if n["name"] == node_name:
            for key, value in fields.items():
                if value is None:
                    n.pop(key, None)
                else:
                    n[key] = value
    save_json(NODES_FILE, nodes)


@app.get("/api/storage")
def list_storage(node: str):
    try:
        return node_storage(get_node(node))
    except libvirt.libvirtError as exc:
        raise HTTPException(502, exc.get_error_message())


@app.post("/api/storage/{node_name}")
def add_storage(node_name: str, body: StorageSpec):
    """Makes an existing folder of the node (a mounted disk or pool) available as a storage."""
    node = get_node(node_name)
    name, path = body.name.strip(), body.path.strip().rstrip("/")
    if not POOL_NAME_RE.match(name):
        raise HTTPException(400, "Storage name: letters, digits, '-', '_' or '.', at most 40 characters.")
    if not SAFE_PATH_RE.match(path) or ".." in path:
        raise HTTPException(400, "Path: an absolute folder such as /pool-nvme1 (letters, digits, '-', '_', '.', '+').")
    if node_run(node, ["sudo", "test", "-d", path]).returncode != 0:
        raise HTTPException(400, f"The folder {path} does not exist on {node_name}. Create or mount it there first.")
    disks, images = (path + "/" + DISK_FOLDER, path + "/" + ISO_FOLDER) if body.folders else (path, path + "/uploads")
    conn = connect(node)
    for pool, existing in dir_pools(conn):
        if pool.name() == name:
            raise HTTPException(409, f"A storage named '{name}' already exists on {node_name}.")
        if existing in (path, disks):
            raise HTTPException(409, f"{existing} is already the storage '{pool.name()}'.")
    if body.folders:
        made = node_run(node, ["sudo", "mkdir", "-p", disks, images])
        if made.returncode != 0:
            raise HTTPException(502, f"Could not create {disks} and {images}: {made.stderr.strip()[-200:]}")
    try:
        pool = conn.storagePoolDefineXML(f"<pool type='dir'><name>{name}</name><target><path>{disks}</path></target></pool>", 0)
        try:
            pool.setAutostart(1)
            pool.create(0)
        except libvirt.libvirtError:
            pool.undefine()
            raise
    except libvirt.libvirtError as exc:
        raise HTTPException(409, exc.get_error_message())
    folders = dict(node.get("storage_images") or {}, **{name: images})
    set_node_fields(node_name, storage_images=folders,
                    default_storage=name if body.for_instances else node.get("default_storage"),
                    image_dir=images if body.for_images else node.get("image_dir"))
    _image_cache.pop(node_name, None)
    return {"ok": True}


@app.delete("/api/storage/{node_name}/{name}")
def remove_storage(node_name: str, name: str):
    """Stops using a folder as a storage. The files in it are not touched."""
    node = get_node(node_name)
    if name == "default":
        raise HTTPException(400, "The default storage cannot be removed.")
    if name == node.get("default_storage"):
        raise HTTPException(409, f"New instances on {node_name} go to this storage. It cannot be removed.")
    if (node.get("storage_images") or {}).get(name) == node.get("image_dir") and node.get("image_dir"):
        raise HTTPException(409, f"{node_name} keeps its downloaded images and installer discs in this storage. It cannot be removed.")
    path = storage_path(node, name)
    conn = connect(node)
    users = sorted({vm for file, vm in disk_owners(conn).items() if file.startswith(path + "/")})
    if users:
        raise HTTPException(409, "Instances still have disks in this storage: " + ", ".join(users) + ".")
    root = storage_root(node, name, path)
    images = [i["label"] for i in custom_images(node, fresh=True) if i["path"].startswith(root + "/")]
    if images:
        raise HTTPException(409, "Images still live in this storage: " + ", ".join(images) + ". Delete them first.")
    try:
        # Also the sub-folders libvirt registered by itself (it does so for every folder an instance used a file from).
        for pool, folder in dir_pools(conn):
            if folder == path or folder.startswith(path + "/"):
                if pool.isActive():
                    pool.destroy()
                pool.undefine()
    except libvirt.libvirtError as exc:
        raise HTTPException(409, exc.get_error_message())
    folders = {k: v for k, v in (node.get("storage_images") or {}).items() if k != name}
    set_node_fields(node_name, storage_images=folders or None)
    _image_cache.pop(node_name, None)
    return {"ok": True}


@app.get("/api/storage/{node_name}/{name}/files")
def storage_files(node_name: str, name: str):
    """The image and ISO files lying in a storage (two folder levels deep), and what each is used for."""
    node = get_node(node_name)
    path = storage_root(node, name, storage_path(node, name))
    listing = node_run(node, ["sudo", "find", path, "-maxdepth", "4", "-type", "f", "(", "-name", "*.iso", "-o", "-name", "*.qcow2",
                              "-o", "-name", "*.img", "-o", "-name", "*.raw", ")", "-printf", "%s\\t%p\\n"], timeout=60)
    owners = disk_owners(connect(node))
    images = {i["path"]: i["label"] for i in custom_images(node)}
    files = []
    for line in listing.stdout.splitlines():
        size, _tab, file = line.partition("\t")
        if not size.isdigit() or not SAFE_PATH_RE.match(file) or file.endswith(("-seed.iso", "-unattend.iso")):
            continue                                   # not offered: odd names, and the setup discs of single instances
        files.append({"file": file[len(path) + 1:], "size_mb": round(int(size) / 1024 ** 2),
                      "kind": "iso" if file.endswith(".iso") else "disk",
                      "used_by": owners.get(file), "image": images.get(file)})
    return sorted(files, key=lambda f: f["file"])


# ------------------------------------------------------------------ images ---
# A custom image is a generalised copy of an instance's root disk, kept on the
# node in images/custom/<name>.qcow2 with a one-line JSON description beside it.
# New instances start as thin copies of it, so launching skips the OS install.
# Uploaded and registered images work the same way: their description lies in
# <storage>/uploads/<name>.json and says whether it is a disk image or an ISO.
CUSTOM_DIR = IMAGE_DIR + "/custom"
GENERIC_LINUX = {"id": "generic-linux", "os": "Linux", "version": "other", "label": "Other Linux", "family": "linux",
                 "login": "labadmin", "min_memory_mb": 1024, "min_disk_gb": 5, "note": LINUX_NOTE}
BASES = IMAGES + [GENERIC_LINUX]          # how an uploaded image or ISO is started; the last is not a launchable image itself
# What an uploaded image or ISO can say it is: (id, name, group, how it is started (one of BASES), mark shown beside it).
# The name and the mark are for people; the "how it is started" part decides the virtual hardware and the first-start set-up.
OS_TYPES = [dict(zip(("id", "label", "group", "base", "icon"), row)) for row in [
    ("custom", "Custom image", "", "generic-linux", "custom"),
    ("ubuntu-24.04", "Ubuntu Server 24.04 LTS", "Ubuntu", "ubuntu-24.04", "ubuntu"), ("ubuntu-22.04", "Ubuntu Server 22.04 LTS", "Ubuntu", "ubuntu-22.04", "ubuntu"),
    ("ubuntu-20.04", "Ubuntu Server 20.04 LTS", "Ubuntu", "generic-linux", "ubuntu"), ("ubuntu-18.04", "Ubuntu Server 18.04 LTS", "Ubuntu", "generic-linux", "ubuntu"),
    ("debian-13", "Debian 13 (trixie)", "Debian", "generic-linux", "debian"), ("debian-12", "Debian 12 (bookworm)", "Debian", "generic-linux", "debian"),
    ("debian-11", "Debian 11 (bullseye)", "Debian", "generic-linux", "debian"),
    ("rhel-10", "Red Hat Enterprise Linux 10", "Red Hat family", "generic-linux", "redhat"), ("rhel-9", "Red Hat Enterprise Linux 9", "Red Hat family", "generic-linux", "redhat"),
    ("rhel-8", "Red Hat Enterprise Linux 8", "Red Hat family", "generic-linux", "redhat"),
    ("rocky-10", "Rocky Linux 10", "Red Hat family", "generic-linux", "rocky"), ("rocky-9", "Rocky Linux 9", "Red Hat family", "generic-linux", "rocky"),
    ("rocky-8", "Rocky Linux 8", "Red Hat family", "generic-linux", "rocky"),
    ("almalinux-10", "AlmaLinux 10", "Red Hat family", "generic-linux", "alma"), ("almalinux-9", "AlmaLinux 9", "Red Hat family", "almalinux-9", "alma"),
    ("almalinux-8", "AlmaLinux 8", "Red Hat family", "generic-linux", "alma"),
    ("centos-stream-10", "CentOS Stream 10", "Red Hat family", "generic-linux", "centos"), ("centos-stream-9", "CentOS Stream 9", "Red Hat family", "centos-stream-9", "centos"),
    ("centos-7", "CentOS 7", "Red Hat family", "generic-linux", "centos"),
    ("oracle-9", "Oracle Linux 9", "Red Hat family", "generic-linux", "oracle"), ("oracle-8", "Oracle Linux 8", "Red Hat family", "generic-linux", "oracle"),
    ("fedora", "Fedora Server", "Red Hat family", "generic-linux", "fedora"), ("fedora-coreos", "Fedora CoreOS", "Red Hat family", "generic-linux", "fedora"),
    ("amazon-2023", "Amazon Linux 2023", "Red Hat family", "generic-linux", "amazon"), ("amazon-2", "Amazon Linux 2", "Red Hat family", "generic-linux", "amazon"),
    ("sles-15", "SUSE Linux Enterprise Server 15", "SUSE", "generic-linux", "suse"), ("opensuse-leap", "openSUSE Leap", "SUSE", "generic-linux", "suse"),
    ("opensuse-tumbleweed", "openSUSE Tumbleweed", "SUSE", "generic-linux", "suse"),
    ("arch", "Arch Linux", "Other Linux", "generic-linux", "arch"), ("alpine", "Alpine Linux", "Other Linux", "generic-linux", "alpine"),
    ("gentoo", "Gentoo", "Other Linux", "generic-linux", "gentoo"), ("kali", "Kali Linux", "Other Linux", "generic-linux", "kali"),
    ("mint", "Linux Mint", "Other Linux", "generic-linux", "mint"), ("manjaro", "Manjaro", "Other Linux", "generic-linux", "manjaro"),
    ("slackware", "Slackware", "Other Linux", "generic-linux", "slackware"), ("nixos", "NixOS", "Other Linux", "generic-linux", "nixos"),
    ("void", "Void Linux", "Other Linux", "generic-linux", "void"), ("deepin", "Deepin", "Other Linux", "generic-linux", "deepin"),
    ("openeuler", "openEuler", "Other Linux", "generic-linux", "openeuler"), ("photon", "VMware Photon OS", "Other Linux", "generic-linux", "photon"),
    ("flatcar", "Flatcar Container Linux", "Other Linux", "generic-linux", "flatcar"), ("talos", "Talos Linux", "Other Linux", "generic-linux", "talos"),
    ("proxmox", "Proxmox VE", "Appliances and network systems", "generic-linux", "proxmox"), ("truenas", "TrueNAS", "Appliances and network systems", "generic-linux", "truenas"),
    ("pfsense", "pfSense", "Appliances and network systems", "generic-linux", "pfsense"), ("opnsense", "OPNsense", "Appliances and network systems", "generic-linux", "opnsense"),
    ("vyos", "VyOS", "Appliances and network systems", "generic-linux", "vyos"), ("routeros", "MikroTik RouterOS", "Appliances and network systems", "generic-linux", "routeros"),
    ("openwrt", "OpenWrt", "Appliances and network systems", "generic-linux", "openwrt"),
    ("freebsd", "FreeBSD", "BSD", "generic-linux", "freebsd"), ("openbsd", "OpenBSD", "BSD", "generic-linux", "openbsd"), ("netbsd", "NetBSD", "BSD", "generic-linux", "netbsd"),
    ("windows-server-2025", "Windows Server 2025", "Windows", "windows-2022", "windows"), ("windows-2022", "Windows Server 2022", "Windows", "windows-2022", "windows"),
    ("windows-2019", "Windows Server 2019", "Windows", "windows-2019", "windows"), ("windows-server-2016", "Windows Server 2016", "Windows", "windows-2019", "windows"),
    ("windows-11", "Windows 11", "Windows", "windows-11", "windows"), ("windows-10", "Windows 10", "Windows", "windows-11", "windows"),
    ("generic-linux", "Other Linux", "Other", "generic-linux", "linux"), ("other", "Other operating system", "Other", "generic-linux", "custom"),
]]
OS_TYPE_BY_ID = {entry["id"]: entry for entry in OS_TYPES}


@app.get("/api/os-types")
def os_types():
    """The operating systems an uploaded image or ISO can be marked as, in the order the form offers them."""
    return [dict(entry, family=next(b["family"] for b in BASES if b["id"] == entry["base"])) for entry in OS_TYPES]
URL_RE = re.compile(r"^https?://[^\s'\"<>\\]{4,2000}$")
FINISH_UPLOAD = r"""set -e
d="$1"; n="$2"; kind="$3"; part="$d/$n.part"
fail() { echo "ERROR $1"; rm -f "$part"; exit 0; }
[ -s "$part" ] || fail "Nothing was received."
what="$(file -b "$part")"
case "$what" in *"XZ compressed"*|*"gzip compressed"*|*"bzip2 compressed"*|*"Zip archive"*|*Zstandard*)
    fail "The file is compressed. Unpack it first, or give the address of the unpacked image." ;; esac
if [ "$kind" = iso ]; then
    case "$what" in *"ISO 9660"*|*"UDF filesystem"*|*"boot sector"*) ;; *) fail "This does not look like an ISO installer." ;; esac
    mv "$part" "$d/$n.iso"; chmod 644 "$d/$n.iso"
    echo "OK $(stat -c %s "$d/$n.iso") 0"
else
    case "$what" in *"ISO 9660"*) fail "This is an ISO installer, not a disk image. Choose the type ISO installer." ;; esac
    # An image may consist of itself only. One that names other files (a backing file, a data file, the extents of a
    # VMDK description) would make the node read those files, whatever they are, into the image: refused.
    info="$(qemu-img info --output=json "$part" | python3 -c '
import json, sys
i = json.load(sys.stdin); part = sys.argv[1]; fmt = str(i.get("format"))
spec = (i.get("format-specific") or {}).get("data") or {}
linked = (i.get("backing-filename") or i.get("full-backing-filename") or spec.get("data-file")
          or any(e.get("filename") != part for e in spec.get("extents") or [])
          or fmt == "vmdk" and spec.get("create-type") not in ("monolithicSparse", "streamOptimized"))
print(fmt, "unknown" if fmt not in ("raw", "qcow2", "vmdk", "vpc", "vhdx", "vdi") else "linked" if linked else "plain")' "$part")" || fail "This file cannot be read as a disk image."
    fmt="${info%% *}"
    case "$info" in
        *" plain") ;;
        *" linked") fail "This disk image depends on other files (a backing file or separate data files) and cannot be used on its own." ;;
        *) fail "This kind of disk image cannot be used. Use qcow2, raw, VMDK (a single file), VHD, VHDX or VDI." ;;
    esac
    case "$info" in raw*) case "$what" in *"boot sector"*|*"partition"*) ;; *) fail "This does not look like a disk image." ;; esac ;; esac
    case "$fmt" in
        qcow2) mv "$part" "$d/$n.qcow2" ;;
        *) qemu-img convert -f "$fmt" -O qcow2 "$part" "$d/$n.qcow2"; rm -f "$part" ;;
    esac
    chmod 644 "$d/$n.qcow2"
    echo "OK $(stat -c %s "$d/$n.qcow2") $(qemu-img info --output=json "$d/$n.qcow2" | python3 -c 'import json,sys; print(json.load(sys.stdin)["virtual-size"])')"
fi
"""
OSID_TO_IMAGE = {
    "http://ubuntu.com/ubuntu/24.04": "ubuntu-24.04", "http://ubuntu.com/ubuntu/22.04": "ubuntu-22.04",
    "http://almalinux.org/almalinux/9": "almalinux-9", "http://centos.org/centos-stream/9": "centos-stream-9",
    "http://microsoft.com/win/2k22": "windows-2022", "http://microsoft.com/win/2k19": "windows-2019",
    "http://microsoft.com/win/11": "windows-11",
}
LINUX_GENERALIZE = r"""
cloud-init clean --logs --seed >/dev/null 2>&1 || cloud-init clean --logs >/dev/null 2>&1 || true
rm -f /etc/ssh/ssh_host_* /var/lib/dbus/machine-id
truncate -s 0 /etc/machine-id
rm -f /etc/netplan/50-cloud-init.yaml /etc/netplan/90-portal.yaml
rm -f /etc/NetworkManager/system-connections/cloud-init-*.nmconnection /etc/NetworkManager/system-connections/portal-*.nmconnection
sed -i -e '/LABEL=data/d' -e '/LABEL=vol-portal/d' /etc/fstab
sync
(sleep 3; poweroff) >/dev/null 2>&1 &
echo generalised
"""
WINDOWS_GENERALIZE = r"""
Remove-Item 'C:\Windows\Panther\unattend.xml','C:\Windows\Panther\Unattend\unattend.xml','C:\Windows\System32\Sysprep\unattend.xml','C:\firstlogon-done.txt' -Force -ErrorAction SilentlyContinue
Start-Process -FilePath 'C:\Windows\System32\Sysprep\sysprep.exe' -ArgumentList '/generalize','/oobe','/shutdown','/quiet','/mode:vm'
'sysprep started'
"""
_image_cache: dict = {}


def custom_images(node: dict, fresh: bool = False) -> list:
    cached = _image_cache.get(node["name"])
    if cached and not fresh and time.time() - cached[0] < 15:
        return cached[1]
    try:
        storages = node_storage(node)
    except libvirt.libvirtError:
        storages = []
    own = custom_dir(node)
    folders = list(dict.fromkeys([own] + [s["images_path"] for s in storages if s["active"]]))
    result = node_run(node, ["sudo", "sh", "-c", "for f in " + " ".join(f"{shlex.quote(d)}/*.json" for d in folders)
                             + '; do [ -f "$f" ] && { echo "FILE $f"; cat "$f"; echo; }; done; true'])
    images, folder = [], own
    for line in result.stdout.splitlines():
        if line.startswith("FILE "):
            folder = os.path.dirname(line[5:])
            continue
        try:
            meta = json.loads(line)
            base = next(i for i in BASES if i["id"] == meta["base"])
            # these files lie on the node: nothing in them is taken as it is
            if not NAME_RE.match(meta["name"]):
                continue
            disk_gb, size_mb = int(meta["disk_gb"]), meta.get("size_mb")
            size_mb = int(size_mb) if isinstance(size_mb, (int, float)) else None
            tenants = [t for t in meta.get("tenants") or [] if isinstance(t, str)]
        except (ValueError, KeyError, StopIteration, TypeError, AttributeError):
            continue
        iso = meta.get("kind") == "iso"
        marked = OS_TYPE_BY_ID.get(meta.get("os_type") or "")      # what the person who added it said it is; older images have only a base
        os_label = marked["label"] if marked else base["label"]
        named = "the system" if marked and marked["id"] in ("custom", "other") else os_label      # "Custom image" is not the name of a system
        storage = next((s["name"] for s in storages if folder == s["images_path"]),
                       next((s["name"] for s in storages if s["holds_downloads"]), "default"))
        images.append({"id": f"custom:{meta['name']}", "os": "ISO installers" if iso else "My images", "version": meta["name"],
                       "label": meta["name"], "family": base["family"], "login": base["login"],
                       "min_memory_mb": base["min_memory_mb"], "min_disk_gb": disk_gb, "tenants": tenants,
                       "note": (f"Installs {named} by hand from the ISO: nothing is set up automatically; use the console"
                                if iso else "Custom image" if named == "the system" else f"Custom image: {os_label}"),
                       "os_type": marked["id"] if marked else None, "os_label": os_label, "os_icon": marked["icon"] if marked else None,
                       "custom": True, "kind": "iso" if iso else "disk", "uploaded": folder != own, "storage": storage,
                       "base": meta["base"], "base_label": base["label"], "source": meta.get("source"),
                       "created": meta.get("created"), "created_by": meta.get("created_by"), "size_mb": size_mb, "external": bool(meta.get("path")),
                       "meta_file": f"{folder}/{meta['name']}.json",
                       "path": meta.get("path") or f"{folder}/{meta['name']}.{'iso' if iso else 'qcow2'}"})
    images.sort(key=lambda i: i["label"])
    _image_cache[node["name"]] = (time.time(), images)
    return images


# Where the built-in images are kept on a node once they have been downloaded (at the first launch that uses them).
BUILTIN_FILES = {
    "ubuntu-24.04": "base/noble-server-cloudimg-amd64.img", "ubuntu-22.04": "base/jammy-server-cloudimg-amd64.img",
    "almalinux-9": "base/AlmaLinux-9-GenericCloud-latest.x86_64.qcow2",
    "centos-stream-9": "base/CentOS-Stream-GenericCloud-9-latest.x86_64.qcow2",
    "windows-2022": "iso/windows-server-2022-eval.iso", "windows-2019": "iso/windows-server-2019-eval.iso",
    "windows-11": "iso/windows-11-enterprise-eval.iso",
}


def image_visible(user: dict, image: dict) -> bool:
    """An image made from a tenant's instance, or added by someone of a tenant, is for those tenants only. Others are shared."""
    return not image.get("tenants") or any(allowed(user["tenants"], t) for t in image["tenants"])


def owner_tenants(user: dict) -> list:
    return [] if "*" in user["tenants"] else list(user["tenants"])


def linked_image(facts: dict, path: str) -> bool:
    """True when a disk image reaches for other files (a backing file, a data file, the extents of a VMDK description)."""
    spec = (facts.get("format-specific") or {}).get("data") or {}
    return bool(facts.get("backing-filename") or facts.get("full-backing-filename") or spec.get("data-file")
                or any(e.get("filename") != path for e in spec.get("extents") or []))


def blocked_host(host: str) -> bool:
    """Addresses a download must not go to: the node itself and link-local ones (where cloud metadata services listen)."""
    host = (host or "").strip("[]").lower()
    if not host or host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if not re.fullmatch(r"[0-9a-fx.]+", host):
            return False                               # a name
        try:
            ip = ipaddress.ip_address(socket.inet_aton(host))      # 2130706433, 0x7f.1 and the like
        except OSError:
            return True
    return ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast


@app.get("/api/images")
def list_images(request: Request, node: Optional[str] = None):
    if not node:
        return IMAGES
    target = get_node(node)
    sizes = {}
    folder = image_dir(target)
    listing = node_run(target, ["sudo", "find", folder + "/base", folder + "/iso", "-maxdepth", "1", "-type", "f", "-printf", "%s\\t%p\\n"])
    for line in listing.stdout.splitlines():
        size, _tab, path = line.partition("\t")
        if size.isdigit():
            sizes[path] = round(int(size) / 1024 ** 2)
    try:
        holder = next((s["name"] for s in node_storage(target) if s["holds_downloads"]), "default")
    except libvirt.libvirtError:
        holder = "default"
    builtin = []
    for image in IMAGES:
        path = f"{folder}/{BUILTIN_FILES[image['id']]}"
        builtin.append(dict(image, path=path, downloaded=path in sizes, size_mb=sizes.get(path), storage=holder))
    user = request.state.user
    manager = can(user, "infra.manage")           # where the files lie on the node is for who manages the nodes
    own = [image if manager else {k: v for k, v in image.items() if k not in ("meta_file", "path")
                                  and (k != "source" or image.get("created_by") == user["user"])}
           for image in custom_images(target) if image_visible(user, image)]
    return builtin + own


class ImageCreate(BaseModel):
    name: str


def wait_shutoff(dom, seconds: int) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if not dom.isActive():
            return True
        time.sleep(3)
    return False


def stop_and_wait(dom, seconds: int) -> bool:
    """Asks the instance to shut down and waits for it. The request is repeated: an instance that is still
    starting ignores the first one."""
    deadline, asked = time.time() + seconds, 0.0
    while time.time() < deadline:
        if not dom.isActive():
            return True
        if time.time() - asked >= 15:
            try:
                dom.shutdown()
            except libvirt.libvirtError:
                pass
            asked = time.time()
        time.sleep(3)
    return not dom.isActive()


def wait_agent(dom, seconds: int) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            agent_call(dom, "guest-ping", {})
            return True
        except (HTTPException, libvirt.libvirtError):
            time.sleep(5)
    return False


def capture_image(job: dict, node: dict, vm_name: str, image_name: str):
    """Makes an image from an instance. A running instance is prepared for imaging (its identity is removed) and
    then put back exactly as it was, from a snapshot taken first; a stopped one is copied as it is."""
    log = job["log"].append
    snapshot, source, dom, was_running = None, None, None, False
    try:
        dom = connect(node).lookupByName(vm_name)
        root = ET.fromstring(dom.XMLDesc(0))
        os_el = root.find(f"metadata/{OSINFO_NS}libosinfo/{OSINFO_NS}os")
        base = OSID_TO_IMAGE.get(os_el.get("id") if os_el is not None else "")
        if base is None:
            raise RuntimeError("This instance's operating system is not one the portal can launch.")
        family = "windows" if base.startswith("windows") else "linux"
        source = root.find("devices/disk[@device='disk']/source").get("file")
        was_running = bool(dom.isActive())
        if was_running:
            facts = json.loads(node_run(node, ["sudo", "qemu-img", "info", "-U", "--output=json", source]).stdout or "{}")
            if facts.get("format") != "qcow2":
                raise RuntimeError("This instance's disk is not in qcow2 format, so it cannot be put back after being prepared for imaging. "
                                   "Stop the instance first: a stopped instance is captured as it is.")
            log("Stopping the instance to remember its present state ...")
            if not stop_and_wait(dom, 300):
                raise RuntimeError("The instance did not shut down by itself. Stop it and try again.")
            name = f"portal-image-{uuid.uuid4().hex[:8]}"
            made = node_run(node, ["sudo", "qemu-img", "snapshot", "-c", name, source], timeout=600)
            if made.returncode != 0:
                raise RuntimeError("Could not remember the instance's state: " + made.stderr.strip()[-200:])
            snapshot = name
            dom.create()
            if not wait_agent(dom, 900 if family == "windows" else 300):
                raise RuntimeError("The instance did not come back up (its guest agent does not answer).")
            log("Preparing the instance for imaging (removing its identity) ...")
            guest_script(dom, family, WINDOWS_GENERALIZE if family == "windows" else LINUX_GENERALIZE)
            log("Waiting for the instance to shut down" + (" (Windows Sysprep takes several minutes) ..." if family == "windows" else " ..."))
            if not wait_shutoff(dom, 1500 if family == "windows" else 180):
                detail = ""
                if family == "windows":
                    try:
                        detail = guest_script(dom, family, "Get-Content C:\\Windows\\System32\\Sysprep\\Panther\\setuperr.log -Tail 6 | Out-String")
                    except HTTPException:
                        pass
                raise RuntimeError("The instance did not shut down after being prepared. " + detail)
        else:
            log("The instance is stopped: capturing its disk as it is.")
        log("Copying the disk into the image ...")
        made_in = custom_dir(node)
        target = f"{made_in}/{image_name}.qcow2"
        copy = node_run(node, ["sudo", "sh", "-c", f"mkdir -p {shlex.quote(made_in)} && qemu-img convert -O qcow2 "
                               f"{shlex.quote(source)} {target}.part && mv {target}.part {target} && "
                               f"qemu-img info --output=json {target}"], timeout=7200)
        if copy.returncode != 0:
            raise RuntimeError("Copying the disk failed: " + copy.stderr.strip()[-300:])
        disk_gb = -(-json.loads(copy.stdout)["virtual-size"] // 1024 ** 3)
        meta = {"name": image_name, "base": base, "disk_gb": disk_gb, "source": vm_name, **stamp(job.get("by"))}
        if job.get("tenant"):
            meta["tenants"] = [job["tenant"]]          # a copy of this tenant's disk: for this tenant only
        node_run(node, ["sudo", "sh", "-c", f"cat > {shlex.quote(made_in)}/{image_name}.json"], input_text=json.dumps(meta) + "\n")
        _image_cache.pop(node["name"], None)
        log(f"Image '{image_name}' is ready.")
        job["status"] = "done"
    except HTTPException as exc:
        log(str(exc.detail))
        job["status"] = "failed"
    except Exception as exc:                                   # report any failure in the job
        log(str(exc))
        job["status"] = "failed"
    if snapshot:                                               # put the instance back as it was, whatever happened above
        try:
            if dom.isActive():
                dom.destroy()
            back = node_run(node, ["sudo", "sh", "-c", f"qemu-img snapshot -a {snapshot} {shlex.quote(source)} && qemu-img snapshot -d {snapshot} {shlex.quote(source)}"], timeout=600)
            if back.returncode != 0:
                raise RuntimeError(back.stderr.strip()[-200:])
            dom.create()
            log(f"'{vm_name}' is running again, exactly as it was before.")
        except Exception as exc:
            log(f"'{vm_name}' could not be put back automatically ({exc}). Its saved state is the disk snapshot '{snapshot}'.")
            job["status"] = "failed"
    elif job["status"] == "done" and not was_running:
        log(f"'{vm_name}' was stopped and is unchanged.")
    job["finished"] = time.time()


@app.post("/api/vms/{node_name}/{vm_name}/image")
def create_image(node_name: str, vm_name: str, body: ImageCreate):
    node, _dom = lookup(node_name, vm_name)
    if not NAME_RE.match(body.name):
        raise HTTPException(400, "Image name: lowercase letters, digits and '-', at most 30 characters.")
    if any(i["label"] == body.name for i in custom_images(node, fresh=True)):
        raise HTTPException(409, f"An image named '{body.name}' already exists on {node_name}.")
    if any(j["name"] == body.name and j["status"] == "running" for j in jobs.values()):
        raise HTTPException(409, f"'{body.name}' is already being created.")
    job = {"id": uuid.uuid4().hex[:12], "name": body.name, "node": node_name, "image": f"image from {vm_name}",
           "by": acting_user.get(), "tenant": vm_tenant(_dom), "status": "running", "log": [], "started": time.time(), "finished": None}
    jobs[job["id"]] = job
    threading.Thread(target=capture_image, args=(job, node, vm_name, body.name), daemon=True).start()
    return job


@app.delete("/api/images/{node_name}/{image_name}")
def delete_image(node_name: str, image_name: str, request: Request):
    node = get_node(node_name)
    if not NAME_RE.match(image_name) or not any(i["label"] == image_name and image_visible(request.state.user, i) for i in custom_images(node, fresh=True)):
        raise HTTPException(404, "No such image.")
    image = next(i for i in custom_images(node) if i["label"] == image_name)
    target = image["path"]
    owners = disk_owners(connect(node))
    users = [owners[target]] if target in owners else []                      # an ISO still in an instance's DVD drive
    if image["kind"] == "disk":
        folders = " ".join(f"{shlex.quote(s['path'])}/*.qcow2" for s in node_storage(node) if s["active"])
        used = node_run(node, ["sudo", "sh", "-c", f"for f in {folders}; do [ -f \"$f\" ] && qemu-img info -U \"$f\" | "
                               f"grep -q '^backing file: {target}' && basename \"$f\" .qcow2; done; true"], timeout=120)
        users += [name for name in used.stdout.split() if name]
    if users:
        raise HTTPException(409, "Instances built from this image still depend on it: " + ", ".join(sorted(set(users)))
                            + ". Terminate them first.")
    # A file that was only registered stays where it is; the portal forgets its description.
    node_run(node, ["sudo", "rm", "-f", image["meta_file"]] + ([] if image["external"] else [target]))
    _image_cache.pop(node["name"], None)
    return {"ok": True}


class UploadSpec(BaseModel):
    name: str
    kind: str = "disk"                 # "disk" (a ready disk image) or "iso" (an installer)
    base: str = "generic-linux"        # how it is started; set from os_type when that is given
    os_type: Optional[str] = None      # which operating system it is, one of OS_TYPES
    storage: Optional[str] = None      # the storage it goes to (default: where the node keeps its downloads)
    url: Optional[str] = None          # fetch from this address ...
    file: Optional[str] = None         # ... or use this file that already lies in the storage
    tenants: list = []                 # set by the portal from who adds it, never taken from the request


def check_upload(node_name: str, spec: UploadSpec, user: dict) -> tuple:
    """Validates a new image and returns (node, folder its description goes into, base image)."""
    node = get_node(node_name)
    spec.tenants = owner_tenants(user)
    if not NAME_RE.match(spec.name):
        raise HTTPException(400, "Image name: lowercase letters, digits and '-', at most 30 characters.")
    if spec.kind not in ("disk", "iso"):
        raise HTTPException(400, "Type must be a disk image or an ISO installer.")
    if spec.os_type:
        if spec.os_type not in OS_TYPE_BY_ID:
            raise HTTPException(400, "Choose the operating system from the list.")
        spec.base = OS_TYPE_BY_ID[spec.os_type]["base"]
    base = next((i for i in BASES if i["id"] == spec.base), None)
    if base is None:
        raise HTTPException(400, "Unknown operating system.")
    spec.storage = spec.storage or next((name for name, path in (node.get("storage_images") or {}).items() if path == node.get("image_dir")), None) \
        or node.get("default_storage") or "default"
    folder = uploads_dir(node, spec.storage, new_files_path(node, spec.storage))
    if any(i["label"] == spec.name for i in custom_images(node, fresh=True)):
        raise HTTPException(409, f"An image named '{spec.name}' already exists on {node_name}.")
    if any(j["name"] == spec.name and j["node"] == node_name and j["status"] == "running" for j in jobs.values()):
        raise HTTPException(409, f"'{spec.name}' is already being created.")
    return node, folder, base


def write_image_meta(node: dict, folder: str, spec: UploadSpec, base: dict, size: int, virtual: int,
                     source: str, path: Optional[str] = None) -> dict:
    meta = {"name": spec.name, "base": spec.base, "kind": spec.kind, "source": source, "size_mb": round(size / 1024 ** 2),
            "disk_gb": max(base["min_disk_gb"] if spec.kind == "iso" else 1, -(-virtual // 1024 ** 3)), **stamp()}
    if path:
        meta["path"] = path
    if spec.tenants:
        meta["tenants"] = list(spec.tenants)
    if spec.os_type:
        meta["os_type"] = spec.os_type
    saved = node_run(node, ["sudo", "sh", "-c", f"mkdir -p {shlex.quote(folder)} && cat > {shlex.quote(folder)}/{spec.name}.json"],
                     input_text=json.dumps(meta) + "\n")
    if saved.returncode != 0:
        raise RuntimeError("Could not save the image description: " + saved.stderr.strip()[-200:])
    _image_cache.pop(node["name"], None)
    return meta


def finish_upload(node: dict, folder: str, spec: UploadSpec, base: dict, source: str) -> dict:
    """Checks a received file (<folder>/<name>.part), turns it into the image and writes its description."""
    done = node_run(node, ["sudo", "sh", "-s", "--", folder, spec.name, spec.kind], input_text=FINISH_UPLOAD, timeout=7200)
    words = done.stdout.strip().splitlines()[-1].split(" ", 2) if done.stdout.strip() else []
    if done.returncode != 0 or not words or words[0] != "OK":
        node_run(node, ["sudo", "rm", "-f", f"{folder}/{spec.name}.part", f"{folder}/{spec.name}.qcow2", f"{folder}/{spec.name}.iso"])
        detail = done.stdout.strip().splitlines()[-1][6:] if words and words[0] == "ERROR" else done.stderr.strip()[-300:]
        raise RuntimeError(detail or "The file could not be turned into an image.")
    return write_image_meta(node, folder, spec, base, int(words[1]), int(words[2]), source)


# Runs on the node: downloads a web address into a file. Every connection it opens, also after a redirect and
# whatever a name resolves to at that moment, is refused when it would go to the node itself or to a link-local
# address (where cloud metadata services listen).
FETCH_FILE = r'''
import ipaddress, os, socket, sys, urllib.error, urllib.parse, urllib.request
folder, part, url = sys.argv[1:4]
lookup = socket.getaddrinfo

def checked(host, *args, **kwargs):
    found = lookup(host, *args, **kwargs)
    for item in found:
        ip = ipaddress.ip_address(str(item[4][0]).split("%")[0])
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast:
            raise OSError("%s leads to the node itself or to a link-local address, which is not allowed" % host)
    return found

socket.getaddrinfo = checked

class Redirects(urllib.request.HTTPRedirectHandler):
    max_redirections = 8
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme not in ("http", "https"):
            raise urllib.error.URLError("redirected to an address that is not http or https")
        return super().redirect_request(req, fp, code, msg, headers, newurl)

try:
    os.makedirs(folder, exist_ok=True)
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (image download)", "Accept": "*/*"})
    with urllib.request.build_opener(Redirects).open(request, timeout=60) as answer, open(part, "wb") as out:
        while True:
            block = answer.read(1 << 20)
            if not block:
                break
            out.write(block)
except Exception as exc:
    reason = getattr(exc, "reason", None) or exc
    sys.stderr.write(" ".join(str(reason).split())[:280] + "\n")
    sys.exit(1)
'''


def fetch_upload(job: dict, node: dict, folder: str, spec: UploadSpec, base: dict):
    """Background job: download an image or ISO on the node itself, then register it."""
    acting_user.set(job.get("by") or "")           # this runs in its own thread: carry over who asked for it
    log, part = job["log"].append, f"{folder}/{spec.name}.part"
    stop = threading.Event()

    def progress():                                    # one line that grows while the download runs
        log("Downloading ...")
        while not stop.wait(8):
            size = node_run(node, ["sudo", "stat", "-c", "%s", part]).stdout.strip()
            if size.isdigit():
                job["log"][-1] = f"Downloading ... {int(size) / 1024 ** 2:,.0f} MB so far"

    try:
        watcher = threading.Thread(target=progress, daemon=True)
        watcher.start()
        got = node_run(node, ["sudo", "python3", "-", folder, part, spec.url], input_text=FETCH_FILE, timeout=6 * 3600)
        stop.set()
        watcher.join(timeout=15)
        if got.returncode != 0:
            node_run(node, ["sudo", "rm", "-f", part])
            raise RuntimeError("The download failed: " + (got.stderr.strip().splitlines() or ["unknown error"])[-1][-300:])
        log("Checking the file ...")
        meta = finish_upload(node, folder, spec, base, spec.url)
        log(f"Image '{spec.name}' is ready ({meta['size_mb']:,} MB).")
        job["status"] = "done"
    except Exception as exc:                                   # report any failure in the job
        stop.set()
        log(str(exc))
        job["status"] = "failed"
    job["finished"] = time.time()


@app.post("/api/uploads")
def add_upload(body: UploadSpec, node: str, request: Request):
    """Adds an image from a web address (a background job) or from a file already in the storage (at once)."""
    target, folder, base = check_upload(node, body, request.state.user)
    if body.file:
        if not can(request.state.user, "infra.manage"):
            raise HTTPException(403, "Only who manages the nodes can turn a file in the storage into an image.")
        root = storage_path(target, body.storage)
        root = storage_root(target, body.storage or target.get("default_storage") or "default", root)
        path = f"{root}/{body.file}"
        if not SAFE_PATH_RE.match(path) or ".." in path or not path.endswith(IMAGE_FILE_TYPES):
            raise HTTPException(400, "This file cannot be used (unsupported name or type).")
        if (body.kind == "iso") != path.endswith(".iso"):
            raise HTTPException(400, "An .iso file is an ISO installer; other files are disk images.")
        if re.search(r"-(seed|unattend)\.iso$", path):
            raise HTTPException(409, "This is the setup disc of an instance (it can hold passwords) and cannot become an image.")
        if path in disk_owners(connect(target)) and body.kind == "disk":
            raise HTTPException(409, "This file is the disk of an instance and cannot become an image.")
        if any(i["path"] == path for i in custom_images(target)):
            raise HTTPException(409, "This file is already an image.")
        info = node_run(target, ["sudo", "sh", "-c", f"stat -c %s {shlex.quote(path)} && "
                                 + (f"qemu-img info -U --output=json {shlex.quote(path)}" if body.kind == "disk" else "echo '{}'")], timeout=60)
        if info.returncode != 0:
            raise HTTPException(404, "This file does not exist in the storage.")
        size, _newline, detail = info.stdout.partition("\n")
        facts = json.loads(detail)
        if body.kind == "disk" and (facts.get("format") not in ("raw", "qcow2") or linked_image(facts, path)):
            raise HTTPException(409, "This disk depends on another file (it is an instance's disk) or has a format that cannot be used, "
                                     "and cannot become an image.")
        write_image_meta(target, folder, body, base, int(size), int(facts.get("virtual-size", 0)), "file in storage", path)
        return {"ok": True}
    if not body.url or not URL_RE.match(body.url):
        raise HTTPException(400, "Give a web address starting with http:// or https://.")
    try:
        host = urllib.parse.urlsplit(body.url).hostname
    except ValueError:
        host = None
    if blocked_host(host or ""):
        raise HTTPException(400, "This address cannot be used: it points at the node itself or at a link-local address.")
    job = {"id": uuid.uuid4().hex[:12], "name": body.name, "node": node, "image": "image from " + body.url[:80],
           "by": acting_user.get(), "tenant": (body.tenants or [None])[0], "status": "running", "log": [], "started": time.time(), "finished": None}
    jobs[job["id"]] = job
    threading.Thread(target=fetch_upload, args=(job, target, folder, body, base), daemon=True).start()
    return job


@app.post("/api/uploads/file")
async def upload_file(request: Request, node: str, name: str, kind: str = "disk", base: str = "generic-linux", storage: str = "default", os_type: Optional[str] = None):
    """Receives a file from the browser and writes it straight into the storage on the node."""
    spec = UploadSpec(name=name, kind=kind, base=base, storage=storage, os_type=os_type)
    target, folder, base_image = await run_in_threadpool(check_upload, node, spec, request.state.user)
    part = f"{folder}/{name}.part"
    command = f"mkdir -p {shlex.quote(folder)} && cat > {shlex.quote(part)}"
    argv = ["sudo", "sh", "-c", command]
    if target.get("host"):
        argv = ["ssh", *SSH_OPTS, f"{target['user']}@{target['host']}", shlex.join(argv)]
    writer = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL,
                                                  stderr=asyncio.subprocess.PIPE)
    try:
        async for chunk in request.stream():
            writer.stdin.write(chunk)
            await writer.stdin.drain()
        writer.stdin.close()
        problem = (await writer.stderr.read()).decode(errors="replace").strip()
        if await writer.wait() != 0:
            raise RuntimeError(problem[-300:] or "The node could not store the file (is the storage full?).")
        meta = await run_in_threadpool(finish_upload, target, folder, spec, base_image, "uploaded from a browser")
    except Exception as exc:                                   # also a browser that went away mid-upload
        if writer.returncode is None:
            writer.kill()
        await run_in_threadpool(node_run, target, ["sudo", "rm", "-f", part])
        raise HTTPException(400, str(exc) or "The upload was interrupted.")
    return meta


@app.get("/api/pubkey")
def portal_pubkey():
    """Public key of the portal's service account, to authorise on new nodes."""
    for name in ("id_ed25519.pub", "id_rsa.pub"):
        path = Path.home() / ".ssh" / name
        if path.exists():
            return {"key": path.read_text().strip()}
    return JSONResponse({"key": None})


# --------------------------------------------------------- administration ---
# Super administrators only (no entry in ROUTE_PERMS). Two tools: a security check of
# the nodes and the running instances, and rotation of the key the portal reaches nodes with.
SECURITY_FILE = DATA_DIR / "security_report.json"
SEVERITIES = ("high", "medium", "low", "info")
RISKY_PORTS = {16509: "libvirt without encryption", 16514: "libvirt remote access", 2375: "Docker without authentication",
               23: "Telnet", 21: "FTP", 3306: "MySQL", 5432: "PostgreSQL", 6379: "Redis", 27017: "MongoDB", 111: "RPC portmapper"}
LINUX_FACTS = r"""
. /etc/os-release 2>/dev/null; echo "os=$PRETTY_NAME"
echo "kernel=$(uname -r)"
if [ -x /usr/lib/update-notifier/apt-check ]; then echo "updates=$(/usr/lib/update-notifier/apt-check 2>&1)"
elif command -v apt-get >/dev/null; then echo "updates=$(apt-get -s -o Debug::NoLocking=true upgrade 2>/dev/null | grep -c '^Inst');$(apt-get -s -o Debug::NoLocking=true upgrade 2>/dev/null | grep '^Inst' | grep -ci security)"
elif command -v dnf >/dev/null; then echo "updates=$(dnf -q check-update 2>/dev/null | grep -cE '^[A-Za-z0-9]');$(dnf -q check-update --security 2>/dev/null | grep -cE '^[A-Za-z0-9]')"
else echo "updates=?"; fi
[ -f /var/run/reboot-required ] && echo reboot=yes || echo reboot=no
fw=none
if command -v ufw >/dev/null && ufw status 2>/dev/null | grep -q 'Status: active'; then fw=ufw
elif systemctl is-active -q firewalld 2>/dev/null; then fw=firewalld
elif command -v nft >/dev/null && nft list ruleset 2>/dev/null | grep -A2 'hook input' | grep -q 'policy drop'; then fw=nftables
elif command -v iptables >/dev/null && iptables -S INPUT 2>/dev/null | grep -q -- '-P INPUT DROP'; then fw=iptables; fi
echo "firewall=$fw"
echo "listen=$(ss -H -tln 2>/dev/null | awk '{print $4}' | grep -E '^(0\.0\.0\.0|\*|\[::\]):' | sed -E 's/.*:([0-9]+)$/\1/' | sort -un | tr '\n' ' ')"
sshd -T 2>/dev/null | grep -E '^(permitrootlogin|passwordauthentication) ' | sed -e 's/ /=/' -e 's/^/ssh_/'
echo "autoupdate=$( (systemctl is-enabled unattended-upgrades 2>/dev/null || systemctl is-enabled dnf-automatic.timer 2>/dev/null) | head -1)"
echo "libvirt=$(libvirtd --version 2>/dev/null | awk '{print $NF}')"
echo "uptime_days=$(awk '{print int($1/86400)}' /proc/uptime)"
"""
WINDOWS_FACTS = r"""
$ErrorActionPreference = 'SilentlyContinue'
$os = Get-CimInstance Win32_OperatingSystem
"os=$($os.Caption) (build $($os.BuildNumber))"
"firewall_off=$((Get-NetFirewallProfile | Where-Object { -not $_.Enabled } | ForEach-Object Name) -join ',')"
$fix = Get-HotFix | Where-Object InstalledOn | Sort-Object InstalledOn -Descending | Select-Object -First 1
"last_update=$(if ($fix) { $fix.InstalledOn.ToString('yyyy-MM-dd') })"
"rdp_off=$((Get-ItemProperty 'HKLM:\System\CurrentControlSet\Control\Terminal Server').fDenyTSConnections)"
"rdp_nla=$((Get-ItemProperty 'HKLM:\System\CurrentControlSet\Control\Terminal Server\WinStations\RDP-Tcp').UserAuthentication)"
$mp = Get-MpComputerStatus
"defender=$(if ($mp) { $mp.RealTimeProtectionEnabled } else { 'absent' })"
"listen=$((Get-NetTCPConnection -State Listen | Where-Object { $_.LocalAddress -in '0.0.0.0','::' } | Select-Object -ExpandProperty LocalPort -Unique | Sort-Object) -join ' ')"
"uptime_days=$([int]((Get-Date) - $os.LastBootUpTime).TotalDays)"
"""
_scan = {"running": False}


def facts(text: str) -> dict:
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


def ports(value: str) -> list:
    return [int(p) for p in (value or "").split() if p.isdigit()]


def linux_findings(add, f: dict, guest: bool):
    """Findings shared by Linux nodes and Linux instances. add(severity, title, detail, fix)."""
    counts = (f.get("updates") or "").split(";")
    if len(counts) == 2 and counts[0].strip().isdigit() and counts[1].strip().isdigit():
        total, security = int(counts[0]), int(counts[1])
        if security:
            add("high", f"{security} security updates are waiting", f"{total} packages can be updated, {security} of them fix security problems.",
                "Install the updates (apt upgrade / dnf upgrade) and restart if asked.")
        elif total:
            add("low", f"{total} package updates are waiting", "None is marked as a security fix.", "Install the updates when convenient.")
        else:
            add("info", "Packages are up to date", "No updates are waiting.", "")
    else:
        add("low", "Could not count waiting updates", f"The update check gave: {f.get('updates', 'nothing')[:120]}", "Check for updates by hand.")
    if f.get("reboot") == "yes":
        add("medium", "A restart is needed to finish updates", "Updates (often a new kernel) were installed but are not active yet.", "Restart at a convenient time.")
    if f.get("ssh_permitrootlogin") == "yes":
        add("high", "root can sign in over SSH with a password", "PermitRootLogin is 'yes'.", "Set PermitRootLogin to 'prohibit-password' or 'no' in sshd_config.")
    if f.get("ssh_passwordauthentication") == "yes":
        add("medium" if not guest else "low", "SSH accepts passwords", "Password sign-in invites guessing attacks; keys are safer.",
            "Set PasswordAuthentication to 'no' once every user has a key.")
    if not (f.get("autoupdate") or "").startswith("enabled"):
        add("low", "Automatic security updates are off", "Security fixes are only installed when someone does it by hand.",
            "Enable unattended-upgrades (Debian/Ubuntu) or dnf-automatic (RHEL family).")
    days = f.get("uptime_days", "")
    if days.isdigit() and int(days) > 120:
        add("low", f"Running for {days} days without a restart", "Kernel fixes only take effect after a restart.", "Plan a restart.")


def scan_node(node: dict) -> list:
    out = []
    add = lambda severity, title, detail, fix: out.append({"target": node["name"], "kind": "node", "severity": severity, "title": title, "detail": detail, "fix": fix})
    try:
        run = node_run(node, ["sudo", "sh", "-s"], input_text=LINUX_FACTS, timeout=180)
    except subprocess.TimeoutExpired:
        add("medium", "The node did not answer the check in time", "The security check could not be completed.", "Check that the node is reachable and not overloaded.")
        return out
    f = facts(run.stdout)
    if not f.get("kernel"):
        add("medium", "The node could not be checked", (run.stderr.strip() or "No answer.")[-200:], "Check that the node is online and the portal's key works there.")
        return out
    add("info", f.get("os") or "Unknown system", f"Kernel {f.get('kernel')}, libvirt {f.get('libvirt') or 'unknown'}, up {f.get('uptime_days', '?')} days.", "")
    linux_findings(add, f, guest=False)
    open_ports = ports(f.get("listen"))
    for port in open_ports:
        if port in RISKY_PORTS:
            add("high", f"Port {port} ({RISKY_PORTS[port]}) is open to the network", "This service listens on every address of the node.", "Close it or bind it to a management address only.")
        if 5900 <= port <= 5999:
            add("high", f"A console port ({port}) is open to the network", "Instance consoles (VNC) should listen on the node itself only.", "Set the instance's display to listen on 127.0.0.1.")
    if f.get("firewall") == "none":
        add("medium", "No firewall is active on the node", "Every listening port is reachable from the network: " + (", ".join(map(str, open_ports)) or "none found") + ".",
            "Turn on a firewall (ufw or firewalld) that allows only SSH, the portal and what the instances need.")
    else:
        add("info", f"Firewall active ({f['firewall']})", "Listening ports: " + (", ".join(map(str, open_ports)) or "none") + ".", "")
    if not node.get("host"):
        add("medium", "The portal is served without encryption (http)", "Passwords and session cookies cross the network in clear text.",
            "Put the portal behind HTTPS (a reverse proxy with a certificate).")
    return out


def scan_vm(node: dict, dom) -> list:
    name, out = dom.name(), []
    add = lambda severity, title, detail, fix: out.append({"target": name, "kind": "instance", "node": node["name"], "severity": severity, "title": title, "detail": detail, "fix": fix})
    family = vm_family(dom)
    firewall = get_firewall(node["name"], name)
    groups = load_json(GROUPS_FILE, {})
    rules = [r for r in list(firewall["rules"]) + [r for g in firewall["groups"] for r in group_rules(groups.get(g) or {"outbound_set": True})]
             if r.get("direction", "in") == "in"]
    if not firewall["enabled"]:
        add("medium", "No portal firewall on this instance", "All inbound traffic reaches the instance.", "Set up the firewall on the instance's Security tab.")
    for rule in rules:
        anyone = rule.get("source") in ("0.0.0.0/0", "", None)
        low, high = rule.get("port_from"), rule.get("port_to") or rule.get("port_from")
        if anyone and rule.get("protocol") == "all":
            add("high", "The firewall allows everything from anywhere", "A rule opens all protocols and ports to 0.0.0.0/0.", "Replace it with rules for the ports that are needed.")
        elif anyone and low is not None and any(low <= p <= high for p in (22, 3389)):
            add("low", f"{'SSH' if low <= 22 <= high else 'Remote Desktop'} is open to every address", "Administration ports attract password guessing.",
                "Limit the rule's source to your office or VPN range.")
        elif anyone and low is not None and high - low > 1000:
            add("medium", f"A wide port range ({low}-{high}) is open to every address", "Large ranges expose services nobody meant to publish.", "Open only the ports in use.")
    try:
        f = facts(guest_script(dom, family, WINDOWS_FACTS if family == "windows" else LINUX_FACTS, wait=150))
    except HTTPException as exc:
        add("low", "The inside of the instance could not be checked", str(exc.detail)[:200], "The guest agent must be running in the instance (it is on instances the portal created).")
        return out
    add("info", f.get("os") or "Unknown system", f"Up {f.get('uptime_days', '?')} days." + (f" Kernel {f['kernel']}." if f.get("kernel") else ""), "")
    exposed = [p for p in ports(f.get("listen")) if p in RISKY_PORTS]
    if family == "windows":
        if f.get("firewall_off"):
            add("high" if not firewall["enabled"] else "medium", "Windows Firewall is off", f"Disabled for: {f['firewall_off']}.", "Turn Windows Firewall on for all profiles.")
        if f.get("defender") == "False":
            add("medium", "Antivirus real-time protection is off", "Microsoft Defender is installed but not protecting in real time.", "Turn real-time protection on, or install your EDR agent.")
        if f.get("rdp_off") == "0" and f.get("rdp_nla") == "0":
            add("medium", "Remote Desktop accepts connections without Network Level Authentication", "Sign-in is shown before the user is verified.", "Require Network Level Authentication for Remote Desktop.")
        last = f.get("last_update") or ""
        try:
            age = int((time.time() - time.mktime(time.strptime(last, "%Y-%m-%d"))) / 86400)
            if age > 60:
                add("high" if age > 180 else "medium", f"No Windows update installed for {age} days", f"The newest installed update is from {last}.", "Run Windows Update.")
            else:
                add("info", "Windows updates are recent", f"The newest installed update is from {last}.", "")
        except ValueError:
            add("low", "Could not tell when Windows was last updated", "No installed update was reported.", "Check Windows Update by hand.")
    else:
        linux_findings(add, f, guest=True)
        if f.get("firewall") == "none" and not firewall["enabled"]:
            add("high", "No firewall at all protects this instance", "Neither the portal firewall nor a firewall inside the instance is active.", "Set up the portal firewall on the Security tab.")
    for port in exposed:
        add("medium", f"Port {port} ({RISKY_PORTS[port]}) listens on every address", "Reachable from the network unless a firewall blocks it.", "Bind the service to a private address or block the port.")
    return out


def run_scan(started_by: str):
    report = {"started": time.time(), "finished": None, "by": started_by, "findings": [], "nodes": 0, "instances": 0, "skipped": 0}
    _scan.update(running=True, report=report)
    try:
        for node in load_nodes():
            report["nodes"] += 1
            report["findings"] += scan_node(node)
            try:
                domains = connect(node).listAllDomains()
            except libvirt.libvirtError:
                continue
            for dom in domains:
                try:
                    if not dom.isActive():
                        report["skipped"] += 1
                        continue
                    report["instances"] += 1
                    report["findings"] += scan_vm(node, dom)
                except Exception as exc:                       # one broken instance must not stop the scan
                    report["findings"].append({"target": dom.name(), "kind": "instance", "node": node["name"], "severity": "low",
                                               "title": "The check of this instance failed", "detail": str(exc)[:200], "fix": ""})
    finally:
        report["findings"].sort(key=lambda x: (SEVERITIES.index(x["severity"]), x["kind"] != "node", x["target"]))
        report["finished"] = time.time()
        save_json(SECURITY_FILE, report)
        _scan["running"] = False


@app.get("/api/admin/activity")
def activity_log(limit: int = 500):
    """The newest entries of the activity log, newest first."""
    lines = []
    for path in (ACTIVITY_FILE.with_suffix(".log.1"), ACTIVITY_FILE):
        if path.exists():
            lines += path.read_text().splitlines()
    entries = []
    for line in reversed(lines[-max(1, min(limit, 5000)):]):
        try:
            entries.append(json.loads(line))
        except ValueError:
            pass
    return entries


@app.get("/api/admin/security")
def security_report():
    report = _scan.get("report") if _scan["running"] else load_json(SECURITY_FILE, None)
    return {"running": _scan["running"], "report": report}


@app.post("/api/admin/security/scan")
def start_security_scan(request: Request):
    if _scan["running"]:
        raise HTTPException(409, "A check is already running.")
    _scan["running"] = True
    threading.Thread(target=run_scan, args=(request.state.user["user"],), daemon=True).start()
    return {"ok": True}


def remote_ssh(node: dict, command: str, key: Optional[Path] = None, timeout: int = 30):
    """Runs a command on a remote node, optionally with one specific key only."""
    argv = ["ssh", *SSH_OPTS] + (["-i", str(key), "-o", "IdentitiesOnly=yes"] if key else []) + [f"{node['user']}@{node['host']}", command]
    return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)


@app.get("/api/admin/ssh-key")
def ssh_key_info():
    key = portal_key()
    if key is None:
        return {"exists": False, "nodes": []}
    public = key.with_name(key.name + ".pub").read_text().strip()
    fingerprint, kind = key_fingerprint(public)
    return {"exists": True, "fingerprint": fingerprint, "type": kind, "public": public,
            "created": time.strftime("%Y-%m-%d %H:%M", time.localtime(key.stat().st_mtime)),
            "nodes": [n["name"] for n in load_nodes() if n.get("host")]}


@app.post("/api/admin/ssh-key/rotate")
def rotate_ssh_key():
    """Replaces the key the portal reaches other nodes with. The new key is installed and proven on every
    node before the old one is taken away, so a failure part-way leaves every node reachable."""
    ssh_dir = Path.home() / ".ssh"
    old = portal_key()
    if old is None:
        raise HTTPException(500, "The portal has no SSH key yet. Re-run the portal installer on the controller.")
    remotes = [n for n in load_nodes() if n.get("host")]
    with launch_lock:                              # no launches towards other nodes in the middle of a key change
        unreachable = []
        for node in remotes:
            try:
                if remote_ssh(node, "true").returncode != 0:
                    unreachable.append(node["name"])
            except subprocess.TimeoutExpired:
                unreachable.append(node["name"])
        if unreachable:
            raise HTTPException(409, "These nodes cannot be reached now, so their key cannot be changed: " + ", ".join(unreachable)
                                     + ". Bring them online (or remove them from the portal) and try again. Nothing was changed.")
        fresh = ssh_dir / "id_ed25519.next"
        for leftover in (fresh, fresh.with_name(fresh.name + ".pub")):
            leftover.unlink(missing_ok=True)
        made = subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "kvm-portal", "-f", str(fresh)], capture_output=True, text=True, timeout=20)
        if made.returncode != 0:
            raise HTTPException(500, "Could not create a new key: " + made.stderr.strip()[:200])
        new_public = fresh.with_name(fresh.name + ".pub").read_text().strip()
        old_public = old.with_name(old.name + ".pub").read_text().strip()
        remove_new = f"sed -i '\\|{new_public.split()[1]}|d' ~/.ssh/authorized_keys"
        done = []
        for node in remotes:                       # 1. add the new key next to the old one and prove it works
            ok = remote_ssh(node, authorize_command(new_public)).returncode == 0 and remote_ssh(node, "true", key=fresh).returncode == 0
            if not ok:
                for undo in done + [node]:
                    remote_ssh(undo, remove_new)
                for leftover in (fresh, fresh.with_name(fresh.name + ".pub")):
                    leftover.unlink(missing_ok=True)
                raise HTTPException(502, f"The new key could not be installed on {node['name']}. Nothing was changed; the old key is still in use.")
            done.append(node)
        stamp = time.strftime("%Y%m%d-%H%M%S")     # 2. switch the portal to the new key; the old one is kept aside, not deleted
        old.rename(ssh_dir / f"{old.name}.replaced-{stamp}")
        old.with_name(old.name + ".pub").rename(ssh_dir / f"{old.name}.replaced-{stamp}.pub")
        fresh.rename(ssh_dir / "id_ed25519")
        fresh.with_name(fresh.name + ".pub").rename(ssh_dir / "id_ed25519.pub")
        with _conn_lock:                           # connections opened with the old key are dropped
            for name in [n["name"] for n in remotes]:
                conn = _conns.pop(name, None)
                try:
                    if conn is not None:
                        conn.close()
                except libvirt.libvirtError:
                    pass
        results = []
        for node in remotes:                       # 3. take the old key off every node
            gone = remote_ssh(node, f"sed -i '\\|{old_public.split()[1]}|d' ~/.ssh/authorized_keys").returncode == 0
            results.append({"node": node["name"], "new_key": True, "old_key_removed": gone})
    fingerprint, _kind = key_fingerprint(new_public)
    return {"fingerprint": fingerprint, "nodes": results, "old_key_kept_as": f"~/.ssh/{old.name}.replaced-{stamp}"}


# ---------------------------------------------------------------- console ---
def console_screen(node_name: str, vm_name: str) -> dict:
    """The screen of an instance that a browser can show: VNC (what the portal gives its own instances) or
    SPICE (what virt-manager usually gives). {"kind", "port", "password"}; port is 0 while it is not running."""
    _node, dom = lookup(node_name, vm_name)
    root = ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_SECURE))
    for kind in ("vnc", "spice"):
        screen = root.find(f"devices/graphics[@type='{kind}']")
        if screen is not None:
            port = int(screen.get("port") or -1)
            if kind == "spice" and port <= 0 and int(screen.get("tlsPort") or -1) > 0:
                raise HTTPException(409, "This instance's SPICE screen accepts encrypted connections only, which the browser console cannot make.")
            return {"kind": kind, "port": max(port, 0), "password": bool(screen.get("passwd"))}
    raise HTTPException(409, "This instance has no screen (it was made without one).")


def vnc_port(node_name: str, vm_name: str) -> int:
    port = console_screen(node_name, vm_name)["port"]
    if port <= 0:
        raise HTTPException(409, "The VM is not running or has no console.")
    return port


@app.get("/api/vms/{node_name}/{vm_name}/console-kind")
def console_kind(node_name: str, vm_name: str):
    screen = console_screen(node_name, vm_name)
    return {"kind": screen["kind"], "running": screen["port"] > 0, "password": screen["password"]}


@app.websocket("/api/console/{node_name}/{vm_name}")
async def console(ws: WebSocket, node_name: str, vm_name: str):
    origin = ws.headers.get("origin")
    own = {(ws.headers.get(h) or "").lower() for h in ("host", "x-forwarded-host")} - {""}
    if origin and urllib.parse.urlsplit(origin).netloc.lower() not in own:      # opened by a page of another site
        await ws.close(code=1008)
        return
    user = profile(session_user(ws.cookies.get(COOKIE)))
    # the console needs the same right and scope as seeing an instance's login details
    if user is None or await run_in_threadpool(check_access, user, "GET",
                                               f"/api/vms/{node_name}/{vm_name}/credentials", None):
        await ws.close(code=1008)
        return
    try:
        port = await asyncio.to_thread(vnc_port, node_name, vm_name)
        node = get_node(node_name)
    except HTTPException:
        await ws.close(code=1011)
        return
    await ws.accept(subprotocol="binary" if "binary" in ws.scope.get("subprotocols", []) else None)

    proc = None
    if node.get("host"):       # remote node: tunnel the VNC stream through ssh
        proc = await asyncio.create_subprocess_exec(
            "ssh", *SSH_OPTS, f"{node['user']}@{node['host']}", "nc", "127.0.0.1", str(port),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        reader, writer = proc.stdout, proc.stdin
    else:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)

    async def browser_to_vm():
        while True:
            writer.write(await ws.receive_bytes())
            await writer.drain()

    async def vm_to_browser():
        while True:
            data = await reader.read(65536)
            if not data:
                return
            await ws.send_bytes(data)

    tasks = [asyncio.create_task(browser_to_vm()), asyncio.create_task(vm_to_browser())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        writer.close()
        if proc is not None:
            proc.terminate()
        try:
            await ws.close()
        except Exception:      # browser already gone
            pass


# --------------------------------------------------------------- branding ---
# The logo shown on the sign-in page, in the header and on the browser tab. A super administrator can
# replace it; the picture is kept with the portal's data, so it survives updates of the portal.
LOGO_TYPES = {"png": (b"\x89PNG\r\n\x1a\n", "image/png"), "jpg": (b"\xff\xd8\xff", "image/jpeg"),
              "gif": (b"GIF8", "image/gif"), "webp": (b"RIFF", "image/webp")}
MAX_LOGO_BYTES = 2 * 1024 * 1024


DEFAULT_TITLE = "VM Manager"
BRANDING_FILE = DATA_DIR / "branding.json"
MAX_TITLE = 60


def portal_title() -> str:
    """The name shown in the header, on the browser tab, on the sign-in page and under alert messages."""
    title = load_json(BRANDING_FILE, {}).get("title")
    return title if isinstance(title, str) and title.strip() else DEFAULT_TITLE


def custom_logo() -> Optional[Path]:
    return next((DATA_DIR / f"logo.{ext}" for ext in LOGO_TYPES if (DATA_DIR / f"logo.{ext}").exists()), None)


@app.get("/logo.png")
def serve_logo():
    """The current logo: the uploaded one, or the one that came with the portal. (The address stays the same.)"""
    path = custom_logo()
    if path is None:
        return FileResponse(ROOT / "frontend" / "logo.png", media_type="image/png", headers={"Cache-Control": "no-cache"})
    return FileResponse(path, media_type=LOGO_TYPES[path.suffix[1:]][1], headers={"Cache-Control": "no-cache"})


@app.get("/api/admin/logo")
def logo_info():
    path = custom_logo()
    return {"custom": path is not None, "changed": time.strftime("%Y-%m-%d %H:%M", time.localtime(path.stat().st_mtime)) if path else None,
            "size_kb": round(path.stat().st_size / 1024) if path else None,
            "title": portal_title(), "title_default": DEFAULT_TITLE, "title_custom": portal_title() != DEFAULT_TITLE, "title_max": MAX_TITLE}


class PortalTitle(BaseModel):
    title: str = ""                            # empty = back to the title that came with the portal


@app.put("/api/admin/title")
def change_title(body: PortalTitle):
    title = " ".join(body.title.split())
    if len(title) > MAX_TITLE or any(ord(ch) < 32 or ch in "<>" for ch in title):
        raise HTTPException(400, f"The title can have up to {MAX_TITLE} characters, without < or >.")
    with _data_lock:
        saved = load_json(BRANDING_FILE, {})
        if title and title != DEFAULT_TITLE:
            saved["title"] = title
        else:
            saved.pop("title", None)
        save_json(BRANDING_FILE, saved)
    return {"ok": True, "title": portal_title()}


@app.post("/api/admin/logo")
async def upload_logo(request: Request):
    data = b""
    async for chunk in request.stream():
        data += chunk
        if len(data) > MAX_LOGO_BYTES:
            raise HTTPException(400, "The picture is too large (2 MB at most).")
    kind = next((ext for ext, (magic, _mime) in LOGO_TYPES.items() if data.startswith(magic)
                 and (ext != "webp" or data[8:12] == b"WEBP")), None)
    if kind is None:
        raise HTTPException(400, "Use a PNG, JPEG, WebP or GIF picture.")
    for ext in LOGO_TYPES:
        (DATA_DIR / f"logo.{ext}").unlink(missing_ok=True)
    (DATA_DIR / f"logo.{kind}").write_bytes(data)
    return {"ok": True, "type": kind, "size_kb": round(len(data) / 1024)}


@app.delete("/api/admin/logo")
def reset_logo():
    for ext in LOGO_TYPES:
        (DATA_DIR / f"logo.{ext}").unlink(missing_ok=True)
    return {"ok": True}


import hardware  # noqa: E402  (the Hardware section: physical servers through their iDRAC; it uses what is defined above)

app.include_router(hardware.router)

import monitor  # noqa: E402  (looks at servers and nodes in the background and keeps their history)

app.include_router(monitor.router)

import alerts  # noqa: E402  (alert rules and notification channels; evaluated after every look of the monitor)

app.include_router(alerts.router)

import archive  # noqa: E402  (daily export of logs and history to S3-compatible storage, and reading old history back)

app.include_router(archive.router)

import accounts  # noqa: E402  (self sign-up, e-mail verification and approval of new customer accounts)
import clusters                                   # noqa: E402  Kubernetes clusters (VMs on Kubernetes)
app.include_router(clusters.router)
import k8svms                                     # noqa: E402  VMs on Kubernetes for customers
app.include_router(k8svms.router)

app.include_router(accounts.router)

if SPICE_DIR.is_dir():
    app.mount("/spice", StaticFiles(directory=str(SPICE_DIR)), name="spice")
if NOVNC_DIR.is_dir():
    app.mount("/novnc", StaticFiles(directory=str(NOVNC_DIR)), name="novnc")
app.mount("/", StaticFiles(directory=str(ROOT / "frontend"), html=True), name="frontend")
