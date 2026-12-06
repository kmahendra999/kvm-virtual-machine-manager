# KVM Virtual Machine Manager

A web portal for running virtual machines on your own KVM servers, as a replacement for virt-manager.
It talks to plain libvirt on each server: no agents on the nodes, and every instance stays an ordinary KVM machine
that `virsh` can manage when the portal is off. The portal itself runs in a Docker container or as a service on a node.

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

## Demo video

A 15-minute walk through the portal on a two-node lab: images, networks, nodes, storage, tenants, launching Linux and Windows
instances, the console, and the instance details. No sound. The moments where passwords were typed are blurred.

[![Demo video: click to watch](docs/video/demo-poster.jpg)](docs/video/demo.mp4)

Click the picture to open the video ([docs/video/demo.mp4](docs/video/demo.mp4), 21 MB).

## What it does

- **Instances:** launch Linux and Windows from a form (Ubuntu, AlmaLinux, CentOS Stream, Windows Server 2019/2022, Windows 11),
  start, stop, console in the browser, resize, add disks and network interfaces, change addresses, manage users inside the
  instance, move an instance to another node.
- **Images:** built-in cloud images, your own images captured from an instance, uploaded disk images and ISO installers.
- **Launch options:** several users with passwords, key pairs and sudo, startup scripts, firewall rules, GPU passthrough, storage choice.
- **Hardware (Dell iDRAC8 and iDRAC9):** add a physical server by the address of its controller; see health, sensors, inventory, logs and jobs; power it on and off; manage disks and RAID, boot order, BIOS settings, virtual media and configuration profiles; update firmware, run diagnostics and collect the support report; and change the controller's own network, services, alerts and accounts. Uses Redfish; nothing is installed on the server. A simulator for trying it without hardware is included (`docker-compose.sim.yml`).
- **Monitoring:** the portal looks at every server and node at a fixed pace and keeps power, temperatures, fan speeds, health and load as history with charts. Alert rules for nodes, servers and server components send to Slack, Microsoft Teams, any webhook or e-mail. Once a day the servers' logs and the history go to an S3-compatible bucket, files older than a chosen number of days are removed there, and old history can be read back from the bucket.
- **Active Directory:** add a domain once (name servers, join account, groups that may sign in); a Windows instance launched with it joins the domain during setup, so domain users sign in and no local users are needed.
- **Networking:** VLANs per node, IP pools per region with automatic addresses, firewall groups.
- **Organisation:** regions, nodes, tenants with quotas, users with roles (built-in and custom), per-user scope.
- **Administration:** activity log, security check of nodes and instances, rotation of the portal's SSH key, logo.

## Layout

| Path | What |
|---|---|
| `portal/backend/app.py` | The whole backend: FastAPI + libvirt |
| `portal/frontend/` | The web page (plain JavaScript, no build step) |
| `portal/deploy/install.sh` | Installs the portal as a systemd service on the controller node |
| `Dockerfile`, `docker-compose.yml` | The portal as a container, with its data in a volume |
| `scripts/node/provision-vm.sh` | Creates one instance on a node (cloud-init for Linux, unattended setup for Windows) |
| `portal/backend/hardware.py`, `portal/frontend/hardware.js` | The Hardware section: physical servers through their iDRAC (Redfish) |
| `scripts/sim/idrac_sim.py` | A small iDRAC simulator for testing the Hardware section without real servers |
| `scripts/node/setup-vlans.sh` | Creates lab VLAN bridges on a node |
| `scripts/New-KvmNode.ps1` | Creates a KVM node as a Hyper-V machine on a Windows PC (for a lab) |
| `scripts/Deploy-Portal.ps1` | Copies the portal to the controller node and restarts it |
| `scripts/Install-AutoStart.ps1`, `scripts/Start-Portal.ps1` | Keep the portal running on a Windows PC and its fixed address up to date |
| `cloudflare/forwarder/` | A Cloudflare Worker that gives the portal a fixed workers.dev address |

## Requirements

