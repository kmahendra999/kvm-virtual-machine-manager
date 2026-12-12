"""VMs on Kubernetes: what customers launch on the clusters of their regions (KubeVirt).

Each tenant has its own namespace on a cluster (t-<tenant>), with a ResourceQuota made from the tenant's quota. A VM
is a KubeVirt VirtualMachine whose disk is imported by CDI from the image catalogue (cloud images published as
container disks, or any http(s) disk image an administrator adds). Customers reach their VMs over SSH through a
NodePort service; firewall groups become NetworkPolicies; the screen is the VNC console in the browser.

The VM's login (user, generated password) is kept as a Secret next to the VM, not in the portal.
"""
import asyncio
import base64
import json
import re
import secrets
import time
import urllib.parse
from typing import List, Optional

from fastapi import APIRouter, HTTPException, Request, WebSocket
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

import app as core
import clusters
from clusters import k8s_visible

router = APIRouter()
IMAGES_FILE = core.DATA_DIR / "k8s_images.json"
LABEL = "vmm.io/managed"
NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,40}[a-z0-9])?$")
LOGIN_USER = "labadmin"
POD_CIDR = "10.42.0.0/16"          # RKE2's pod network
SIZES = [      # instance types, as on public clouds
    {"id": "g1.micro", "vcpus": 1, "memory_gb": 1}, {"id": "g1.small", "vcpus": 1, "memory_gb": 2},
    {"id": "g1.medium", "vcpus": 2, "memory_gb": 4}, {"id": "g1.large", "vcpus": 4, "memory_gb": 8},
    {"id": "g1.xlarge", "vcpus": 8, "memory_gb": 16}, {"id": "m1.large", "vcpus": 4, "memory_gb": 16},
    {"id": "m1.xlarge", "vcpus": 8, "memory_gb": 32}, {"id": "c1.large", "vcpus": 8, "memory_gb": 8},
]
CATALOGUE = [      # container disks published for KubeVirt; an administrator can add more on the Images page
    {"id": "ubuntu-24.04", "label": "Ubuntu 24.04 LTS", "source": "docker://quay.io/containerdisks/ubuntu:24.04", "min_disk_gb": 10},
    {"id": "ubuntu-22.04", "label": "Ubuntu 22.04 LTS", "source": "docker://quay.io/containerdisks/ubuntu:22.04", "min_disk_gb": 10},
    {"id": "debian-12", "label": "Debian 12", "source": "docker://quay.io/containerdisks/debian:12", "min_disk_gb": 10},
    {"id": "centos-stream-9", "label": "CentOS Stream 9", "source": "docker://quay.io/containerdisks/centos-stream:9", "min_disk_gb": 12},
    {"id": "fedora-41", "label": "Fedora 41", "source": "docker://quay.io/containerdisks/fedora:41", "min_disk_gb": 10},
]

core.ROUTE_PERMS[:0] = [
    ("GET", r"/api/k8s/(vms|images|sizes|clusters)", "instances.view"),
    ("GET", r"/api/k8s/vms/[^/]+/[^/]+/[^/]+(/credentials)?", "instances.view"),
    ("POST", r"/api/k8s/vms", "instances.create"),
    ("POST", r"/api/k8s/vms/[^/]+/[^/]+/[^/]+/(start|stop|restart)", "instances.operate"),
    ("PUT", r"/api/k8s/vms/[^/]+/[^/]+/[^/]+/firewall", "instances.modify"),
    ("DELETE", r"/api/k8s/vms/[^/]+/[^/]+/[^/]+", "instances.delete"),
]
core.ACTIVITY_RULES[:0] = [
    ("POST", r"/api/k8s/vms", lambda g, b: ("Launched VM on Kubernetes", f"{b.get('name')} in {b.get('region')} from {b.get('image')} ({b.get('size')})")),
    ("POST", r"/api/k8s/vms/(?P<c>[^/]+)/(?P<n>[^/]+)/(?P<v>[^/]+)/(?P<a>start|stop|restart)", lambda g, b: (f"VM on Kubernetes: {g['a']}", f"{g['v']} on {g['c']}")),
    ("DELETE", r"/api/k8s/vms/(?P<c>[^/]+)/(?P<n>[^/]+)/(?P<v>[^/]+)", lambda g, b: ("Deleted VM on Kubernetes", f"{g['v']} on {g['c']}")),
    ("PUT", r"/api/k8s/vms/(?P<c>[^/]+)/(?P<n>[^/]+)/(?P<v>[^/]+)/firewall", lambda g, b: ("Changed firewall of VM on Kubernetes", f"{g['v']}: {', '.join(b.get('groups') or []) or 'open'}")),
    ("POST", r"/api/k8s/images", lambda g, b: ("Added Kubernetes image", f"{b.get('id')}: {b.get('source')}")),
    ("DELETE", r"/api/k8s/images/(?P<i>[^/]+)", lambda g, b: ("Removed Kubernetes image", g["i"])),
]


