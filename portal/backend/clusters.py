"""Kubernetes clusters: the second service of VM Manager (VMs on Kubernetes, with KubeVirt).

A cluster is either *built* by the portal on ordinary Linux servers (RKE2: three or more masters and any workers,
installed over SSH like the KVM nodes are managed) or *registered* from an existing kubeconfig. Afterwards the portal
talks to the cluster's API directly: health, nodes, versions, cordon and drain, KubeVirt / CDI / Longhorn installs
and upgrades, Kubernetes upgrades one node at a time (built clusters), a browser of every object with YAML editing,
and a command console on a master for super administrators. Every change is written to the activity log.

Credentials (the kubeconfig) are kept in the portal's data folder, readable only by the portal.
"""
import base64
import http.client
import json
import re
import secrets
import shlex
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

import app as core

try:
    import yaml                              # python3-yaml: kubeconfig files and YAML editing
except ImportError:                          # the page then accepts JSON only
    yaml = None

def _in_reach(request: Request):
    """Every /api/clusters/{name}/... call: the cluster's region must be within the user's reach."""
    name, user = request.path_params.get("name"), getattr(request.state, "user", None)
    if name and user and name != "build":
        match = [c for c in load() if c["name"] == name]
        if match and not k8s_visible(user, match[0]["region"]):
            raise HTTPException(404, "There is no such cluster.")


router = APIRouter(dependencies=[Depends(_in_reach)])
CLUSTERS_FILE = core.DATA_DIR / "clusters.json"
SECRETS_DIR = core.DATA_DIR / "clusters"
SECRETS_DIR.mkdir(mode=0o700, exist_ok=True)
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,29}$")
HOST_RE = core.HOST_RE
RKE2_KUBECTL = "/var/lib/rancher/rke2/bin/kubectl --kubeconfig /etc/rancher/rke2/rke2.yaml"
COMPONENTS = {      # what the portal installs on a cluster, with where each release's manifests are
    "kubevirt": {"label": "KubeVirt", "repo": "kubevirt/kubevirt", "namespace": "kubevirt",
                 "files": ["kubevirt-operator.yaml", "kubevirt-cr.yaml"]},
    "cdi": {"label": "CDI (disk images)", "repo": "kubevirt/containerized-data-importer", "namespace": "cdi",
            "files": ["cdi-operator.yaml", "cdi-cr.yaml"]},
    "longhorn": {"label": "Longhorn (VM disks)", "repo": "longhorn/longhorn", "namespace": "longhorn-system", "files": None},
}
_lock = threading.RLock()
_logs: dict = {}                             # cluster name -> {"task", "status", "lines", "started", "finished"}
_cache: dict = {}                            # cluster name -> (time, summary)

core.ROUTE_PERMS[:0] = [
    ("GET", r"/api/clusters", "infra.manage"),
    ("GET", r"/api/clusters/[^/]+", "infra.manage"),
    ("GET", r"/api/clusters/[^/]+/(log|versions|api-resources)", "infra.manage"),
    ("*", r"/api/clusters/[^/]+/(raw|apply|console)(/.*)?", "superadmin-only"),       # the developer tools
    ("*", r"/api/clusters(/.*)?", "infra.manage"),
]
core.ACTIVITY_RULES[:0] = [
    ("POST", r"/api/clusters", lambda g, b: ("Registered Kubernetes cluster", f"{b.get('name')} in {b.get('region')}")),
    ("POST", r"/api/clusters/build", lambda g, b: ("Building Kubernetes cluster", f"{b.get('name')} in {b.get('region')} on {', '.join(h.get('host', '') for h in b.get('hosts') or [])}")),
    ("DELETE", r"/api/clusters/(?P<c>[^/]+)", lambda g, b: ("Removed Kubernetes cluster from the portal", g["c"])),
    ("POST", r"/api/clusters/(?P<c>[^/]+)/nodes/(?P<n>[^/]+)/(?P<a>cordon|uncordon|drain)", lambda g, b: (f"Kubernetes node {g['a']}", f"{g['n']} in {g['c']}")),
    ("POST", r"/api/clusters/(?P<c>[^/]+)/add-hosts", lambda g, b: ("Adding servers to Kubernetes cluster", f"{g['c']}: {', '.join(h.get('host', '') for h in b.get('hosts') or [])}")),
    ("POST", r"/api/clusters/(?P<c>[^/]+)/components/(?P<x>[^/]+)", lambda g, b: ("Installing or upgrading on Kubernetes", f"{g['x']} {b.get('version')} on {g['c']}")),
    ("POST", r"/api/clusters/(?P<c>[^/]+)/upgrade", lambda g, b: ("Upgrading Kubernetes", f"{g['c']} to {b.get('version')}")),
    ("POST", r"/api/clusters/(?P<c>[^/]+)/apply", lambda g, b: ("Applied YAML on Kubernetes", g["c"])),
    ("DELETE", r"/api/clusters/(?P<c>[^/]+)/raw", lambda g, b: ("Deleted Kubernetes object", g["c"])),
    ("POST", r"/api/clusters/(?P<c>[^/]+)/console", lambda g, b: ("Ran a command on Kubernetes", f"{g['c']}: {str(b.get('command'))[:150]}")),
]


# ----------------------------------------------------------------- store ---
def k8s_visible(user: dict, region: str, tenant: Optional[str] = None) -> bool:
    """Whether a cluster (or a VM on it) of this region and tenant is within the user's reach."""
    return "k8s" in user.get("services", []) and core.allowed(user["regions"], region) and (tenant is None or core.allowed(user["tenants"], tenant))


def load() -> list:
    return core.load_json(CLUSTERS_FILE, [])


def save(items: list):
    core.save_json(CLUSTERS_FILE, items)


def find(name: str) -> dict:
    for c in load():
        if c["name"] == name:
            return c
    raise HTTPException(404, "There is no cluster with that name.")


def update(name: str, **changes):
    with _lock:
        items = load()
        for c in items:
            if c["name"] == name:
                c.update(changes)
        save(items)


def kubeconfig_path(name: str) -> Path:
    return SECRETS_DIR / f"{name}.kubeconfig"


def write_secret(path: Path, text: str):
    path.touch(mode=0o600, exist_ok=True)
    path.chmod(0o600)
    path.write_text(text)