- Nodes: Ubuntu 24.04 with KVM and libvirt (`qemu-kvm`, `libvirt-daemon-system`, `virtinst`, `cloud-image-utils`, `genisoimage`).
- Controller node (also a KVM node): Python 3 with `python3-libvirt`, `python3-fastapi`, `python3-uvicorn`, `python3-websockets`, `novnc`, `sshpass`.
  `install.sh` installs these.

## Install

There are two ways to run the portal. In both, the KVM nodes are ordinary servers and the instances are ordinary KVM machines;
only the portal itself differs.

### In a container (Linux, Windows, macOS)

Needs Docker with Compose (Docker Engine on Linux, Docker Desktop on Windows and macOS), and a network path from that
machine to the nodes' SSH port.

```bash
git clone https://github.com/kmahendra999/kvm-virtual-machine-manager.git
cd kvm-virtual-machine-manager
docker compose up -d --build
```

Then open `http://<that machine>:8080` and create the first account; it becomes the super administrator.
The portal starts with no nodes: add each KVM node on the Nodes page with its address, user name and password.
The portal installs its own SSH key on the node and uses the password only for that.

| Task | Command |
|---|---|
| Update to new code | `git pull`, then `docker compose up -d --build` |
| Watch the log | `docker compose logs -f` |
| Stop (data stays) | `docker compose down` |
| Another port | set `PORTAL_PORT`, for example `PORTAL_PORT=9090 docker compose up -d` |
| Back up the data | `docker run --rm -v kvm-virtual-machine-manager_kvm-portal-data:/data -v "$PWD":/backup ubuntu:24.04 tar czf /backup/kvm-portal-data.tgz -C /data .` |

The container restarts by itself after a crash and after the machine restarts.

#### On a Windows PC: start by itself, with a fixed public address

Docker Desktop only runs while someone is signed in to Windows, so on a Windows PC:

1. `powershell -ExecutionPolicy Bypass -File scripts\Install-AutoStart.ps1` adds a scheduled task that runs
   `scripts\Start-Portal.ps1` at sign-in and every 2 minutes. It starts Docker Desktop if it is not running, starts the portal
   and the Cloudflare quick tunnel (`docker-compose.tunnel.yml`), and writes what it did to `%LOCALAPPDATA%\kvm-portal-autostart.log`.
2. For an address that survives restarts without your own domain, deploy the small Worker in `cloudflare/forwarder` to a free
   Cloudflare account: `cd cloudflare\forwarder`, `npm install`, `npx wrangler login`, then run `scripts\Start-Portal.ps1` once.
   The portal is then at `https://kvm-portal.<your subdomain>.workers.dev`. The quick tunnel's own address changes whenever it
   restarts; the script deploys the Worker again pointing at the new one, so the fixed address is back within about two minutes.
3. To have the portal come back after a restart with no one at the PC, turn on automatic sign-in for the Windows account.

### As a service on a KVM node

On the controller node, with this repository copied to `~/kvm-portal` (`backend`, `frontend`, `deploy`, and `node/provision-vm.sh`):

```bash
bash ~/kvm-portal/deploy/install.sh
```

Then open `http://<controller>:8080` and create the first account; it becomes the super administrator.
Further nodes are added from the Nodes page with their address, user name and password.

## Data

None of the portal's data is part of this repository.

- **Container:** everything is in the Docker volume `kvm-portal-data` (mounted at `/data`): accounts, tenants, IP pools, keys,
  activity log, logo, the portal's SSH key and the nodes' host keys. The volume outlives restarts, crashes, rebuilds and
  `docker compose down`. Only `docker compose down -v` or `docker volume rm` deletes it.
- **Service on a node:** `~/.kvm-portal/` and `~/.ssh/` of the account that runs the portal.

Each settings file is written to a temporary file, flushed to disk and then swapped in, so a crash in the middle of a
change leaves the previous version intact. Instances, disks and images live on the nodes, not in the portal.
People are signed out when the portal restarts, and an instance launch that was running at that moment has to be started again.

## Notes

- The portal serves plain http on port 8080; put it behind HTTPS before using it outside a lab.
- Windows images are Microsoft evaluation media; you activate them with your own licence.