def need_service(user: dict):
    if "k8s" not in user.get("services", []):
        raise HTTPException(403, "Your account does not include VMs on Kubernetes.")


def namespace(tenant: str) -> str:
    return f"t-{tenant}"


def images() -> list:
    return CATALOGUE + core.load_json(IMAGES_FILE, [])


def ready_clusters(user: dict, region: Optional[str] = None) -> list:
    out = []
    for c in clusters.load():
        if (region and c["region"] != region) or not k8s_visible(user, c["region"]):
            continue
        out.append(c)
    return out


# ------------------------------------------------------------ tenancy ---
def ensure_namespace(cluster: str, tenant: str):
    """The tenant's namespace on the cluster, with its quota as a ResourceQuota (kept up to date on every launch)."""
    ns = namespace(tenant)
    body = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": ns, "labels": {LABEL: "true", "vmm.io/tenant": tenant}}}
    clusters.kube(cluster, "PATCH", f"/api/v1/namespaces/{ns}?fieldManager=vm-manager&force=true", json.dumps(body), "application/apply-patch+yaml")
    quota = next((t.get("quota") or {} for t in core.load_tenants() if t["name"] == tenant), {})
    # The portal checks CPUs, memory and disk itself (under the launch lock); the cluster backs up the VM count.
    # Memory and storage quotas are left out on purpose: CDI's importer pods carry no requests and would be refused.
    hard = {"count/virtualmachines.kubevirt.io": str(quota["instances"])} if quota.get("instances") else {}
    isolation = {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
                 "metadata": {"name": "tenant-isolation", "namespace": ns, "labels": {LABEL: "true"}},
                 "spec": {"podSelector": {}, "policyTypes": ["Ingress"],          # other tenants' pods cannot reach in; the outside (and SSH) can
                          "ingress": [{"from": [{"podSelector": {}}]}, {"from": [{"ipBlock": {"cidr": "0.0.0.0/0", "except": [POD_CIDR]}}]}]}}
    clusters.kube(cluster, "PATCH", f"/apis/networking.k8s.io/v1/namespaces/{ns}/networkpolicies/tenant-isolation?fieldManager=vm-manager&force=true",
                  json.dumps(isolation), "application/apply-patch+yaml")
    rq = {"apiVersion": "v1", "kind": "ResourceQuota", "metadata": {"name": "tenant-quota", "namespace": ns, "labels": {LABEL: "true"}}, "spec": {"hard": hard}}
    path = f"/api/v1/namespaces/{ns}/resourcequotas/tenant-quota"
    if hard:
        clusters.kube(cluster, "PATCH", path + "?fieldManager=vm-manager&force=true", json.dumps(rq), "application/apply-patch+yaml")
    else:
        try:
            clusters.kube(cluster, "DELETE", path)
        except HTTPException:
            pass
    return ns