# --------------------------------------------------- kubernetes API client ---
def parse_kubeconfig(text: str) -> dict:
    """The server, CA and credentials of the current context of a kubeconfig (YAML or JSON)."""
    try:
        data = yaml.safe_load(text) if yaml else json.loads(text)
    except Exception:
        raise HTTPException(400, "That is not a kubeconfig file (it could not be read as YAML).")
    if not isinstance(data, dict) or not data.get("clusters"):
        raise HTTPException(400, "That kubeconfig has no clusters in it.")
    context_name = data.get("current-context")
    contexts = {c["name"]: c.get("context", {}) for c in data.get("contexts") or [] if isinstance(c, dict) and "name" in c}
    context = contexts.get(context_name) or (next(iter(contexts.values())) if contexts else {})
    clusters = {c["name"]: c.get("cluster", {}) for c in data["clusters"] if isinstance(c, dict) and "name" in c}
    users = {u["name"]: u.get("user", {}) for u in data.get("users") or [] if isinstance(u, dict) and "name" in u}
    if not clusters or not isinstance(context, dict):
        raise HTTPException(400, "That kubeconfig has no usable cluster entry.")
    cluster = clusters.get(context.get("cluster")) or next(iter(clusters.values()))
    user = users.get(context.get("user")) or (next(iter(users.values())) if users else {})
    if not isinstance(cluster, dict) or not isinstance(user, dict):
        raise HTTPException(400, "That kubeconfig has no usable cluster entry.")
    server = str(cluster.get("server") or "")
    if not re.match(r"^https://[A-Za-z0-9.\-\[\]:]+(/.*)?$", server):
        raise HTTPException(400, "The kubeconfig's server must be an https:// address.")
    out = {"server": server.rstrip("/"), "insecure": bool(cluster.get("insecure-skip-tls-verify"))}
    try:
        if cluster.get("certificate-authority-data"):
            out["ca"] = base64.b64decode(cluster["certificate-authority-data"], validate=True).decode()
        if user.get("token"):
            out["token"] = str(user["token"])
        if user.get("client-certificate-data") and user.get("client-key-data"):
            out["cert"] = base64.b64decode(user["client-certificate-data"], validate=True).decode()
            out["key"] = base64.b64decode(user["client-key-data"], validate=True).decode()
    except (ValueError, TypeError):
        raise HTTPException(400, "The kubeconfig's certificate or key data is not valid base64.")
    if not out.get("token") and not out.get("cert"):
        raise HTTPException(400, "The kubeconfig must carry its credentials inside it (a token, or client certificate and key data); "
                                 "files and exec plugins cannot be used by the portal.")
    return out


_contexts: dict = {}


def connection(name: str) -> dict:
    path = kubeconfig_path(name)
    if not path.exists():
        raise HTTPException(409, "The portal has no credentials for this cluster yet.")
    stamp_ = path.stat().st_mtime
    cached = _contexts.get(name)
    if cached and cached[0] == stamp_:
        return cached[1]
    info = parse_kubeconfig(path.read_text())
    try:
        ctx = ssl.create_default_context(cadata=info.get("ca")) if info.get("ca") else ssl.create_default_context()
        if info.get("insecure"):
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        if info.get("cert"):
            cert, key = SECRETS_DIR / f"{name}.crt", SECRETS_DIR / f"{name}.key"
            write_secret(cert, info["cert"])
            write_secret(key, info["key"])
            ctx.load_cert_chain(str(cert), str(key))
    except (ssl.SSLError, ValueError, OSError) as err:
        raise HTTPException(400, f"The kubeconfig's certificates could not be used: {err}")
    conn = {"server": info["server"], "token": info.get("token"), "ctx": ctx}
    _contexts[name] = (stamp_, conn)
    return conn


def kube(name: str, method: str, path: str, body=None, content_type: str = "application/json", timeout: int = 20, raw: bool = False):
    """One call to the cluster's API. Answers the decoded JSON (or text with raw=True)."""
    conn = connection(name)
    data = None if body is None else (body if isinstance(body, (bytes, str)) else json.dumps(body))
    if isinstance(data, str):
        data = data.encode()
    req = urllib.request.Request(conn["server"] + path, data=data, method=method)
    if conn["token"]:
        req.add_header("Authorization", "Bearer " + conn["token"])
    req.add_header("Accept", "application/json, */*")
    if data is not None:
        req.add_header("Content-Type", content_type)
    try:
        with urllib.request.urlopen(req, context=conn["ctx"], timeout=timeout) as res:
            text = res.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", "replace")
        try:
            detail = json.loads(detail).get("message") or detail
        except ValueError:
            pass
        raise HTTPException(err.code if err.code in (400, 403, 404, 409, 422) else 502, f"Kubernetes: {detail[:400]}")
    except (urllib.error.URLError, OSError, ssl.SSLError) as err:
        raise HTTPException(502, f"The cluster's API did not answer: {getattr(err, 'reason', err)}")
    except (http.client.InvalidURL, ValueError) as err:
        raise HTTPException(400, f"That API path cannot be used: {err}")
    if raw:
        return text
    try:
        return json.loads(text) if text.strip() else {}
    except ValueError:
        raise HTTPException(502, "The cluster's API answered with something that is not JSON.")


