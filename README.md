# KVM Virtual Machine Manager

A web portal for running virtual machines on your own KVM servers, as a replacement for virt-manager.
It talks to plain libvirt on each server: no containers, no agents on the nodes, and every instance stays
an ordinary KVM machine that `virsh` can manage when the portal is off.

## Screenshots

All screenshots show sample items created for the purpose.

**Dashboard** — resources in the chosen region, node and tenant, tenant quota, node capacity.

![Dashboard](docs/screenshots/02-dashboard.png)

**Instances** — the list, and the details of one instance in tabs (details, users, security, networking, storage).

![Instance details](docs/screenshots/03-instance-details.png)

**Launch an instance** — image, size, users and key pairs, startup script, networks, firewall, storage.

![Launch an instance](docs/screenshots/04-launch-instance.png)

<details>
<summary>More screens: sign-in, images, startup scripts, roles, activity log</summary>

![Sign-in](docs/screenshots/01-sign-in.png)
![Images](docs/screenshots/05-images.png)
![Startup scripts](docs/screenshots/06-startup-scripts.png)
![Roles](docs/screenshots/07-roles.png)
![Activity log](docs/screenshots/08-activity-log.png)

</details>

## What it does

- **Instances:** launch Linux and Windows from a form (Ubuntu, AlmaLinux, CentOS Stream, Windows Server 2019/2022, Windows 11),
  start, stop, console in the browser, resize, add disks and network interfaces, change addresses, manage users inside the
  instance, move an instance to another node.
- **Images:** built-in cloud images, your own images captured from an instance, uploaded disk images and ISO installers.
- **Launch options:** several users with passwords, key pairs and sudo, startup scripts, firewall rules, GPU passthrough, storage choice.
- **Networking:** VLANs per node, IP pools per region with automatic addresses, firewall groups.
- **Organisation:** regions, nodes, tenants with quotas, users with roles (built-in and custom), per-user scope.
- **Administration:** activity log, security check of nodes and instances, rotation of the portal's SSH key, logo.

## Layout

| Path | What |
|---|---|
| `portal/backend/app.py` | The whole backend: FastAPI + libvirt |
| `portal/frontend/` | The web page (plain JavaScript, no build step) |
| `portal/deploy/install.sh` | Installs the portal as a systemd service on the controller node |
| `scripts/node/provision-vm.sh` | Creates one instance on a node (cloud-init for Linux, unattended setup for Windows) |
| `scripts/node/setup-vlans.sh` | Creates lab VLAN bridges on a node |
| `scripts/New-KvmNode.ps1` | Creates a KVM node as a Hyper-V machine on a Windows PC (for a lab) |
| `scripts/Deploy-Portal.ps1` | Copies the portal to the controller node and restarts it |

## Requirements

- Nodes: Ubuntu 24.04 with KVM and libvirt (`qemu-kvm`, `libvirt-daemon-system`, `virtinst`, `cloud-image-utils`, `genisoimage`).
- Controller node (also a KVM node): Python 3 with `python3-libvirt`, `python3-fastapi`, `python3-uvicorn`, `python3-websockets`, `novnc`, `sshpass`.
  `install.sh` installs these.

## Install

On the controller node, with this repository copied to `~/kvm-portal` (`backend`, `frontend`, `deploy`, and `node/provision-vm.sh`):

```bash
bash ~/kvm-portal/deploy/install.sh
```

Then open `http://<controller>:8080` and create the first account; it becomes the super administrator.
Further nodes are added from the Nodes page with their address, user name and password.

## Data

The portal keeps its data (accounts, tenants, IP pools, keys, activity log) in `~/.kvm-portal/` on the controller node.
None of it is part of this repository.

## Notes

- The portal serves plain http on port 8080; put it behind HTTPS before using it outside a lab.
- Windows images are Microsoft evaluation media; you activate them with your own licence.