def vm_view(cluster: dict, vm: dict, vmi: Optional[dict], service: Optional[dict], nodes: dict) -> dict:
    meta, spec, status = vm["metadata"], vm.get("spec", {}), vm.get("status", {})
    ann = meta.get("annotations", {})
    domain = spec.get("template", {}).get("spec", {}).get("domain", {})
    ips = [i.get("ipAddress") for i in (vmi or {}).get("status", {}).get("interfaces", []) if i.get("ipAddress")]
    node = (vmi or {}).get("status", {}).get("nodeName", "")
    ssh = ""
    if service:
        port = next((p.get("nodePort") for p in service.get("spec", {}).get("ports", []) if p.get("name") == "ssh"), None)
        address = cluster.get("public_address") or next((n["address"] for n in nodes.values() if n["ready"] and not n["unschedulable"]), "")
        ssh = f"{address}:{port}" if port and address else ""
    return {"name": meta["name"], "cluster": cluster["name"], "region": cluster["region"], "namespace": meta["namespace"],
            "tenant": meta.get("labels", {}).get("vmm.io/tenant", ""), "status": status.get("printableStatus") or "Provisioning",
            "running": status.get("printableStatus") == "Running", "ready": bool(status.get("ready")),
            "vcpus": domain.get("cpu", {}).get("cores", 1), "memory_gb": round(clusters.quantity(domain.get("memory", {}).get("guest")) / 2**30, 1),
            "disk_gb": int(ann.get("vmm.io/disk-gb", "0") or 0), "image": ann.get("vmm.io/image-label", ann.get("vmm.io/image", "")),
            "size": ann.get("vmm.io/size", ""), "groups": [g for g in ann.get("vmm.io/firewall", "").split(",") if g],
            "ips": ips, "node": node, "ssh": ssh, "login": LOGIN_USER, "created": ann.get("vmm.io/created", meta.get("creationTimestamp", "")),
            "created_by": ann.get("vmm.io/created-by", "")}


def list_on(cluster: dict, user: dict) -> list:
    name = cluster["name"]
    selector = urllib.parse.quote(f"{LABEL}=true")
    vms = clusters.kube(name, "GET", f"/apis/kubevirt.io/v1/virtualmachines?labelSelector={selector}").get("items", [])
    if not vms:
        return []
    vmis = {(i["metadata"]["namespace"], i["metadata"]["name"]): i for i in clusters.kube(name, "GET", f"/apis/kubevirt.io/v1/virtualmachineinstances?labelSelector={selector}").get("items", [])}
    services = {(s["metadata"]["namespace"], s["metadata"]["name"]): s for s in clusters.kube(name, "GET", f"/api/v1/services?labelSelector={selector}").get("items", [])}
    nodes = {n["name"]: n for n in (clusters.summary(cluster).get("nodes") or [])}
    out = []
    for vm in vms:
        tenant = vm["metadata"].get("labels", {}).get("vmm.io/tenant", "")
        if not k8s_visible(user, cluster["region"], tenant):
            continue
        key = (vm["metadata"]["namespace"], vm["metadata"]["name"])
        out.append(vm_view(cluster, vm, vmis.get(key), services.get((key[0], key[1] + "-ssh")), nodes))
    return out


def find_vm(user: dict, cluster: str, ns: str, name: str) -> dict:
    c = clusters.find(cluster)
    vm = clusters.kube(cluster, "GET", f"/apis/kubevirt.io/v1/namespaces/{urllib.parse.quote(ns)}/virtualmachines/{urllib.parse.quote(name)}")
    labels = vm["metadata"].get("labels", {})
    if labels.get(LABEL) != "true" or not k8s_visible(user, c["region"], labels.get("vmm.io/tenant", "")):
        raise HTTPException(404, "There is no such VM.")
    return vm