def quantity(value) -> float:
    """Kubernetes quantity (cpu or memory) as a number: cores, or bytes."""
    text = str(value or "0")
    units = {"Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40, "K": 1e3, "M": 1e6, "G": 1e9, "T": 1e12, "m": 1e-3, "n": 1e-9, "u": 1e-6}
    for unit, factor in units.items():
        if text.endswith(unit):
            return float(text[: -len(unit)]) * factor
    try:
        return float(text)
    except ValueError:
        return 0.0


# ------------------------------------------------------------- summaries ---
def node_view(n: dict) -> dict:
    meta, status, spec = n.get("metadata", {}), n.get("status", {}), n.get("spec", {})
    labels = meta.get("labels", {})
    roles = sorted({k.split("/", 1)[1] for k in labels if k.startswith("node-role.kubernetes.io/") and "/" in k} - {""})
    conditions = {c["type"]: c for c in status.get("conditions", [])}
    ready = conditions.get("Ready", {}).get("status") == "True"
    problems = [c["type"] for t, c in conditions.items() if t != "Ready" and c.get("status") == "True"]
    address = next((a["address"] for a in status.get("addresses", []) if a.get("type") == "InternalIP"), "")
    info = status.get("nodeInfo", {})
    cap = status.get("capacity", {})
    return {"name": meta.get("name"), "roles": roles or ["worker"], "master": any(r in ("master", "control-plane", "etcd") for r in roles),
            "ready": ready, "problems": problems, "unschedulable": bool(spec.get("unschedulable")), "address": address,
            "version": info.get("kubeletVersion", ""), "os": info.get("osImage", ""), "kernel": info.get("kernelVersion", ""),
            "runtime": info.get("containerRuntimeVersion", ""), "cpus": quantity(cap.get("cpu")), "memory_gb": round(quantity(cap.get("memory")) / 2**30, 1),
            "kvm": quantity(cap.get("devices.kubevirt.io/kvm")) > 0,
            "taints": [f"{t.get('key')}={t.get('value', '')}:{t.get('effect')}" for t in spec.get("taints", [])],
            "created": meta.get("creationTimestamp", "")}


def component_versions(name: str) -> dict:
    """Installed versions of KubeVirt, CDI and Longhorn, and the phase of each."""
    out = {}
    for key, path, ver in (("kubevirt", "/apis/kubevirt.io/v1/kubevirts", "observedKubeVirtVersion"),
                           ("cdi", "/apis/cdi.kubevirt.io/v1beta1/cdis", "observedVersion")):
        try:
            items = kube(name, "GET", path).get("items", [])
            out[key] = {"version": items[0].get("status", {}).get(ver, "") if items else "", "phase": items[0].get("status", {}).get("phase", "") if items else "",
                        "installed": bool(items)}
        except HTTPException:
            out[key] = {"installed": False, "version": "", "phase": ""}
    try:
        manager = kube(name, "GET", "/apis/apps/v1/namespaces/longhorn-system/daemonsets/longhorn-manager")
        image = manager["spec"]["template"]["spec"]["containers"][0]["image"]
        ready = manager.get("status", {}).get("numberReady", 0) == manager.get("status", {}).get("desiredNumberScheduled", -1)
        out["longhorn"] = {"installed": True, "version": image.rsplit(":", 1)[-1], "phase": "Deployed" if ready else "Starting"}
    except HTTPException:
        out["longhorn"] = {"installed": False, "version": "", "phase": ""}
    return out


def summary(cluster: dict, fresh: bool = False) -> dict:
    name = cluster["name"]
    cached = _cache.get(name)
    if cached and not fresh and time.time() - cached[0] < 20:
        return cached[1]
    view = dict(cluster)
    try:
        version = kube(name, "GET", "/version", timeout=8)
        nodes = [node_view(n) for n in kube(name, "GET", "/api/v1/nodes").get("items", [])]
        try:
            vms = kube(name, "GET", "/apis/kubevirt.io/v1/virtualmachines").get("items", [])
            running = sum(1 for v in vms if v.get("status", {}).get("printableStatus") == "Running")
        except HTTPException:
            vms, running = [], 0
        view.update({"reachable": True, "version": version.get("gitVersion", ""), "nodes": nodes,
                     "masters": sum(1 for n in nodes if n["master"]), "workers": sum(1 for n in nodes if not n["master"]),
                     "ready": sum(1 for n in nodes if n["ready"]), "cpus": sum(n["cpus"] for n in nodes),
                     "memory_gb": round(sum(n["memory_gb"] for n in nodes), 1), "vms": len(vms), "vms_running": running,
                     "components": component_versions(name)})
    except HTTPException as err:
        view.update({"reachable": False, "error": err.detail, "nodes": []})
    _cache[name] = (time.time(), view)
    return view


# ---------------------------------------------------------- SSH to hosts ---
def ssh(host: dict, command: str, timeout: int = 600, sudo: bool = True) -> subprocess.CompletedProcess:
    """Runs a command on a cluster server as root, through its jump host (bastion) when it has one."""
    line = f"sudo -n sh -c {shlex.quote(command)}" if sudo else command
    jump = ["-J", host["jump"]] if host.get("jump") else []
    return subprocess.run(["ssh", *core.SSH_OPTS, *jump, f"{host['user']}@{host['host']}", line],
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)


class Task:
    """A long job on a cluster (build, join, upgrade, install), with a log shown on the cluster's page."""

    def __init__(self, cluster: str, title: str):
        with _lock:
            current = _logs.get(cluster)
            if current and current["status"] == "running":
                raise HTTPException(409, f"Wait: {current['task']} is still running on this cluster.")
            self.state = _logs[cluster] = {"task": title, "status": "running", "lines": [], "started": time.strftime("%Y-%m-%d %H:%M:%S"), "finished": ""}
        self.cluster = cluster

    def log(self, text: str):
        for line in str(text).splitlines() or [""]:
            self.state["lines"].append(f"{time.strftime('%H:%M:%S')}  {line[:500]}")
        del self.state["lines"][:-600]

    def run(self, host: dict, command: str, what: str, timeout: int = 900) -> str:
        self.log(f"{host['host']}: {what}")
        done = ssh(host, command, timeout=timeout)
        output = (done.stdout + done.stderr).strip()
        if done.returncode != 0:
            tail = "\n".join(output.splitlines()[-15:])
            raise RuntimeError(f"{what} failed on {host['host']} (exit {done.returncode}):\n{tail}")
        return done.stdout

    def finish(self, ok: bool, message: str):
        self.log(message)
        self.state["status"] = "done" if ok else "failed"
        self.state["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _cache.pop(self.cluster, None)


def start(task: Task, work, *args):
    def body():
        try:
            work(task, *args)
        except Exception as err:          # every failure ends up in the log the page shows
            task.finish(False, f"Stopped: {err}")
    threading.Thread(target=body, daemon=True).start()


def check_host(task: Task, host: dict):
    out = task.run(host, "set -e; . /etc/os-release; echo \"$PRETTY_NAME|$(nproc)|$(awk '/MemTotal/{print int($2/1048576)}' /proc/meminfo)|$(ls /dev/kvm 2>/dev/null || echo none)\"",
                   "checking the server (sudo without a password, system, CPU, memory)", timeout=60)
    system, cpus, memory, kvm = (out.strip().splitlines()[-1].split("|") + ["", "", "", ""])[:4]
    task.log(f"{host['host']}: {system}, {cpus} CPUs, {memory} GB memory, KVM {'available' if kvm != 'none' else 'NOT available (VMs will be emulated, slow)'}")
    return kvm != "none"


PREPARE = ("set -e; swapoff -a; sed -i '/\\sswap\\s/s/^/#/' /etc/fstab; "
           "if command -v apt-get >/dev/null; then export DEBIAN_FRONTEND=noninteractive; apt-get update -q >/dev/null; apt-get install -yq curl open-iscsi nfs-common >/dev/null; "
           "elif command -v dnf >/dev/null; then dnf install -yq curl iscsi-initiator-utils nfs-utils >/dev/null; fi; "
           "systemctl enable --now iscsid >/dev/null 2>&1 || true; modprobe iscsi_tcp || true; "
           "mkdir -p /etc/rancher/rke2")


def rke2_config(host: dict, token: str, sans: List[str], server: Optional[str]) -> str:
    sans = sorted(set(sans))
    lines = [f"token: {token}", f"node-name: {host['name']}", "write-kubeconfig-mode: \"0600\""]
    if host["role"] == "master":
        lines += ["tls-san:"] + [f"  - {s}" for s in sans]
    if server:
        lines.append(f"server: https://{server}:9345")
    return "\n".join(lines) + "\n"


def install_rke2(task: Task, host: dict, token: str, sans: List[str], server: Optional[str], version: str):
    config = rke2_config(host, token, sans, server)
    kind = "server" if host["role"] == "master" else "agent"
    pick = f"INSTALL_RKE2_VERSION={shlex.quote(version)}" if "+rke2r" in version else f"INSTALL_RKE2_CHANNEL={shlex.quote(version or 'stable')}"
    task.run(host, f"set -e; printf %s {shlex.quote(config)} > /etc/rancher/rke2/config.yaml; chmod 600 /etc/rancher/rke2/config.yaml; "
                   f"curl -sfL https://get.rke2.io | {pick} INSTALL_RKE2_TYPE={kind} sh - >/dev/null",
             f"installing RKE2 ({kind}, {version or 'stable'})")
    task.run(host, f"systemctl enable rke2-{kind} >/dev/null 2>&1; systemctl restart rke2-{kind}", f"starting rke2-{kind} (several minutes the first time)", timeout=1200)


def wait_ready(task: Task, master: dict, node_name: str, minutes: int = 20):
    deadline = time.time() + minutes * 60
    while time.time() < deadline:
        done = ssh(master, f"{RKE2_KUBECTL} get node {shlex.quote(node_name)} -o jsonpath='{{.status.conditions[?(@.type==\"Ready\")].status}}'", timeout=60)
        if done.returncode == 0 and done.stdout.strip() == "True":
            task.log(f"{node_name} is Ready")
            return
        time.sleep(15)
    raise RuntimeError(f"{node_name} did not become Ready within {minutes} minutes")


def fetch_kubeconfig(task: Task, cluster: str, master: dict):
    text = task.run(master, "cat /etc/rancher/rke2/rke2.yaml", "reading the cluster's credentials", timeout=60)
    text = text.replace("https://127.0.0.1:6443", f"https://{api_address(find(cluster), master)}")
    write_secret(kubeconfig_path(cluster), text)
    _contexts.pop(cluster, None)


def latest_release(repo: str) -> str:
    """Tag of the newest release of a GitHub project (from the portal; the redirect needs no API key)."""
    req = urllib.request.Request(f"https://github.com/{repo}/releases/latest", method="HEAD")
    try:
        with urllib.request.urlopen(req, timeout=20) as res:
            return res.geturl().rstrip("/").rsplit("/", 1)[-1]
    except Exception as err:
        raise HTTPException(502, f"Could not look up the newest release of {repo}: {err}")


def releases(repo: str, count: int = 8) -> List[str]:
    try:
        with urllib.request.urlopen(f"https://api.github.com/repos/{repo}/releases?per_page=30", timeout=20) as res:
            items = json.loads(res.read())
        return [r["tag_name"] for r in items if not r.get("prerelease") and not r.get("draft")][:count]
    except Exception:
        return [latest_release(repo)]


def api_address(cluster: dict, master: dict) -> str:
    """Where the portal reaches the cluster's API: the load balancer address given at build time, or the first master."""
    address = cluster.get("api_address") or master["host"]
    return address if re.search(r":\d+$", address) else f"{address}:6443"


def masters(cluster: dict) -> List[dict]:
    return [h for h in cluster.get("hosts", []) if h["role"] == "master"]


def apply_component(task: Task, cluster: dict, key: str, version: str, kvm: bool = True):
    """Installs or upgrades KubeVirt, CDI or Longhorn by applying that release's manifests (an operator upgrade)."""
    comp = COMPONENTS[key]
    master = masters(cluster)[0] if cluster.get("hosts") else None
    urls = ([f"https://github.com/{comp['repo']}/releases/download/{version}/{f}" for f in comp["files"]] if comp["files"]
            else [f"https://raw.githubusercontent.com/longhorn/longhorn/{version}/deploy/longhorn.yaml"])
    for url in urls:
        if master:
            task.run(master, f"{RKE2_KUBECTL} apply --server-side --force-conflicts -f {shlex.quote(url)} >/dev/null",
                     f"applying {url.rsplit('/', 1)[-1]} {version}", timeout=600)
        else:
            task.log(f"applying {url} through the API")
            with urllib.request.urlopen(url, timeout=60) as res:
                apply_documents(cluster["name"], res.read().decode())
    if key == "kubevirt":
        place_vms_on_workers(task, cluster["name"])
    if key == "kubevirt" and not kvm:
        patch = {"spec": {"configuration": {"developerConfiguration": {"useEmulation": True}}}}
        time.sleep(5)
        kube(cluster["name"], "PATCH", "/apis/kubevirt.io/v1/namespaces/kubevirt/kubevirts/kubevirt", patch, "application/merge-patch+json")
        task.log("KVM is not available on the workers: KubeVirt is set to emulate (VMs run, slowly)")


WORKERS_ONLY = {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [
    {"matchExpressions": [{"key": "node-role.kubernetes.io/control-plane", "operator": "DoesNotExist"}]}]}}}


