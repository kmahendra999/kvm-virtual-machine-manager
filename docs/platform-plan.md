# Platform plan: KVM and Kubernetes VMs in one portal

Status: 2026-12-12. Phases 1, 2, 3, 5 and 7 are built and tested; see the status under section 4.

## 1. What we are building

One portal that sells **virtual machines** to customers, AWS-style, from two kinds of infrastructure:

| | **KVM Virtual Machine Manager** (exists) | **VM on K8s** (new) |
|---|---|---|
| Runs on | KVM nodes (libvirt), managed over SSH | Kubernetes clusters with **KubeVirt** |
| Unit in a region | individual nodes | one or more clusters (3+ masters, N workers) |
| A customer VM is | a libvirt domain | a KubeVirt `VirtualMachine` (still a real QEMU/KVM machine, inside a pod) |
| Images | qcow2 / ISO on the node's storage | the same catalogue, imported by CDI into PVCs |
| Networks | Linux bridges and VLANs (netplan) | pod network + VLANs through Multus bridge attachments |

Shared by both: **Hardware** (iDRAC servers), **Regions** and the world map, **Alerts and notifications**, **Archive to S3**, accounts, tenants, quotas, images catalogue, key pairs, firewall groups, activity log.

Both products give customers **VMs only** (no containers, no raw Kubernetes access).

## 2. How the pieces fit

```
Hardware (iDRAC)  ── every physical server, its health, power, firmware
   │  assign a role to each server
   ├── KVM node        → region R  → KVM Virtual Machine Manager
   ├── K8s master      → cluster C (region R)  ┐
   ├── K8s worker      → cluster C (region R)  ┘→ VM on K8s
   └── unassigned / spare

Region (Mumbai, Delhi, Frankfurt, LA, ...)
   ├── KVM nodes (0..n)
   └── Kubernetes clusters (0..n), each 3+ masters and workers

Customer account (tenant) ── approved by an admin
   ├── allowed services: KVM, Kubernetes, or both
   ├── allowed regions, quotas (vCPU, memory, disk, instances, IPs)
   └── users of the account (owner + members)
```

A customer launching a VM picks **service** (KVM or Kubernetes), **region**, (for Kubernetes) the **cluster** or "any cluster in the region", image, size, key pair, network and firewall group, like AWS picks a region and an instance type.

## 3. Components to build