# ---------------------------------------------------------- firewall ---
def network_policy(vm_name: str, ns: str, group_names: List[str]) -> Optional[dict]:
    """The firewall groups of a VM as one NetworkPolicy (inbound and outbound rules). No groups: nothing is filtered."""
    if not group_names:
        return None
    groups = core.load_json(core.GROUPS_FILE, {})
    ingress, egress = [], []
    for g in group_names:
        if g not in groups:
            raise HTTPException(400, f"There is no firewall group {g}.")
        for rule in groups[g].get("rules", []):
            proto = (rule.get("protocol") or "").lower()
            if proto == "icmp":
                continue                  # NetworkPolicy has no ICMP: ping passes within the allowed peers
            source = rule.get("source") or "0.0.0.0/0"
            # "anywhere" means anywhere outside the cluster: other tenants' pods stay out (their own pods are let in below)
            peer = {"ipBlock": {"cidr": source, **({"except": [POD_CIDR]} if source in ("0.0.0.0/0", "10.0.0.0/8", "10.42.0.0/16") and source != POD_CIDR else {})}}
            entry = {"from" if rule.get("direction", "in") == "in" else "to": [peer]}
            if proto in ("tcp", "udp") and rule.get("port_from"):
                port = {"protocol": proto.upper(), "port": rule["port_from"]}
                if rule.get("port_to") and rule["port_to"] != rule["port_from"]:
                    port["endPort"] = rule["port_to"]
                entry["ports"] = [port]
            elif proto in ("tcp", "udp"):
                entry["ports"] = [{"protocol": proto.upper()}]
            (ingress if rule.get("direction", "in") == "in" else egress).append(entry)
    ingress.append({"from": [{"podSelector": {}}]})            # the tenant's own VMs reach each other
    types = ["Ingress"] + (["Egress"] if egress else [])
    if egress:
        egress.append({"ports": [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}]})        # names keep resolving
    return {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
            "metadata": {"name": f"{vm_name}-firewall", "namespace": ns, "labels": {LABEL: "true", "vmm.io/vm": vm_name}},
            "spec": {"podSelector": {"matchLabels": {"vmm.io/vm": vm_name}}, "policyTypes": types, "ingress": ingress, **({"egress": egress} if egress else {})}}


def apply_firewall(cluster: str, ns: str, vm_name: str, group_names: List[str]):
    policy = network_policy(vm_name, ns, group_names)
    path = f"/apis/networking.k8s.io/v1/namespaces/{ns}/networkpolicies/{vm_name}-firewall"
    if policy:
        clusters.kube(cluster, "PATCH", path + "?fieldManager=vm-manager&force=true", json.dumps(policy), "application/apply-patch+yaml")
    else:
        try:
            clusters.kube(cluster, "DELETE", path)
        except HTTPException:
            pass


# ---------------------------------------------------------------- API ---
@router.get("/api/k8s/sizes")
def sizes():
    return SIZES


@router.get("/api/k8s/images")
def list_images():
    return [dict(i, custom=i not in CATALOGUE) for i in images()]


class ImageSpec(BaseModel):
    id: str
    label: str
    source: str                    # docker://registry/image:tag or https://.../disk.qcow2
    min_disk_gb: int = 10


@router.post("/api/k8s/images")
def add_image(body: ImageSpec):
    if not NAME_RE.match(body.id) or any(i["id"] == body.id for i in images()):
        raise HTTPException(400, "Choose a new id: lowercase letters, digits and dashes.")
    if not re.match(r"^(docker://[A-Za-z0-9./_:@-]+|https?://[^\s'\"<>]+)$", body.source):
        raise HTTPException(400, "The source is a container disk (docker://quay.io/...) or an http(s) address of a disk image (qcow2, raw, img, iso).")
    if not body.label.strip() or not 1 <= body.min_disk_gb <= 2000:
        raise HTTPException(400, "Give a name and a minimum disk size.")
    custom = core.load_json(IMAGES_FILE, [])
    custom.append({"id": body.id, "label": body.label.strip()[:80], "source": body.source, "min_disk_gb": body.min_disk_gb, **core.stamp()})
    core.save_json(IMAGES_FILE, custom)
    return {"ok": True}


@router.delete("/api/k8s/images/{image_id}")
def remove_image(image_id: str):
    custom = core.load_json(IMAGES_FILE, [])
    if not any(i["id"] == image_id for i in custom):
        raise HTTPException(404, "Only images added here can be removed.")
    core.save_json(IMAGES_FILE, [i for i in custom if i["id"] != image_id])
    return {"ok": True}