def place_vms_on_workers(task: Optional[Task], name: str):
    """VMs (and KubeVirt's node agent) go on workers when the cluster has any, so masters keep their room for
    the control plane. A cluster of masters only runs VMs on its masters."""
    try:
        nodes = kube(name, "GET", "/api/v1/nodes").get("items", [])
    except HTTPException:
        return
    workers = [n for n in nodes if "node-role.kubernetes.io/control-plane" not in n["metadata"].get("labels", {})]
    placement = {"affinity": WORKERS_ONLY} if workers else None
    time.sleep(3)
    kube(name, "PATCH", "/apis/kubevirt.io/v1/namespaces/kubevirt/kubevirts/kubevirt",
         {"spec": {"workloads": {"nodePlacement": placement}}}, "application/merge-patch+json")
    if task and workers:
        task.log(f"VMs run on the {len(workers)} worker{'s' if len(workers) != 1 else ''}; masters are kept for the control plane")


def wait_component(task: Task, cluster: str, key: str, minutes: int = 20):
    deadline = time.time() + minutes * 60
    while time.time() < deadline:
        state = component_versions(cluster).get(key, {})
        if state.get("phase") == "Deployed":
            task.log(f"{COMPONENTS[key]['label']} {state.get('version')} is deployed")
            return
        time.sleep(20)
    task.log(f"{COMPONENTS[key]['label']} is not deployed after {minutes} minutes; see its pods in the resource browser")