### 3.1 Core refactor (needed by everything else)
- **Compute providers.** Today `app.py` talks to libvirt directly everywhere. Introduce one provider interface
  (list, get, launch, start/stop/reboot, delete, console, resize, volumes, interfaces, snapshot) with two
  implementations: `KvmProvider` (today's code, moved) and `KubevirtProvider` (new). Every instance carries a
  `service` (`kvm` or `k8s`) and a `location` (node, or cluster + namespace).
- **Data store.** Accounts, sign-ups, clusters and usage outgrow JSON files. Move to **SQLite** (one file in the
  data volume, no new container), with a migration from the current JSON files.
- Split `app.py` (274 KB) into modules: `auth`, `accounts`, `kvm`, `kubevirt`, `images`, `network`, `regions`.

### 3.2 Hardware → roles
- On the Servers page, give each server a **role**: KVM node, K8s master, K8s worker, spare; and a region.
- "KVM node" feeds today's Add node. "K8s master/worker" feeds a cluster.
- Alerts from iDRAC stay common; a server's alert names the node or cluster it serves.

### 3.3 Kubernetes clusters (admin)
- **Phase A — register an existing cluster:** admin gives a name, region and a kubeconfig (service account
  token with limited rights, stored encrypted). The portal checks: API reachable, version, nodes ready,
  KubeVirt and CDI installed (offers to install them), a storage class for VM disks, Multus for VLANs.
- **Phase B — build a cluster from servers:** pick 3+ servers with role K8s master and any workers; the portal
  installs **RKE2** over SSH (HA control plane with a virtual IP via kube-vip), then KubeVirt, CDI, Multus and
  the storage layer. Add or remove workers later from the same page.
- Cluster page: health of masters and workers, capacity (CPU, memory, storage), VMs on it, version, upgrades.
- The region map and the network diagram show clusters next to KVM nodes.

### 3.4 VMs on Kubernetes (customer and admin)
- Each tenant gets its own **namespace** per cluster, with a ResourceQuota mirroring the portal quota.
- Launch: image from the shared catalogue imported by **CDI** (DataVolume), cloud-init for users, keys and
  startup scripts (same forms as KVM), Windows through the same unattended answer files.
- Day-2: start, stop, restart, console (KubeVirt VNC, proxied through the portal like noVNC today), resize,
  add disks (PVCs), add interfaces (Multus), snapshots (VolumeSnapshot), live migration between workers
  (needs ReadWriteMany storage).
- Firewall groups become **NetworkPolicies** for pod-network interfaces; VLAN interfaces stay outside them, as
  on KVM.
- Storage for VM disks: **Longhorn** (simple, ReadWriteMany for live migration) or **Rook-Ceph** for large
  clusters. Decision needed (see section 6).

### 3.5 Sign-up, approval and access (AWS-like accounts)
- Public **Sign up** page: name, company, email, phone, country, password; email verification link; bot
  protection (Cloudflare Turnstile, since the portal is published through Cloudflare).
- New sign-ups land in **Pending approval** with no access at all.
- Admin page **Sign-up requests**: approve or reject; on approval choose the account (new tenant or existing),
  allowed services (KVM / Kubernetes / both), allowed regions, quotas and role. The customer gets an email.
- Customer self-service: own profile, password, **MFA (TOTP)**, password reset by email, API keys.
- Today's roles stay for staff; customers get an account-owner and account-member role limited to their tenant.

### 3.6 Customer console (the "AWS" part)
- A customer sees only their account: EC2-style **Instances**, **Launch instance**, **Images**, **Key pairs**,
  **Security groups** (firewall groups), **Volumes**, **Snapshots**, **Usage**, region picker at the top.
- **Instance types** (catalogue managed by admins, for example `g1.small` 1 vCPU/2 GB, `g1.large`, `c1.xlarge`)
  instead of free numbers; admins can still allow custom sizes per account.
- **Usage metering**: per-hour records of vCPU, memory, disk and IPs per instance and account, as the basis for
  billing later; monthly usage report per account.
- API with keys for automation; later a CLI or Terraform provider.

### 3.7 Common alerting
- Extend today's alerts with: cluster API unreachable, master or worker NotReady, KubeVirt VM failed or
  evicted, storage nearly full, quota nearly used up, new sign-up waiting.

### 3.8 Kubernetes console for administrators and developers (no CLI needed)
Everything a Kubernetes developer would otherwise do with `kubectl`, `virtctl` or SSH, from the portal. Super
administrators only for the powerful parts; every action is written to the activity log.
- **Cluster overview:** nodes (masters and workers) with readiness, CPU, memory, pressure, taints and labels;
  cordon, drain and uncordon a node; component versions (Kubernetes, KubeVirt, CDI, Multus, Longhorn).
- **Upgrades:** see the versions available; upgrade Kubernetes (RKE2 through its system-upgrade-controller,
  one node at a time, masters first) and KubeVirt / CDI / Longhorn (operator version bump), with a pre-check
  (all nodes Ready, etcd healthy, VMs that would move) and progress shown per node.
- **Tenants → namespaces:** each tenant is a namespace with a ResourceQuota and LimitRange made from its quota.
- **Firewall groups → NetworkPolicies:** the same firewall groups as on KVM, applied to VMs as NetworkPolicies
  (inbound and outbound rules), plus a raw NetworkPolicy editor for developers.
- **VM images:** golden images as CDI DataVolumes / DataSources per cluster (upload an ISO or qcow2, import
  from a URL), shared to tenants; the same image catalogue as KVM.
- **VMs and VMIs:** list, start, stop, restart, live-migrate, console (VNC and serial), events and logs of the
  virt-launcher pod.
- **Resource browser:** every object (pods, services, PVCs, storage classes, NADs, CRDs) by namespace, with
  view YAML, edit and apply YAML, delete, and events; pod logs and a shell into a pod.
- **Cluster terminal (super administrators):** a terminal in the browser with `kubectl`, `virtctl` and `helm`
  already pointed at the chosen cluster, for anything the pages don't cover. It runs inside the portal, not on
  the masters, and the session is recorded in the activity log.

## 4. Phases

| Phase | Delivers | Depends on |
|---|---|---|
| 0 | Core refactor: SQLite store, provider interface, `service` on instances; nothing visible changes | – |
| 1 | Sign-up, email verification, approval, entitlements (services, regions, quotas), customer roles | 0 |
| 2 | Kubernetes clusters, phase A: register a cluster, health, install KubeVirt/CDI/Multus, map shows clusters | 0 |
| 3 | VMs on Kubernetes: launch, console, start/stop, delete, quotas, tenant namespaces | 2 |
| 4 | Customer console: instance types, region picker, volumes, snapshots, usage metering | 1, 3 |
| 5 | Hardware roles and cluster build from servers (RKE2, 3 masters, add workers) | 2 |
| 6 | Kubernetes VLANs (Multus), firewall as NetworkPolicy, live migration, cluster alerts | 3 |
| 7 | Kubernetes console (3.8): resource browser and YAML, cluster terminal, cordon/drain, component upgrades | 2 |

Status (2026-12-12): phase 1 is built (sign-up, approval, services per account). Phase 0's move to SQLite is
deferred; accounts and sign-ups still use the JSON files the rest of the portal uses. The product is now
called **VM Manager**. Parts of phase 7 come together with phase 2, so the cluster pages are useful at once.

Status (2026-12-12, later): built and tested on a real test cluster (mumbai-k8s-1: 3 masters and 1 worker made
by the portal on kvm-node1, RKE2 v1.37, KubeVirt v1.10, CDI v1.67, Longhorn v1.13):
- The menu shows one service at a time (KVM or Kubernetes) under the shared items (hardware, alerts, access).
- Clusters: build over SSH (through a jump host when the servers sit on a private network, with an API address
  for a load balancer), register an existing cluster, add servers, cordon/drain, upgrades of Kubernetes (node by
  node, newer versions only), KubeVirt, CDI and Longhorn. Superadmins get a resource browser with YAML and logs,
  Apply YAML, and a console that runs commands as root on a chosen server. VMs run on workers only when the
  cluster has workers, so masters keep their room for the control plane.
- VMs on Kubernetes for customers: sizes, image catalogue (CDI imports; adding images is superadmin-only),
  key pairs and a generated password through cloud-init, SSH through a NodePort, VNC console in the browser,
  start, stop, restart, delete, firewall groups as NetworkPolicies, one namespace per tenant with an isolation
  policy (other tenants' pods cannot reach in), quotas checked under the launch lock.
- Not yet: Multus VLANs, volumes and snapshots, live migration, usage metering (phases 4 and 6).

Each phase is tested on a throwaway copy of the portal before it goes live, as today.

## 5. How we test without new hardware

No Kubernetes cluster exists yet. For development we build one out of **real KVM machines** made by the portal
itself: 3 small masters (2 vCPU, 4 GB) and 1–2 workers (4 vCPU, 8 GB) on kvm-node1..3, with RKE2. VMs inside
that cluster run with KubeVirt's software emulation, because the nodes are already virtual (Hyper-V → KVM →
KubeVirt); slow, but enough to prove every function. Production clusters on bare metal run at full speed.

## 6. Decisions (taken with the recommended options)

1. **Kubernetes distribution** for clusters the portal builds: RKE2 (recommended: secure defaults, HA, simple
   install), kubeadm, or k3s.
2. **VM disk storage on clusters:** Longhorn (recommended to start) or Rook-Ceph.
3. **One portal or two:** one portal with a customer view and an admin view (recommended), or a separate
   customer site.
4. **Product name:** **VM Manager**, with "KVM virtual machines" and "VMs on Kubernetes" as its two services.
5. **Email** for sign-up verification and approvals: reuse the SMTP settings of Alerts and notifications.
6. **Where to start:** phase 1 (accounts and approval) first, then phase 2 with the console of phase 7.