@router.get("/api/k8s/clusters")
def launch_targets(request: Request):
    """Regions the user can launch in, with the clusters there that run KubeVirt."""
    user = request.state.user
    need_service(user)
    out = []
    for c in ready_clusters(user):
        s = clusters.summary(c)
        kv = (s.get("components") or {}).get("kubevirt", {})
        out.append({"name": c["name"], "region": c["region"], "ready": bool(s.get("reachable") and kv.get("phase") == "Deployed"),
                    "cpus": s.get("cpus"), "memory_gb": s.get("memory_gb")})
    return out


@router.get("/api/k8s/vms")
def list_vms(request: Request):
    user = request.state.user
    need_service(user)
    out, errors = [], []
    for c in ready_clusters(user):
        try:
            out.extend(list_on(c, user))
        except HTTPException as err:
            errors.append(f"{c['name']}: {err.detail}")
    return {"vms": sorted(out, key=lambda v: (v["region"], v["name"])), "errors": errors}


class LaunchSpec(BaseModel):
    name: str
    region: str
    cluster: Optional[str] = None             # default: the region's first ready cluster
    image: str
    size: str
    disk_gb: int = 20
    tenant: Optional[str] = None
    key_name: Optional[str] = None             # a saved key pair
    ssh_key: Optional[str] = None
    password_login: bool = True                # also allow signing in with a generated password
    firewall_groups: List[str] = []


@router.post("/api/k8s/vms")
def launch(body: LaunchSpec, request: Request):
    user = request.state.user
    need_service(user)
    if not NAME_RE.match(body.name):
        raise HTTPException(400, "Names are lowercase letters, digits and dashes (up to 42).")
    size = next((s for s in SIZES if s["id"] == body.size), None)
    image = next((i for i in images() if i["id"] == body.image), None)
    if not size or not image:
        raise HTTPException(400, "Choose a size and an image.")
    if not image.get("min_disk_gb", 10) <= body.disk_gb <= 2000:
        raise HTTPException(400, f"The disk is {image.get('min_disk_gb', 10)}-2000 GB for this image.")
    tenants = [t["name"] for t in core.load_tenants() if "*" in user["tenants"] or t["name"] in user["tenants"]]
    tenant = body.tenant or (tenants[0] if len(tenants) == 1 else None)
    if not tenant or tenant not in tenants:
        raise HTTPException(400, "Choose the tenant the VM belongs to.")
    if not k8s_visible(user, body.region, tenant):
        raise HTTPException(403, "You cannot launch in that region.")
    candidates = [c for c in ready_clusters(user, body.region) if not body.cluster or c["name"] == body.cluster]
    target = None
    for c in candidates:
        s = clusters.summary(c)
        if s.get("reachable") and (s.get("components") or {}).get("kubevirt", {}).get("phase") == "Deployed":
            target = c
            break
    if not target:
        raise HTTPException(409, f"No Kubernetes cluster in {body.region} is ready for VMs yet.")
    key = core.check_ssh_key(body.ssh_key)
    if body.key_name:
        saved = core.load_json(core.KEYS_FILE, {}).get(body.key_name)
        if not saved or (saved.get("owner") != user["user"] and user["role"] != "superadmin"):
            raise HTTPException(400, "Unknown key pair.")
        key = saved["public_key"]
    if not key and not body.password_login:
        raise HTTPException(400, "Choose a key pair, or allow signing in with a password.")
    with core.launch_lock:
        return _create(body, user, target, tenant, size, image, key)