def build_cluster(task: Task, cluster: dict, version: str):
    hosts = cluster["hosts"]
    workers = [h for h in hosts if h["role"] == "worker"] or hosts         # where VMs run
    kvm = True
    for host in hosts:
        has_kvm = check_host(task, host)
        if host in workers:
            kvm = kvm and has_kvm
    for host in hosts:
        task.run(host, PREPARE, "preparing (swap off, iSCSI and NFS for Longhorn)")
    token = secrets.token_hex(24)
    write_secret(SECRETS_DIR / f"{cluster['name']}.token", token)
    first, others = masters(cluster)[0], masters(cluster)[1:]
    sans = [h["host"] for h in masters(cluster)] + ([cluster["api_address"].rsplit(":", 1)[0]] if cluster.get("api_address") else [])
    install_rke2(task, first, token, sans, None, version)
    wait_ready(task, first, first["name"])
    fetch_kubeconfig(task, cluster["name"], first)
    update(cluster["name"], status="joining")
    for host in others + [h for h in hosts if h["role"] == "worker"]:
        install_rke2(task, host, token, sans, first["host"], version)
        wait_ready(task, first, host["name"])
    update(cluster["name"], status="installing")
    for key in ("longhorn", "kubevirt", "cdi"):
        apply_component(task, cluster, key, latest_release(COMPONENTS[key]["repo"]), kvm)
    for key in ("kubevirt", "cdi"):
        wait_component(task, cluster["name"], key)
    task.run(first, f"{RKE2_KUBECTL} patch storageclass longhorn -p '{{\"metadata\":{{\"annotations\":{{\"storageclass.kubernetes.io/is-default-class\":\"true\"}}}}}}' >/dev/null 2>&1 || true",
             "making Longhorn the default storage class for VM disks")
    update(cluster["name"], status="ready", kvm=kvm)
    task.finish(True, f"Cluster {cluster['name']} is ready: {len(masters(cluster))} masters, {len(hosts) - len(masters(cluster))} workers.")


def join_hosts(task: Task, cluster: dict, new: List[dict], version: str):
    token_file = SECRETS_DIR / f"{cluster['name']}.token"
    if not token_file.exists():
        raise RuntimeError("Only clusters built by the portal can be grown here.")
    token, first = token_file.read_text().strip(), masters(cluster)[0]
    sans = [h["host"] for h in masters(cluster)] + ([cluster["api_address"].rsplit(":", 1)[0]] if cluster.get("api_address") else [])
    for host in new:
        check_host(task, host)
        task.run(host, PREPARE, "preparing (swap off, iSCSI and NFS for Longhorn)")
        install_rke2(task, host, token, sans, first["host"], version)
        wait_ready(task, first, host["name"])
    if any(h["role"] == "worker" for h in new) and (component_versions(cluster["name"]).get("kubevirt") or {}).get("installed"):
        place_vms_on_workers(task, cluster["name"])
    task.finish(True, f"Added {', '.join(h['name'] for h in new)}.")


def upgrade_cluster(task: Task, cluster: dict, version: str):
    """Kubernetes upgrade of a built cluster: one node at a time, masters first; each is drained, upgraded and uncordoned."""
    first = masters(cluster)[0]
    order = masters(cluster) + [h for h in cluster["hosts"] if h["role"] == "worker"]
    for host in order:
        kind = "server" if host["role"] == "master" else "agent"
        if len(order) > 1:
            task.run(first, f"{RKE2_KUBECTL} drain {shlex.quote(host['name'])} --ignore-daemonsets --delete-emptydir-data --timeout=600s >/dev/null 2>&1 || true",
                     f"moving work off {host['name']}", timeout=700)
        task.run(host, f"curl -sfL https://get.rke2.io | INSTALL_RKE2_VERSION={shlex.quote(version)} INSTALL_RKE2_TYPE={kind} sh - >/dev/null && systemctl restart rke2-{kind}",
                 f"upgrading {host['name']} to {version}", timeout=1500)
        wait_ready(task, first, host["name"])
        task.run(first, f"{RKE2_KUBECTL} uncordon {shlex.quote(host['name'])} >/dev/null", f"letting {host['name']} take work again", timeout=120)
    update(cluster["name"], version_channel=version)
    task.finish(True, f"Kubernetes on {cluster['name']} is now {version}.")


# --------------------------------------------------------- YAML apply ---
_discovery: dict = {}


def resources(name: str, fresh: bool = False) -> List[dict]:
    """Every kind the cluster serves (discovery), with its API path."""
    cached = _discovery.get(name)
    if cached and not fresh and time.time() - cached[0] < 300:
        return cached[1]
    out = []
    groups = [("v1", "/api/v1")] + [(g["preferredVersion"]["groupVersion"], "/apis/" + g["preferredVersion"]["groupVersion"])
                                    for g in kube(name, "GET", "/apis").get("groups", [])]
    for group_version, base in groups:
        try:
            listing = kube(name, "GET", base, timeout=10)
        except HTTPException:
            continue
        for r in listing.get("resources", []):
            if "/" in r.get("name", "/") or "list" not in (r.get("verbs") or []):
                continue
            out.append({"kind": r["kind"], "name": r["name"], "group_version": group_version, "namespaced": r["namespaced"], "base": base,
                        "verbs": r.get("verbs") or [], "short": r.get("shortNames") or []})
    out.sort(key=lambda r: (r["group_version"] != "v1", r["kind"]))
    _discovery[name] = (time.time(), out)
    return out


def object_path(name: str, doc: dict, default_ns: str = "default") -> str:
    api, kind = doc.get("apiVersion"), doc.get("kind")
    meta = doc.get("metadata") or {}
    if not api or not kind or not meta.get("name"):
        raise HTTPException(400, "Each document needs apiVersion, kind and metadata.name.")
    match = [r for r in resources(name) if r["kind"] == kind and r["group_version"] == api] or \
            [r for r in resources(name, fresh=True) if r["kind"] == kind and r["group_version"] == api]
    if not match:
        raise HTTPException(400, f"The cluster does not know {kind} in {api}.")
    r = match[0]
    ns = f"/namespaces/{urllib.parse.quote(meta.get('namespace') or default_ns)}" if r["namespaced"] else ""
    return f"{r['base']}{ns}/{r['name']}/{urllib.parse.quote(meta['name'])}"


def apply_documents(name: str, text: str, namespace: str = "default") -> List[str]:
    """Server-side apply of one or more YAML (or JSON) documents, like kubectl apply."""
    try:
        docs = [d for d in (yaml.safe_load_all(text) if yaml else [json.loads(text)]) if d]
    except Exception as err:
        raise HTTPException(400, f"That is not valid YAML: {err}")
    flat = []
    for d in docs:
        if not isinstance(d, dict):
            raise HTTPException(400, "Each document must be a Kubernetes object.")
        flat.extend(d.get("items") or [] if str(d.get("kind", "")).endswith("List") else [d])
    for doc in flat:
        meta = doc.get("metadata") if isinstance(doc, dict) else None
        if not isinstance(meta, dict) or not isinstance(meta.get("name"), str) or not isinstance(meta.get("namespace", ""), str):
            raise HTTPException(400, "Each object needs metadata with a name (and a namespace, if any, as text).")
    done = []
    for doc in flat:
        doc.get("metadata", {}).pop("managedFields", None)
        doc.get("metadata", {}).pop("resourceVersion", None)
        path = object_path(name, doc, namespace)
        kube(name, "PATCH", path + "?fieldManager=vm-manager&force=true", json.dumps(doc), "application/apply-patch+yaml", timeout=60)
        done.append(f"{doc['kind']} {(doc['metadata'].get('namespace') + '/') if doc['metadata'].get('namespace') else ''}{doc['metadata']['name']}")
    return done


# --------------------------------------------------------------- the API ---
class Host(BaseModel):
    host: str
    user: str = "ubuntu"
    password: Optional[str] = None           # used once to authorise the portal's key, never kept
    role: str = "worker"                     # master or worker
    name: Optional[str] = None               # the Kubernetes node name (default: from the address)


class BuildSpec(BaseModel):
    name: str
    region: str
    version: str = "stable"                  # an RKE2 channel (stable, latest, v1.31) or an exact version
    hosts: List[Host]
    jump: Optional[str] = None               # user@host the portal goes through to reach the servers (a bastion)
    api_address: Optional[str] = None        # host or host:port of a load balancer in front of the masters' API


class AddHostsSpec(BaseModel):
    hosts: List[Host]
    jump: Optional[str] = None


class RegisterSpec(BaseModel):
    name: str
    region: str
    kubeconfig: str


def check_new(name: str, region: str):
    if not NAME_RE.match(name):
        raise HTTPException(400, "Cluster names are 1-30 lowercase letters, digits and dashes.")
    if any(c["name"] == name for c in load()):
        raise HTTPException(409, "A cluster with this name already exists.")
    if region not in [r["name"] for r in core.load_regions()]:
        raise HTTPException(400, "Unknown region.")


JUMP_RE = re.compile(r"^[a-z_][a-z0-9_.-]{0,31}@[A-Za-z0-9_][A-Za-z0-9_.-]{0,79}(:\d{1,5})?$")
ADDRESS_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,79}(:\d{1,5})?$")