def _create(body, user, target, tenant, size, image, key):
    cname = target["name"]
    # quota: what the tenant's VMs on every cluster already use, plus this one
    quota = next((t.get("quota") or {} for t in core.load_tenants() if t["name"] == tenant), {})
    mine = [v for c in clusters.load() for v in _all_vms(c) if v["tenant"] == tenant]
    use = {"instances": len(mine) + 1, "vcpus": sum(v["vcpus"] for v in mine) + size["vcpus"],
           "memory_gb": sum(v["memory_gb"] for v in mine) + size["memory_gb"], "disk_gb": sum(v["disk_gb"] for v in mine) + body.disk_gb}
    over = [f"{k.replace('_gb', '')} {use[k]} of {quota[k]}" for k in use if quota.get(k) and use[k] > quota[k]]
    if over:
        raise HTTPException(409, f"That is more than the quota of tenant {tenant}: {', '.join(over)}.")

    ns = ensure_namespace(cname, tenant)
    base = f"/apis/kubevirt.io/v1/namespaces/{ns}/virtualmachines/{body.name}"
    try:
        clusters.kube(cname, "GET", base)
        raise HTTPException(409, "A VM with this name already exists in your tenant on that cluster.")
    except HTTPException as err:
        if err.status_code != 404:
            raise
    password = secrets.token_urlsafe(12) if body.password_login else ""
    user_data = ["#cloud-config", f"hostname: {body.name}", "users:", f"  - name: {LOGIN_USER}", "    sudo: ALL=(ALL) NOPASSWD:ALL",
                 "    shell: /bin/bash", f"    lock_passwd: {'false' if password else 'true'}"]
    if key:
        user_data += ["    ssh_authorized_keys:", f"      - {json.dumps(key)}"]
    if password:
        user_data += ["ssh_pwauth: true", "chpasswd:", "  expire: false", "  users:", f"    - name: {LOGIN_USER}", f"      password: {json.dumps(password)}", "      type: text"]
    source = {"registry": {"url": image["source"]}} if image["source"].startswith("docker://") else {"http": {"url": image["source"]}}
    labels = {LABEL: "true", "vmm.io/tenant": tenant}
    mem = f"{size['memory_gb']}Gi"
    vm = {"apiVersion": "kubevirt.io/v1", "kind": "VirtualMachine",
          "metadata": {"name": body.name, "namespace": ns, "labels": labels,
                       "annotations": {"vmm.io/image": image["id"], "vmm.io/image-label": image["label"], "vmm.io/size": size["id"], "vmm.io/disk-gb": str(body.disk_gb),
                                       "vmm.io/firewall": ",".join(body.firewall_groups), "vmm.io/created": time.strftime("%Y-%m-%d %H:%M"), "vmm.io/created-by": user["user"]}},
          "spec": {"runStrategy": "Always",
                   "dataVolumeTemplates": [{"metadata": {"name": f"{body.name}-root", "labels": labels},
                                            "spec": {"source": source, "storage": {"resources": {"requests": {"storage": f"{body.disk_gb}Gi"}}}}}],
                   "template": {"metadata": {"labels": {**labels, "vmm.io/vm": body.name}},
                                "spec": {"domain": {"cpu": {"cores": size["vcpus"]}, "memory": {"guest": mem}, "resources": {"requests": {"memory": mem}},
                                                    "devices": {"disks": [{"name": "root", "disk": {"bus": "virtio"}}, {"name": "cloudinit", "disk": {"bus": "virtio"}}],
                                                                "interfaces": [{"name": "default", "masquerade": {}}]}},
                                         "networks": [{"name": "default", "pod": {}}],
                                         "volumes": [{"name": "root", "dataVolume": {"name": f"{body.name}-root"}},
                                                     {"name": "cloudinit", "cloudInitNoCloud": {"userData": "\n".join(user_data) + "\n"}}]}}}}
    network_policy(body.name, ns, body.firewall_groups)         # unknown group names fail before anything is made
    secret = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": f"{body.name}-login", "namespace": ns, "labels": {**labels, "vmm.io/vm": body.name}},
              "type": "Opaque", "stringData": {"user": LOGIN_USER, "password": password}}
    service = {"apiVersion": "v1", "kind": "Service", "metadata": {"name": f"{body.name}-ssh", "namespace": ns, "labels": {**labels, "vmm.io/vm": body.name}},
               "spec": {"type": "NodePort", "selector": {"vmm.io/vm": body.name}, "ports": [{"name": "ssh", "port": 22, "targetPort": 22, "protocol": "TCP"}]}}
    try:          # the firewall is in place before the VM exists; any failure takes back what was made
        apply_firewall(cname, ns, body.name, body.firewall_groups)
        clusters.kube(cname, "POST", f"/api/v1/namespaces/{ns}/secrets", secret)
        clusters.kube(cname, "POST", f"/api/v1/namespaces/{ns}/services", service)
        clusters.kube(cname, "POST", f"/apis/kubevirt.io/v1/namespaces/{ns}/virtualmachines", vm)
    except HTTPException:
        remove_parts(cname, ns, body.name)
        raise
    return {"ok": True, "cluster": cname, "namespace": ns, "name": body.name, "login": LOGIN_USER, "password": password}


def _all_vms(cluster: dict) -> list:
    """Every portal VM on a cluster, for quota counts. A cluster that does not answer stops the launch (fail closed)."""
    try:
        return list_on(cluster, {"role": "superadmin", "regions": ["*"], "tenants": ["*"], "permissions": [], "services": ["kvm", "k8s"]})
    except HTTPException as err:
        if cluster.get("status") in ("building", "failed"):
            return []
        raise HTTPException(503, f"The quota cannot be checked while cluster {cluster['name']} does not answer: {err.detail}")


def remove_parts(cluster: str, ns: str, name: str):
    for path in (f"/api/v1/namespaces/{ns}/services/{name}-ssh", f"/api/v1/namespaces/{ns}/secrets/{name}-login",
                 f"/apis/networking.k8s.io/v1/namespaces/{ns}/networkpolicies/{name}-firewall"):
        try:
            clusters.kube(cluster, "DELETE", path)
        except HTTPException:
            pass


@router.get("/api/k8s/vms/{cluster}/{ns}/{name}")
def vm_detail(cluster: str, ns: str, name: str, request: Request):
    user = request.state.user
    need_service(user)
    vm = find_vm(user, cluster, ns, name)
    c = clusters.find(cluster)
    try:
        vmi = clusters.kube(cluster, "GET", f"/apis/kubevirt.io/v1/namespaces/{ns}/virtualmachineinstances/{name}")
    except HTTPException:
        vmi = None
    try:
        svc = clusters.kube(cluster, "GET", f"/api/v1/namespaces/{ns}/services/{name}-ssh")
    except HTTPException:
        svc = None
    view = vm_view(c, vm, vmi, svc, {n["name"]: n for n in (clusters.summary(c).get("nodes") or [])})
    events = clusters.kube(cluster, "GET", f"/api/v1/namespaces/{ns}/events?fieldSelector=" + urllib.parse.quote(f"involvedObject.name={name}")).get("items", [])
    try:
        dv = clusters.kube(cluster, "GET", f"/apis/cdi.kubevirt.io/v1beta1/namespaces/{ns}/datavolumes/{name}-root")
        view["disk_import"] = {"phase": dv.get("status", {}).get("phase", ""), "progress": dv.get("status", {}).get("progress", "")}
    except HTTPException:
        pass
    view["events"] = [{"time": e.get("lastTimestamp") or e.get("eventTime") or "", "type": e.get("type"), "reason": e.get("reason"), "message": e.get("message", "")[:300]}
                      for e in sorted(events, key=lambda e: e.get("lastTimestamp") or e.get("eventTime") or "")][-15:]
    return view


@router.get("/api/k8s/vms/{cluster}/{ns}/{name}/credentials")
def credentials(cluster: str, ns: str, name: str, request: Request):
    user = request.state.user
    need_service(user)
    find_vm(user, cluster, ns, name)
    if not core.can(user, "instances.operate"):
        raise HTTPException(403, "Your role cannot see login details.")
    data = clusters.kube(cluster, "GET", f"/api/v1/namespaces/{ns}/secrets/{name}-login").get("data", {})
    decode = lambda k: base64.b64decode(data.get(k, "")).decode() if data.get(k) else ""
    return {"user": decode("user") or LOGIN_USER, "password": decode("password")}