def check_hosts(hosts: List[Host], taken: List[dict], jump: Optional[str] = None) -> List[dict]:
    if jump and not JUMP_RE.match(jump):
        raise HTTPException(400, "Jump host: user@host, for example kvmadmin@10.0.0.5.")
    out, names = [], {h["name"] for h in taken}
    addresses = {h["host"] for h in taken}
    if not hosts:
        raise HTTPException(400, "List the servers.")
    for h in hosts:
        if not HOST_RE.match(h.host) or not HOST_RE.match(h.user):
            raise HTTPException(400, f"Invalid server address or user: {h.host}")
        if h.role not in ("master", "worker"):
            raise HTTPException(400, "A server is either a master or a worker.")
        node = (h.name or re.sub(r"[^a-z0-9-]+", "-", h.host.lower())).strip("-")[:60]
        if not re.match(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$", node) or node in names or h.host in addresses:
            raise HTTPException(400, f"{h.host} is listed twice, or its node name {node!r} is not valid.")
        names.add(node)
        addresses.add(h.host)
        out.append({"host": h.host, "user": h.user, "role": h.role, "name": node, **({"jump": jump} if jump else {})})
    for h, spec in zip(out, hosts):
        if spec.password and jump:
            raise HTTPException(400, "Through a jump host the portal signs in with its SSH key only: add the portal's public key (Administration, Portal SSH key) to the servers.")
        if spec.password:
            core.install_key_with_password(h["host"], h["user"], spec.password)
        done = ssh(h, "true", timeout=40)
        if done.returncode != 0:
            reason = (done.stderr.strip().splitlines() or ["no answer"])[-1]
            raise HTTPException(400, f"The portal cannot run commands as root on {h['user']}@{h['host']} ({reason[:200]}). "
                                     "Give the user's password once, and make sure it may use sudo without a password.")
    return out


def _task_view(name: str) -> Optional[dict]:
    state = _logs.get(name)
    return {k: state[k] for k in ("task", "status", "started", "finished")} if state else None


@router.get("/api/clusters")
def list_clusters(request: Request, fresh: bool = False):
    user = request.state.user
    return [dict(summary(c, fresh), task=_task_view(c["name"])) for c in load() if k8s_visible(user, c["region"])]


@router.get("/api/clusters/{name}")
def cluster_detail(name: str, fresh: bool = False):
    return dict(summary(find(name), fresh=fresh), task=_task_view(name))


@router.get("/api/clusters/{name}/log")
def cluster_log(name: str):
    find(name)
    return _logs.get(name) or {"task": "", "status": "", "lines": []}


@router.post("/api/clusters")
def register_cluster(body: RegisterSpec, request: Request):
    check_new(body.name, body.region)
    if not k8s_visible(request.state.user, body.region):
        raise HTTPException(403, "That region is not within your reach.")
    parse_kubeconfig(body.kubeconfig)
    write_secret(kubeconfig_path(body.name), body.kubeconfig)
    _contexts.pop(body.name, None)
    try:
        kube(body.name, "GET", "/version", timeout=10)
        kube(body.name, "GET", "/api/v1/nodes?limit=1", timeout=10)
    except HTTPException as err:
        for f in (kubeconfig_path(body.name), SECRETS_DIR / f"{body.name}.crt", SECRETS_DIR / f"{body.name}.key"):
            f.unlink(missing_ok=True)
        _contexts.pop(body.name, None)
        raise HTTPException(400, f"The portal could not use that kubeconfig: {err.detail}")
    with _lock:
        items = load()
        items.append({"name": body.name, "region": body.region, "kind": "registered", "status": "ready", "hosts": [], **core.stamp()})
        save(items)
    return {"ok": True}


@router.post("/api/clusters/build")
def build(body: BuildSpec, request: Request):
    check_new(body.name, body.region)
    if not k8s_visible(request.state.user, body.region):
        raise HTTPException(403, "That region is not within your reach.")
    roles = [h.role for h in body.hosts]
    if roles.count("master") not in (1, 3, 5, 7):
        raise HTTPException(400, "A cluster needs 3 masters (or 5 or 7) so it keeps working when one fails; 1 master is allowed for tests.")
    if not re.match(r"^(stable|latest|v1\.\d+(\.\d+\+rke2r\d+)?)$", body.version):
        raise HTTPException(400, "Version: stable, latest, a minor line like v1.31, or an exact RKE2 version like v1.31.4+rke2r1.")
    if body.api_address and not ADDRESS_RE.match(body.api_address):
        raise HTTPException(400, "API address: a host name or IP address, with :port if not 6443.")
    hosts = check_hosts(body.hosts, [], body.jump or None)
    hosts.sort(key=lambda h: h["role"] != "master")
    cluster = {"name": body.name, "region": body.region, "kind": "built", "status": "building", "hosts": hosts, "version_channel": body.version,
               **({"api_address": body.api_address} if body.api_address else {}), **core.stamp()}
    task = Task(body.name, "Building the cluster")
    with _lock:
        items = load()
        items.append(cluster)
        save(items)

    def work(task, cluster, version):
        try:
            build_cluster(task, cluster, version)
        except Exception:
            update(cluster["name"], status="failed")
            raise
    start(task, work, cluster, body.version)
    return {"ok": True}


@router.post("/api/clusters/{name}/add-hosts")
def add_hosts(name: str, body: AddHostsSpec):
    cluster = find(name)
    if cluster.get("kind") != "built":
        raise HTTPException(400, "Servers can be added only to clusters the portal built.")
    hosts = check_hosts(body.hosts, cluster["hosts"], body.jump or (cluster["hosts"][0].get("jump") if cluster["hosts"] else None))
    if any(h["role"] == "master" for h in hosts) and (len(masters(cluster)) + sum(h["role"] == "master" for h in hosts)) % 2 == 0:
        raise HTTPException(400, "Keep an odd number of masters (3, 5 or 7): add masters two at a time.")
    task = Task(name, "Adding servers")
    update(name, hosts=cluster["hosts"] + hosts)
    version = summary(cluster).get("version") or cluster.get("version_channel") or "stable"
    start(task, join_hosts, dict(cluster, hosts=cluster["hosts"] + hosts), hosts, version)
    return {"ok": True}


@router.delete("/api/clusters/{name}")
def remove_cluster(name: str):
    find(name)
    if (_logs.get(name) or {}).get("status") == "running":
        raise HTTPException(409, "Wait until the running task on this cluster ends.")
    with _lock:
        save([c for c in load() if c["name"] != name])
    for suffix in (".kubeconfig", ".crt", ".key", ".token"):
        (SECRETS_DIR / f"{name}{suffix}").unlink(missing_ok=True)
    _cache.pop(name, None)
    _contexts.pop(name, None)
    _logs.pop(name, None)
    return {"ok": True}


@router.post("/api/clusters/{name}/nodes/{node}/{action}")
def node_action(name: str, node: str, action: str):
    find(name)
    if action not in ("cordon", "uncordon", "drain"):
        raise HTTPException(404, "Unknown action.")
    path = f"/api/v1/nodes/{urllib.parse.quote(node)}"
    kube(name, "PATCH", path, {"spec": {"unschedulable": action != "uncordon"}}, "application/merge-patch+json")
    moved, kept = 0, []
    if action == "drain":
        pods = kube(name, "GET", f"/api/v1/pods?fieldSelector=spec.nodeName={urllib.parse.quote(node)}").get("items", [])
        for pod in pods:
            meta = pod["metadata"]
            owners = [o.get("kind") for o in meta.get("ownerReferences", [])]
            if "DaemonSet" in owners or meta.get("annotations", {}).get("kubernetes.io/config.mirror") or pod.get("status", {}).get("phase") in ("Succeeded", "Failed"):
                continue
            eviction = {"apiVersion": "policy/v1", "kind": "Eviction", "metadata": {"name": meta["name"], "namespace": meta["namespace"]}}
            try:
                kube(name, "POST", f"/api/v1/namespaces/{meta['namespace']}/pods/{meta['name']}/eviction", eviction)
                moved += 1
            except HTTPException as err:
                kept.append(f"{meta['namespace']}/{meta['name']}: {err.detail}")
    _cache.pop(name, None)
    return {"ok": True, "evicted": moved, "not_evicted": kept[:20]}


@router.get("/api/clusters/{name}/versions")
def versions(name: str):
    """What can be installed or upgraded to: Kubernetes (RKE2) and the components."""
    cluster = find(name)
    out = {"kubernetes": [], "components": {}}
    if cluster.get("kind") == "built":
        try:
            with urllib.request.urlopen("https://update.rke2.io/v1-release/channels", timeout=20) as res:
                channels = json.loads(res.read()).get("data", [])
            out["kubernetes"] = sorted({c["latest"] for c in channels if re.match(r"^v1\.\d+$", c.get("name", "")) and c.get("latest")},
                                       key=lambda v: [int(x) for x in re.findall(r"\d+", v)], reverse=True)[:6]
        except Exception as err:
            out["kubernetes_error"] = f"Could not reach update.rke2.io: {err}"
    for key, comp in COMPONENTS.items():
        try:
            out["components"][key] = releases(comp["repo"], 6)
        except HTTPException as err:
            out["components"][key] = []
            out.setdefault("errors", []).append(err.detail)
    return out


class VersionSpec(BaseModel):
    version: str


@router.post("/api/clusters/{name}/components/{key}")
def install_component(name: str, key: str, body: VersionSpec):
    cluster = find(name)
    if key not in COMPONENTS:
        raise HTTPException(404, "Unknown component.")
    if not re.match(r"^v\d+\.\d+\.\d+(-[a-z0-9.]+)?$", body.version):
        raise HTTPException(400, "Give a release such as v1.4.0.")
    task = Task(name, f"{COMPONENTS[key]['label']} {body.version}")

    def work(task, cluster, key, version):
        apply_component(task, cluster, key, version, cluster.get("kvm", True))
        if key != "longhorn":
            wait_component(task, cluster["name"], key)
        task.finish(True, f"{COMPONENTS[key]['label']} {version} applied.")
    start(task, work, cluster, key, body.version)
    return {"ok": True}


@router.post("/api/clusters/{name}/upgrade")
def upgrade(name: str, body: VersionSpec):
    cluster = find(name)
    if cluster.get("kind") != "built":
        raise HTTPException(400, "Kubernetes is upgraded here only on clusters the portal built; upgrade a registered cluster with its own tools.")
    if not re.match(r"^v1\.\d+\.\d+\+rke2r\d+$", body.version):
        raise HTTPException(400, "Give an RKE2 version such as v1.31.4+rke2r1.")
    current = summary(cluster, fresh=True).get("version", "")
    have = [int(x) for x in re.findall(r"\d+", current)[:2]]
    want = [int(x) for x in re.findall(r"\d+", body.version)[:2]]
    if len(have) == 2 and (want[1] > have[1] + 1 or want < have):
        raise HTTPException(400, f"From {current} the cluster can go up one minor version at a time (to v1.{have[1] + 1} at most), never down.")
    task = Task(name, f"Kubernetes upgrade to {body.version}")
    start(task, upgrade_cluster, cluster, body.version)
    return {"ok": True}


# ---------------------------------------------- developer tools (super admins) ---
@router.get("/api/clusters/{name}/api-resources")
def api_resources(name: str, fresh: bool = False):
    find(name)
    return resources(name, fresh)


@router.get("/api/clusters/{name}/raw")
def raw_get(name: str, path: str, format: str = "json"):
    """Any GET on the cluster's API (lists, one object, pod logs). format=yaml answers the object as YAML text."""
    find(name)
    if not re.match(r"^/(api|apis|version|healthz|readyz|livez)(/|$|\?)", path) or ".." in path:
        raise HTTPException(400, "Give an API path such as /api/v1/namespaces.")
    if path.split("?")[0].endswith("/log") or re.match(r"^/(healthz|readyz|livez)", path):
        return {"text": kube(name, "GET", path, raw=True, timeout=30)}
    data = kube(name, "GET", path, timeout=30)
    if format == "yaml":
        data.get("metadata", {}).pop("managedFields", None)
        return {"text": yaml.safe_dump(data, sort_keys=False) if yaml else json.dumps(data, indent=2)}
    return data


@router.delete("/api/clusters/{name}/raw")
def raw_delete(name: str, path: str):
    find(name)
    if not re.match(r"^/(api|apis)/[^?]+$", path) or ".." in path:
        raise HTTPException(400, "Give the API path of one object.")
    kube(name, "DELETE", path)
    return {"ok": True}


class ApplySpec(BaseModel):
    yaml: str
    namespace: str = "default"


@router.post("/api/clusters/{name}/apply")
def apply(name: str, body: ApplySpec):
    find(name)
    if len(body.yaml) > 512 * 1024:
        raise HTTPException(400, "That is too long to apply at once.")
    return {"ok": True, "applied": apply_documents(name, body.yaml, body.namespace or "default")}


class ConsoleSpec(BaseModel):
    command: str
    host: Optional[str] = None


@router.post("/api/clusters/{name}/console")
def console(name: str, body: ConsoleSpec):
    """Runs one command on a server of a built cluster, as root, with kubectl pointed at the cluster."""
    cluster = find(name)
    if not cluster.get("hosts"):
        raise HTTPException(400, "The console runs on a master; this cluster was registered, so the portal has no master to run on.")
    hosts = {h["name"]: h for h in cluster["hosts"]}
    host = hosts.get(body.host) if body.host else masters(cluster)[0]
    if not host or not body.command.strip() or len(body.command) > 4000:
        raise HTTPException(400, "Choose a server of this cluster and type a command.")
    env = ("export KUBECONFIG=/etc/rancher/rke2/rke2.yaml PATH=$PATH:/var/lib/rancher/rke2/bin:/usr/local/bin "
           "CRI_CONFIG_FILE=/var/lib/rancher/rke2/agent/etc/crictl.yaml; ")
    started = time.time()
    try:
        done = ssh(host, env + body.command, timeout=120)
    except subprocess.TimeoutExpired:
        return {"exit": -1, "output": "The command was stopped after 2 minutes.", "seconds": 120, "host": host["name"]}
    return {"exit": done.returncode, "output": (done.stdout + done.stderr)[-200000:], "seconds": round(time.time() - started, 1), "host": host["name"]}