@router.post("/api/k8s/vms/{cluster}/{ns}/{name}/{action}")
def vm_action(cluster: str, ns: str, name: str, action: str, request: Request):
    user = request.state.user
    need_service(user)
    if action not in ("start", "stop", "restart"):
        raise HTTPException(404, "Unknown action.")
    find_vm(user, cluster, ns, name)
    clusters.kube(cluster, "PUT", f"/apis/subresources.kubevirt.io/v1/namespaces/{ns}/virtualmachines/{name}/{action}", {})
    return {"ok": True}


class FirewallSpec(BaseModel):
    groups: List[str]


@router.put("/api/k8s/vms/{cluster}/{ns}/{name}/firewall")
def set_firewall(cluster: str, ns: str, name: str, body: FirewallSpec, request: Request):
    user = request.state.user
    need_service(user)
    find_vm(user, cluster, ns, name)
    apply_firewall(cluster, ns, name, body.groups)
    patch = {"metadata": {"annotations": {"vmm.io/firewall": ",".join(body.groups)}}}
    clusters.kube(cluster, "PATCH", f"/apis/kubevirt.io/v1/namespaces/{ns}/virtualmachines/{name}", patch, "application/merge-patch+json")
    return {"ok": True}


@router.delete("/api/k8s/vms/{cluster}/{ns}/{name}")
def delete_vm(cluster: str, ns: str, name: str, request: Request):
    user = request.state.user
    need_service(user)
    find_vm(user, cluster, ns, name)
    clusters.kube(cluster, "DELETE", f"/apis/kubevirt.io/v1/namespaces/{ns}/virtualmachines/{name}")       # its disk (DataVolume) goes with it
    remove_parts(cluster, ns, name)
    return {"ok": True}


# ------------------------------------------------- console (VNC over websocket) ---
@router.websocket("/api/k8s/console/{cluster}/{ns}/{name}")
async def console(ws: WebSocket, cluster: str, ns: str, name: str):
    """Bridges the browser's noVNC to KubeVirt's VNC subresource on the cluster's API."""
    origin = ws.headers.get("origin")
    own = {(ws.headers.get(h) or "").lower() for h in ("host", "x-forwarded-host")} - {""}
    if origin and urllib.parse.urlsplit(origin).netloc.lower() not in own:
        await ws.close(code=1008)
        return
    user = core.profile(core.session_user(ws.cookies.get(core.COOKIE)))
    if user is None or "k8s" not in user.get("services", []) or not core.can(user, "instances.operate"):
        await ws.close(code=1008)
        return
    try:
        await run_in_threadpool(find_vm, user, cluster, ns, name)
        conn = clusters.connection(cluster)
    except HTTPException:
        await ws.close(code=1011)
        return
    import websockets
    url = conn["server"].replace("https://", "wss://", 1) + f"/apis/subresources.kubevirt.io/v1/namespaces/{urllib.parse.quote(ns)}/virtualmachineinstances/{urllib.parse.quote(name)}/vnc"
    headers = [("Authorization", "Bearer " + conn["token"])] if conn.get("token") else []
    try:
        try:
            upstream = await websockets.connect(url, ssl=conn["ctx"], additional_headers=headers, subprotocols=["plain.kubevirt.io"], max_size=None, open_timeout=15)
        except TypeError:          # websockets before 14
            upstream = await websockets.connect(url, ssl=conn["ctx"], extra_headers=headers, subprotocols=["plain.kubevirt.io"], max_size=None, open_timeout=15)
    except Exception as err:
        print(f"k8s console {cluster}/{ns}/{name}: {err}", flush=True)
        await ws.close(code=1011)
        return
    await ws.accept(subprotocol="binary" if "binary" in ws.scope.get("subprotocols", []) else None)

    async def browser_to_vm():
        while True:
            await upstream.send(await ws.receive_bytes())

    async def vm_to_browser():
        async for message in upstream:
            await ws.send_bytes(message if isinstance(message, bytes) else message.encode())

    tasks = [asyncio.create_task(browser_to_vm()), asyncio.create_task(vm_to_browser())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await upstream.close()
        try:
            await ws.close()
        except Exception:
            pass
