#!/usr/bin/env bash
# Provisions one guest VM on this KVM node. Used by the portal and usable by hand.
#
#   provision-vm.sh --name web-01 --image ubuntu-24.04 [--vcpus 2] [--memory 2048]
#                   [--disk 20] [--data 10,20] [--net default] [--net vlan10=10.10.10.21/24]
#                   [--gpu 0000:01:00.0] [--ssh-key "ssh-ed25519 AAAA..."] [--filter NWFILTER]
#                   [--user alice] [--user-admin] [--user-key "ssh-ed25519 ..."] [--ssh-password-login]
#                   [--from-image /var/lib/libvirt/images/custom/<name>.qcow2]
#
# --from-image starts the VM from a captured (generalised) disk of the same OS as
# --image instead of the stock image / installer, which skips the OS install.
#
# Linux images (cloud image + cloud-init): ubuntu-22.04, ubuntu-24.04, almalinux-9, centos-stream-9
# Windows images (evaluation ISO + unattended install): windows-2019, windows-2022, windows-11
#
# Every VM gets an OS disk plus the data disks listed in --data (sizes in GB).
# --net may be repeated; "name=ip/prefix" sets a static address. --filter attaches
# a libvirt network filter (the VM's firewall) to every interface. --user adds an
# account and can be repeated; --user-admin and --user-key apply to the --user before
# them. The password of the Nth user is read from the EXTRA_USER_PASSWORD_N environment
# variable so that it never appears on a command line.
# The generated administrator login is stored in ~/vm-secrets/<name>.txt.
set -euo pipefail

NAME="" IMAGE="" VCPUS=2 MEM_MB=2048 DISK_GB=20 DATA="" SSH_KEY="" FILTER="" FROM_IMAGE=""
SSH_PWAUTH=false
ISO="" VM_DIR=""          # --iso: install by hand from this ISO; --disk-dir: storage folder for this VM's disks
IMAGE_HOME=""             # --image-dir: where downloaded images (base/) and installer discs (iso/) are kept on this node
XU_NAME=() XU_ADMIN=() XU_KEY=() XU_PASS=()      # additional users: --user starts one, --user-admin / --user-key apply to it
NETS=() GPUS=()
last_user() { [ ${#XU_NAME[@]} -gt 0 ] || { echo "$1 must come after --user." >&2; exit 1; }; echo $(( ${#XU_NAME[@]} - 1 )); }
while [ $# -gt 0 ]; do
    case "$1" in
        --name)    NAME="$2"; shift 2 ;;
        --image)   IMAGE="$2"; shift 2 ;;
        --vcpus)   VCPUS="$2"; shift 2 ;;
        --memory)  MEM_MB="$2"; shift 2 ;;
        --disk)    DISK_GB="$2"; shift 2 ;;
        --data)    DATA="$2"; shift 2 ;;
        --net)     NETS+=("$2"); shift 2 ;;
        --gpu)     GPUS+=("$2"); shift 2 ;;
        --ssh-key) SSH_KEY="$2"; shift 2 ;;
        --filter)  FILTER="$2"; shift 2 ;;
        --from-image) FROM_IMAGE="$2"; shift 2 ;;
        --iso)     ISO="$2"; shift 2 ;;
        --disk-dir) VM_DIR="$2"; shift 2 ;;
        --image-dir) IMAGE_HOME="$2"; shift 2 ;;
        --user)XU_NAME+=("$2"); XU_ADMIN+=(no); XU_KEY+=(""); shift 2 ;;
        --user-key) i=$(last_user --user-key) || exit 1; XU_KEY[$i]="$2"; shift 2 ;;
        --user-admin) i=$(last_user --user-admin) || exit 1; XU_ADMIN[$i]=yes; shift ;;
        --ssh-password-login) SSH_PWAUTH=true; shift ;;
        *) echo "Unknown option: $1" >&2; exit 1 ;;
    esac
done
[ ${#NETS[@]} -gt 0 ] || NETS=(default)

if ! [[ "$NAME" =~ ^[a-z0-9][a-z0-9-]{0,29}$ ]]; then
    echo "Invalid name '$NAME' (lowercase letters, digits and '-', max 30 characters)." >&2; exit 1
fi
for n in "$VCPUS" "$MEM_MB" "$DISK_GB"; do
    [[ "$n" =~ ^[0-9]+$ ]] || { echo "vcpus, memory and disk must be numbers." >&2; exit 1; }
done
for i in "${!XU_NAME[@]}"; do
    [[ "${XU_NAME[$i]}" =~ ^[a-z][a-z0-9_-]{0,30}$ ]] || { echo "Invalid user name '${XU_NAME[$i]}'." >&2; exit 1; }
    var="EXTRA_USER_PASSWORD_$(( i + 1 ))"       # passwords arrive in the environment, one variable per user
    pass="${!var:-}"
    [ "$i" -ne 0 ] || [ -n "$pass" ] || pass="${EXTRA_USER_PASSWORD:-}"
    XU_PASS+=("$pass")
done

STANDARD_DIR=/var/lib/libvirt/images
IMG_DIR="${IMAGE_HOME:-$STANDARD_DIR}"
MS="https://go.microsoft.com/fwlink"
FIRMWARE=bios WIN_INDEX=2 WIN_ADMIN=Administrator
case "$IMAGE" in
    ubuntu-22.04) KIND=linux; OSINFO=ubuntu22.04
        URL="https://cloud-images.ubuntu.com/jammy/current/jammy-server-cloudimg-amd64.img" ;;
    ubuntu-24.04) KIND=linux; OSINFO=ubuntu24.04
        URL="https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-amd64.img" ;;
    almalinux-9)  KIND=linux; OSINFO=almalinux9
        URL="https://repo.almalinux.org/almalinux/9/cloud/x86_64/images/AlmaLinux-9-GenericCloud-latest.x86_64.qcow2" ;;
    centos-stream-9) KIND=linux; OSINFO=centos-stream9
        URL="https://cloud.centos.org/centos/9-stream/x86_64/images/CentOS-Stream-GenericCloud-9-latest.x86_64.qcow2" ;;
    windows-2019) KIND=windows; OSINFO=win2k19; WIN_ISO="$IMG_DIR/iso/windows-server-2019-eval.iso"
        URL="$MS/p/?LinkID=2195167&clcid=0x409&culture=en-us&country=US" ;;
    windows-2022) KIND=windows; OSINFO=win2k22; WIN_ISO="$IMG_DIR/iso/windows-server-2022-eval.iso"
        URL="$MS/p/?LinkID=2195280&clcid=0x409&culture=en-us&country=US" ;;
    windows-11)   KIND=windows; OSINFO=win11; WIN_ISO="$IMG_DIR/iso/windows-11-enterprise-eval.iso"
        URL="$MS/?linkid=2289031&clcid=0x409&culture=en-us&country=us"
        FIRMWARE=uefi; WIN_INDEX=1; WIN_ADMIN=labadmin ;;      # client Windows: UEFI + TPM, no built-in Administrator
    generic-linux) KIND=linux; OSINFO=linux2022; URL=""
        [ -n "$ISO$FROM_IMAGE" ] || { echo "'generic-linux' needs --iso or --from-image." >&2; exit 1; } ;;
    *) echo "Unknown image '$IMAGE'." >&2; exit 1 ;;
esac
SAFE_PATH='^/[A-Za-z0-9_.+/-]+$'
[ -n "$VM_DIR" ] || VM_DIR="$IMG_DIR"
if ! [[ "$VM_DIR" =~ $SAFE_PATH ]] || [[ "$VM_DIR" == *..* ]] || ! sudo test -d "$VM_DIR"; then
    echo "Storage folder '$VM_DIR' does not exist on this node." >&2; exit 1
fi
FAMILY="$KIND"
if [ -n "$ISO" ]; then
    if ! [[ "$ISO" =~ $SAFE_PATH ]] || [[ "$ISO" == *..* ]] || ! sudo test -f "$ISO"; then
        echo "ISO '$ISO' does not exist on this node." >&2; exit 1
    fi
    KIND=iso              # no automatic setup: the user installs through the console
fi
for i in "${!XU_NAME[@]}"; do
    if [ "$KIND" = windows ] && [ -z "${XU_PASS[$i]}" ]; then
        echo "A Windows user needs a password (${XU_NAME[$i]})." >&2; exit 1
    fi
done

export LIBVIRT_DEFAULT_URI=qemu:///system

# Guests normally see the node's own CPU. Windows Server 2019 setup fails on very
# new processors ("could not configure Windows to run on this computer's
# hardware"), so it gets the newest older model this node can provide.
CPU_MODEL=host-passthrough
if [ "$IMAGE" = windows-2019 ]; then
    usable="$(virsh domcapabilities | grep "usable='yes'" | sed -e 's/<[^>]*>//g' -e 's/ //g')"
    CPU_MODEL=host-model
    for model in Skylake-Client-noTSX-IBRS Skylake-Client-IBRS Broadwell-noTSX-IBRS Haswell-noTSX-IBRS Westmere; do
        if grep -qx "$model" <<< "$usable"; then CPU_MODEL="$model"; break; fi
    done
fi

if virsh dominfo "$NAME" >/dev/null 2>&1; then
    echo "A VM named '$NAME' already exists." >&2; exit 1
fi

# ------------------------------------------------------- networks, firewall ---
# A --net value is "network", "network=ip/prefix" or "network=ip/prefix@gateway[@dns]".
NET_NAMES=() NET_IPS=() NET_GWS=() NET_DNS=() NET_MACS=()
for spec in "${NETS[@]}"; do
    net="${spec%%=*}"; ip="" gw="" dns=""
    [ "$spec" = "$net" ] || IFS=@ read -r ip gw dns <<< "${spec#*=}"
    virsh net-info "$net" >/dev/null 2>&1 || { echo "Network '$net' does not exist on this node." >&2; exit 1; }
    NET_NAMES+=("$net"); NET_IPS+=("$ip"); NET_GWS+=("$gw"); NET_DNS+=("$dns")
    NET_MACS+=("$(printf '52:54:00:%02x:%02x:%02x' $((RANDOM % 256)) $((RANDOM % 256)) $((RANDOM % 256)))")
done

FILTER_OPT=""
if [ -n "$FILTER" ]; then
    virsh nwfilter-dumpxml "$FILTER" >/dev/null 2>&1 || { echo "Firewall filter '$FILTER' does not exist." >&2; exit 1; }
    # IP filtering of bridged traffic needs the bridge netfilter module.
    if [ ! -e /proc/sys/net/bridge/bridge-nf-call-iptables ]; then
        sudo modprobe br_netfilter
        echo br_netfilter | sudo tee /etc/modules-load.d/kvm-portal-firewall.conf >/dev/null
    fi
    FILTER_OPT=",filterref.filter=$FILTER"
fi

# GPU passthrough: hand the whole PCI slot to the guest (a graphics card's audio
# function shares the slot and must travel with it).
GPU_ARGS=()
for gpu in "${GPUS[@]}"; do
    [[ "$gpu" =~ ^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]$ ]] || { echo "Invalid GPU address '$gpu'." >&2; exit 1; }
    [ -e "/sys/bus/pci/devices/$gpu" ] || { echo "GPU $gpu does not exist on this node." >&2; exit 1; }
    [ -e "/sys/bus/pci/devices/$gpu/iommu_group" ] || {
        echo "GPU passthrough is not enabled on this node (turn on VT-d/AMD-Vi in the firmware and intel_iommu=on / amd_iommu=on in the kernel)." >&2; exit 1; }
    for fn in /sys/bus/pci/devices/"${gpu%.*}".*; do
        dev="$(basename "$fn")"
        GPU_ARGS+=(--hostdev "pci_${dev//[:.]/_}")
    done
done

fetch() {   # fetch <url> <destination>   (downloads once, shared by all VMs)
    sudo test -f "$2" && return 0
    echo "Downloading $(basename "$2") (first use of this image on this node) ..."
    sudo mkdir -p "$(dirname "$2")"
    # One download per file at a time. A second launch of the same image, or a launch repeated after the portal was
    # restarted, waits here for the download that is already running instead of writing the same file as well.
    sudo flock "$2.lock" sh -c 'test -f "$2" || { wget -nv -c -O "$2.part" "$1" && mv "$2.part" "$2"; }' fetch "$1" "$2"
    sudo test -f "$2"
}
yaml_dq()    { printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g'; }
xml_escape() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }

if [ "$VM_DIR" = "$STANDARD_DIR" ] && ! virsh pool-info default >/dev/null 2>&1; then
    virsh pool-define-as default dir --target "$STANDARD_DIR" >/dev/null
    virsh pool-autostart default >/dev/null
    virsh pool-start default >/dev/null
fi

mkdir -p ~/vm-secrets && chmod 700 ~/vm-secrets
PASS="$(openssl rand -hex 8)Aa1!"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

if [ -n "$FROM_IMAGE" ]; then
    [[ "$FROM_IMAGE" =~ $SAFE_PATH ]] && [[ "$FROM_IMAGE" != *..* ]] && sudo test -f "$FROM_IMAGE" \
        || { echo "Image '$FROM_IMAGE' does not exist on this node." >&2; exit 1; }
    BASE_FMT="$(sudo qemu-img info --output=json "$FROM_IMAGE" | python3 -c 'import json,sys; print(json.load(sys.stdin)["format"])')"
    # The new disk can be larger than the image, never smaller.
    image_gb="$(sudo qemu-img info --output=json "$FROM_IMAGE" | python3 -c 'import json,sys; print(-(-json.load(sys.stdin)["virtual-size"] // 2**30))')"
    [ "$DISK_GB" -ge "$image_gb" ] || DISK_GB="$image_gb"
fi

DATA_SIZES=()
if [ -n "$DATA" ]; then IFS=',' read -r -a DATA_SIZES <<< "$DATA"; fi
[ ${#DATA_SIZES[@]} -le 4 ] || { echo "At most 4 data disks." >&2; exit 1; }
data_file() { echo "$VM_DIR/$NAME-data$(( $1 + 1 )).qcow2"; }

# -------------------------------------------------------- install from ISO ---
# A blank disk plus the ISO in the DVD drive. Nothing is set up automatically:
# the user runs the installer in the console and chooses the accounts there.
if [ "$KIND" = iso ]; then
    LOGIN_USER="(chosen during installation)"; PASS="(chosen during installation)"
    bus=virtio; nic=virtio
    [ "$FAMILY" = linux ] || { bus=sata; nic=e1000e; }          # Windows Setup has no virtio drivers
    echo "Creating disks ..."
    sudo qemu-img create -q -f qcow2 "$VM_DIR/$NAME.qcow2" "${DISK_GB}G"
    DISK_ARGS=(--disk "path=$VM_DIR/$NAME.qcow2,bus=$bus")
    for i in "${!DATA_SIZES[@]}"; do
        sudo qemu-img create -q -f qcow2 "$(data_file "$i")" "${DATA_SIZES[$i]}G"
        DISK_ARGS+=(--disk "path=$(data_file "$i"),bus=$bus")
    done
    NIC_ARGS=()
    for i in "${!NET_NAMES[@]}"; do
        NIC_ARGS+=(--network "network=${NET_NAMES[$i]},model=$nic,mac=${NET_MACS[$i]}$FILTER_OPT")
    done
    BOOT_ARGS=(--boot hd,cdrom)          # the blank disk falls through to the ISO; the installed disk wins afterwards
    if [ "$FIRMWARE" = uefi ]; then
        BOOT_ARGS=(--boot uefi,hd,cdrom --tpm backend.type=emulator,backend.version=2.0,model=tpm-crb)
    fi
    DRIVERS=()
    if [ "$FAMILY" = windows ]; then
        fetch "https://fedorapeople.org/groups/virt/virtio-win/direct-downloads/stable-virtio/virtio-win.iso" "$IMG_DIR/iso/virtio-win.iso"
        DRIVERS=(--disk "path=$IMG_DIR/iso/virtio-win.iso,device=cdrom,bus=sata")
    fi
    echo "Starting VM from the ISO ..."
    virt-install --name "$NAME" --memory "$MEM_MB" --vcpus "$VCPUS" --cpu "$CPU_MODEL" \
        --import "${BOOT_ARGS[@]}" "${DISK_ARGS[@]}" --disk "path=$ISO,device=cdrom,bus=sata" "${DRIVERS[@]}" \
        --os-variant "$OSINFO" "${NIC_ARGS[@]}" "${GPU_ARGS[@]}" \
        --channel unix,target.type=virtio,target.name=org.qemu.guest_agent.0 \
        --graphics vnc,listen=127.0.0.1 --noautoconsole
    echo "The installer is waiting: open the console (Connect) and install the operating system."
fi

# ------------------------------------------------------------------ Linux ---
if [ "$KIND" = linux ]; then
    LOGIN_USER=labadmin
    BASE_FMT="${BASE_FMT:-qcow2}"
    if [ -n "$FROM_IMAGE" ]; then
        BASE="$FROM_IMAGE"
    else
        BASE="$IMG_DIR/base/$(basename "$URL")"
        fetch "$URL" "$BASE"
    fi

    echo "Creating disks ..."
    sudo qemu-img create -q -f qcow2 -F "$BASE_FMT" -b "$BASE" "$VM_DIR/$NAME.qcow2" "${DISK_GB}G"
    DISK_ARGS=(--disk "path=$VM_DIR/$NAME.qcow2,bus=virtio")
    LETTERS=(b c d e)
    FS_SETUP="" MOUNTS=""
    for i in "${!DATA_SIZES[@]}"; do
        sudo qemu-img create -q -f qcow2 "$(data_file "$i")" "${DATA_SIZES[$i]}G"
        DISK_ARGS+=(--disk "path=$(data_file "$i"),bus=virtio")
        mnt="/data"; [ "$i" -eq 0 ] || mnt="/data$(( i + 1 ))"
        FS_SETUP+="  - {device: /dev/vd${LETTERS[$i]}, filesystem: ext4, label: data$(( i + 1 )), partition: none}"$'\n'
        MOUNTS+="  - [LABEL=data$(( i + 1 )), $mnt, ext4, \"defaults,nofail\", \"0\", \"2\"]"$'\n'
    done

    {
        cat <<EOF
#cloud-config
hostname: $NAME
manage_etc_hosts: true
users:
  - name: $LOGIN_USER
    shell: /bin/bash
    sudo: ALL=(ALL) NOPASSWD:ALL
    lock_passwd: false
EOF
        if [ -n "$SSH_KEY" ]; then printf '    ssh_authorized_keys:\n      - %s\n' "$SSH_KEY"; fi
        for i in "${!XU_NAME[@]}"; do
            printf '  - name: %s\n    shell: /bin/bash\n' "${XU_NAME[$i]}"
            if [ "${XU_ADMIN[$i]}" = yes ]; then printf '    sudo: ALL=(ALL) NOPASSWD:ALL\n'; fi
            if [ -n "${XU_PASS[$i]}" ]; then printf '    lock_passwd: false\n'; else printf '    lock_passwd: true\n'; fi
            if [ -n "${XU_KEY[$i]}" ]; then printf '    ssh_authorized_keys:\n      - %s\n' "${XU_KEY[$i]}"; fi
        done
        printf 'chpasswd:\n  expire: false\n  users:\n    - {name: %s, password: "%s", type: text}\n' "$LOGIN_USER" "$PASS"
        for i in "${!XU_NAME[@]}"; do
            [ -z "${XU_PASS[$i]}" ] || printf '    - {name: %s, password: "%s", type: text}\n' "${XU_NAME[$i]}" "$(yaml_dq "${XU_PASS[$i]}")"
        done
        if [ -n "${STARTUP_SCRIPT_B64:-}" ]; then      # the user's own first-boot script, run last (see runcmd below)
            printf 'write_files:\n  - path: /var/lib/kvm-portal/startup.sh\n    permissions: "0700"\n    encoding: b64\n    content: %s\n' "$STARTUP_SCRIPT_B64"
        fi
        cat <<EOF
ssh_pwauth: $SSH_PWAUTH
packages:
  - qemu-guest-agent
runcmd:
  - [sh, -c, "if [ -f /etc/sysconfig/qemu-ga ]; then sed -i -e 's/^FILTER_RPC_ARGS=.*/FILTER_RPC_ARGS=/' -e 's/^BLOCK_RPCS=.*/BLOCK_RPCS=/' -e 's/^BLACKLIST_RPC=.*/BLACKLIST_RPC=/' /etc/sysconfig/qemu-ga; command -v semanage >/dev/null || dnf -y -q install policycoreutils-python-utils; semanage permissive -a virt_qemu_ga_t || true; fi"]
  - systemctl enable qemu-guest-agent
  - systemctl restart qemu-guest-agent
EOF
        if [ -n "${STARTUP_SCRIPT_B64:-}" ]; then
            cat <<'EOF'
  - [sh, -c, "cd /root; f=/var/lib/kvm-portal/startup.sh; log=/var/log/kvm-portal-startup.log; if head -c 2 $f | grep -q '#!'; then $f > $log 2>&1; else bash $f > $log 2>&1; fi; echo \"exit code $?\" >> $log; chmod 600 $log"]
EOF
        fi
        if [ -n "$FS_SETUP" ]; then printf 'fs_setup:\n%smounts:\n%s' "$FS_SETUP" "$MOUNTS"; fi
    } > "$TMP/user-data"

    printf 'instance-id: %s-%s\nlocal-hostname: %s\n' "$NAME" "$(date +%s)" "$NAME" > "$TMP/meta-data"

    {
        printf 'version: 2\nethernets:\n'
        for i in "${!NET_NAMES[@]}"; do
            printf '  net%s:\n    match:\n      macaddress: "%s"\n    set-name: net%s\n' "$i" "${NET_MACS[$i]}" "$i"
            if [ -n "${NET_IPS[$i]}" ]; then
                printf '    addresses:\n      - %s\n' "${NET_IPS[$i]}"
                [ -z "${NET_GWS[$i]}" ] || printf '    routes:\n      - to: default\n        via: %s\n' "${NET_GWS[$i]}"
                [ -z "${NET_DNS[$i]}" ] || printf '    nameservers:\n      addresses: [%s]\n' "${NET_DNS[$i]}"
            elif [[ "${NET_NAMES[$i]}" == vlan* ]]; then
                printf '    dhcp4: false\n'
            else
                printf '    dhcp4: true\n'
            fi
        done
    } > "$TMP/network-config"

    cloud-localds --network-config="$TMP/network-config" "$TMP/seed.iso" "$TMP/user-data" "$TMP/meta-data"
    sudo mv "$TMP/seed.iso" "$VM_DIR/$NAME-seed.iso"
    sudo chmod 600 "$VM_DIR/$NAME-seed.iso"

    NIC_ARGS=()
    for i in "${!NET_NAMES[@]}"; do
        NIC_ARGS+=(--network "network=${NET_NAMES[$i]},model=virtio,mac=${NET_MACS[$i]}$FILTER_OPT")
    done

    echo "Starting VM ..."
    virt-install --name "$NAME" --memory "$MEM_MB" --vcpus "$VCPUS" --cpu host-passthrough \
        --import "${DISK_ARGS[@]}" --disk "path=$VM_DIR/$NAME-seed.iso,device=cdrom" \
        --os-variant "$OSINFO" "${NIC_ARGS[@]}" "${GPU_ARGS[@]}" \
        --graphics vnc,listen=127.0.0.1 --noautoconsole
fi

# ---------------------------------------------------------------- Windows ---
if [ "$KIND" = windows ]; then
    LOGIN_USER="$WIN_ADMIN"
    VIRTIO_ISO="$IMG_DIR/iso/virtio-win.iso"
    [ -n "$FROM_IMAGE" ] || fetch "$URL" "$WIN_ISO"
    fetch "https://fedorapeople.org/groups/virt/virtio-win/direct-downloads/stable-virtio/virtio-win.iso" "$VIRTIO_ISO"

    ATTRS='processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS" xmlns:wcm="http://schemas.microsoft.com/WMIConfig/2002/State"'
    COMPUTER="${NAME:0:15}"

    if [ "$FIRMWARE" = uefi ]; then
        OS_PARTITION=3
        PARTITIONS='<CreatePartitions>
            <CreatePartition wcm:action="add"><Order>1</Order><Type>EFI</Type><Size>300</Size></CreatePartition>
            <CreatePartition wcm:action="add"><Order>2</Order><Type>MSR</Type><Size>16</Size></CreatePartition>
            <CreatePartition wcm:action="add"><Order>3</Order><Type>Primary</Type><Extend>true</Extend></CreatePartition>
          </CreatePartitions>
          <ModifyPartitions>
            <ModifyPartition wcm:action="add"><Order>1</Order><PartitionID>1</PartitionID><Format>FAT32</Format><Label>System</Label></ModifyPartition>
            <ModifyPartition wcm:action="add"><Order>2</Order><PartitionID>3</PartitionID><Format>NTFS</Format><Label>Windows</Label><Letter>C</Letter></ModifyPartition>
          </ModifyPartitions>'
    else
        OS_PARTITION=2
        PARTITIONS='<CreatePartitions>
            <CreatePartition wcm:action="add"><Order>1</Order><Type>Primary</Type><Size>500</Size></CreatePartition>
            <CreatePartition wcm:action="add"><Order>2</Order><Type>Primary</Type><Extend>true</Extend></CreatePartition>
          </CreatePartitions>
          <ModifyPartitions>
            <ModifyPartition wcm:action="add"><Order>1</Order><PartitionID>1</PartitionID><Format>NTFS</Format><Label>System</Label><Active>true</Active></ModifyPartition>
            <ModifyPartition wcm:action="add"><Order>2</Order><PartitionID>2</PartitionID><Format>NTFS</Format><Label>Windows</Label><Letter>C</Letter></ModifyPartition>
          </ModifyPartitions>'
    fi

    local_account() {   # local_account <name> <password> <groups>
        printf '<LocalAccount wcm:action="add"><Name>%s</Name><Group>%s</Group><Password><Value>%s</Value><PlainText>true</PlainText></Password></LocalAccount>' \
            "$1" "$3" "$(xml_escape "$2")"
    }
    ACCOUNTS=""
    if [ "$WIN_ADMIN" = Administrator ]; then
        ADMIN_XML="<AdministratorPassword><Value>$PASS</Value><PlainText>true</PlainText></AdministratorPassword>"
    else
        ADMIN_XML=""
        ACCOUNTS+="$(local_account "$WIN_ADMIN" "$PASS" "Administrators")"
    fi
    for i in "${!XU_NAME[@]}"; do
        groups="Users;Remote Desktop Users"; [ "${XU_ADMIN[$i]}" = no ] || groups="Administrators"
        ACCOUNTS+="$(local_account "${XU_NAME[$i]}" "${XU_PASS[$i]}" "$groups")"
    done
    [ -z "$ACCOUNTS" ] || ACCOUNTS="<LocalAccounts>$ACCOUNTS</LocalAccounts>"

    # Client Windows (11) otherwise stops in the first-run wizard asking for a network / online account.
    CLIENT_SPECIALIZE=""
    if [ "$FIRMWARE" = uefi ]; then
        CLIENT_SPECIALIZE="<component name=\"Microsoft-Windows-Deployment\" $ATTRS>
      <RunSynchronous>
        <RunSynchronousCommand wcm:action=\"add\"><Order>1</Order>
          <Path>reg add HKLM\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\OOBE /v BypassNRO /t REG_DWORD /d 1 /f</Path>
        </RunSynchronousCommand>
      </RunSynchronous>
    </component>"
    fi

    ORDER=0 COMMANDS=""
    add_command() {     # add_command <command line, already XML-safe>
        ORDER=$(( ORDER + 1 ))
        COMMANDS+="<SynchronousCommand wcm:action=\"add\"><Order>$ORDER</Order><CommandLine>$1</CommandLine></SynchronousCommand>"$'\n'
    }
    # Setup discs move to the end of the alphabet first, so data disks get D:, E: ... (the portal removes the discs afterwards).
    add_command 'powershell -NoProfile -Command "$l = 90; Get-CimInstance Win32_Volume -Filter DriveType=5 | ForEach-Object { Set-CimInstance -InputObject $_ -Property @{DriveLetter = [string][char]$l + [char]58}; $l-- }"'
    add_command 'netsh advfirewall firewall add rule name="Allow ICMPv4" protocol=icmpv4:8,any dir=in action=allow'
    add_command 'netsh advfirewall firewall set rule group="remote desktop" new enable=Yes'
    if [ -n "$FROM_IMAGE" ]; then       # grow C: when the new disk is larger than the image
        add_command 'powershell -NoProfile -Command "$m = (Get-PartitionSupportedSize -DriveLetter C).SizeMax; if ($m -gt (Get-Partition -DriveLetter C).Size + 1GB) { Resize-Partition -DriveLetter C -Size $m }"'
    fi
    add_command 'powershell -NoProfile -Command "Get-Disk | Where-Object PartitionStyle -eq '"'RAW'"' | Initialize-Disk -PartitionStyle GPT -PassThru | New-Partition -AssignDriveLetter -UseMaximumSize | Format-Volume -FileSystem NTFS -NewFileSystemLabel Data -Confirm:$false"'
    for i in "${!NET_NAMES[@]}"; do
        [ -n "${NET_IPS[$i]}" ] || continue
        winmac="$(echo "${NET_MACS[$i]}" | tr 'a-f:' 'A-F-')"
        extra=""
        [ -z "${NET_GWS[$i]}" ] || extra+=" -DefaultGateway ${NET_GWS[$i]}"
        [ -z "${NET_DNS[$i]}" ] || extra+="; Set-DnsClientServerAddress -InterfaceIndex \$a.ifIndex -ServerAddresses ${NET_DNS[$i]}"
        add_command "powershell -NoProfile -Command \"\$a = Get-NetAdapter | Where-Object MacAddress -eq '$winmac'; New-NetIPAddress -InterfaceIndex \$a.ifIndex -IPAddress ${NET_IPS[$i]%/*} -PrefixLength ${NET_IPS[$i]#*/}$extra\""
    done
    add_command 'cmd /c "for %d in (D E F G H I J W X Y Z) do if exist %d:\virtio-win-guest-tools.exe start /wait %d:\virtio-win-guest-tools.exe /install /passive /norestart"'
    STARTUP_FILES=()
    if [ -n "${AD_JOIN_B64:-}" ]; then      # join an Active Directory domain: its users sign in, no local users are needed
        # The settings (with the join account's password) travel on the answer-file disc, like the administrator's
        # password; the portal deletes that disc when setup has finished. The computer joins before the user's own
        # startup script runs and is a member after the restart that ends the setup.
        printf '%s' "$AD_JOIN_B64" | base64 -d > "$TMP/ad-join.json"
        cat > "$TMP/ad-join.ps1" <<'EOF'
$ErrorActionPreference = 'Stop'
$dir = 'C:\ProgramData\kvm-portal'
New-Item -ItemType Directory -Force $dir | Out-Null
$log = "$dir\ad-join.log"
function Note($text) { Add-Content $log ("{0} {1}" -f (Get-Date -Format 'HH:mm:ss'), $text) }
try {
    $c = Get-Content (Join-Path $PSScriptRoot 'ad-join.json') -Raw | ConvertFrom-Json
    $servers = @($c.dns)
    Get-NetAdapter | Where-Object Status -eq 'Up' | ForEach-Object { Set-DnsClientServerAddress -InterfaceIndex $_.ifIndex -ServerAddresses $servers }
    Note "Name servers set to $($servers -join ', ')"
    $found = $false
    for ($i = 0; $i -lt 30 -and -not $found; $i++) {      # the network may need a moment after the address was set
        try { Resolve-DnsName -Name "_ldap._tcp.dc._msdcs.$($c.domain)" -Type SRV -DnsOnly -ErrorAction Stop | Out-Null; $found = $true }
        catch { Start-Sleep -Seconds 10 }
    }
    if (-not $found) { throw "the name servers $($servers -join ', ') do not answer for the domain $($c.domain). Check that the network of this instance reaches them." }
    $user = $c.user
    if ($user -notmatch '[\\@]') { $user = "$user@$($c.domain)" }
    $credential = New-Object System.Management.Automation.PSCredential($user, (ConvertTo-SecureString $c.password -AsPlainText -Force))
    $join = @{ DomainName = $c.domain; Credential = $credential; Force = $true }
    if ($c.ou) { $join.OUPath = $c.ou }
    Add-Computer @join
    Note "Joined $($c.domain) as $env:COMPUTERNAME"

    # Let the chosen domain groups in. The computer cannot look up domain names before its restart, so each group is
    # found in the directory with the join account and added to the local group by its identifier.
    $root = New-Object System.DirectoryServices.DirectoryEntry("LDAP://$($c.domain)", $user, $c.password)
    function Add-DomainGroup($group, $localSid) {
        try {
            $search = New-Object System.DirectoryServices.DirectorySearcher($root, "(&(objectClass=group)(|(sAMAccountName=$group)(cn=$group)))")
            $hit = $search.FindOne()
            if (-not $hit) { throw "the domain has no group with that name" }
            $sid = (New-Object System.Security.Principal.SecurityIdentifier($hit.Properties['objectsid'][0], 0)).Value
            $local = (Get-LocalGroup -SID $localSid).Name
            try { Add-LocalGroupMember -SID $localSid -Member $sid -ErrorAction Stop }
            catch {
                if ($_.Exception.Message -notmatch 'already a member') { ([ADSI]"WinNT://./$local,group").Add("WinNT://$sid") }
            }
            Note "Group '$group' added to '$local'"
        } catch { Note "WARNING group '$group' was not added: $($_.Exception.Message)" }
    }
    foreach ($group in @($c.login_groups)) { if ($group) { Add-DomainGroup $group 'S-1-5-32-555' } }      # Remote Desktop Users
    foreach ($group in @($c.admin_groups)) { if ($group) { Add-DomainGroup $group 'S-1-5-32-544' } }      # Administrators
    Note 'RESULT joined'
} catch {
    Note "RESULT failed: $($_.Exception.Message)"
}
EOF
        STARTUP_FILES+=("$TMP/ad-join.json" "$TMP/ad-join.ps1")
        add_command 'cmd /c "for %d in (D E F G H I J W X Y Z) do if exist %d:\ad-join.ps1 powershell -NoProfile -ExecutionPolicy Bypass -File %d:\ad-join.ps1"'
    fi
    if [ -n "${STARTUP_SCRIPT_B64:-}" ]; then     # the user's own first-start script travels on the setup disc and runs last
        printf '%s' "$STARTUP_SCRIPT_B64" | base64 -d > "$TMP/startup.ps1"
        cat > "$TMP/kvm-portal-run.ps1" <<'EOF'
$dir = 'C:\ProgramData\kvm-portal'
New-Item -ItemType Directory -Force $dir | Out-Null
Copy-Item (Join-Path $PSScriptRoot 'startup.ps1') "$dir\startup.ps1" -Force
& powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$dir\startup.ps1" *> "$dir\startup.log"
Add-Content "$dir\startup.log" "exit code $LASTEXITCODE"
EOF
        STARTUP_FILES+=("$TMP/startup.ps1" "$TMP/kvm-portal-run.ps1")
        add_command 'cmd /c "for %d in (D E F G H I J W X Y Z) do if exist %d:\kvm-portal-run.ps1 powershell -NoProfile -ExecutionPolicy Bypass -File %d:\kvm-portal-run.ps1"'
    fi
    add_command 'cmd /c "echo done &gt; C:\firstlogon-done.txt"'

    cat > "$TMP/autounattend.xml" <<EOF
<?xml version="1.0" encoding="utf-8"?>
<unattend xmlns="urn:schemas-microsoft-com:unattend">
  <settings pass="windowsPE">
    <component name="Microsoft-Windows-International-Core-WinPE" $ATTRS>
      <SetupUILanguage><UILanguage>en-US</UILanguage></SetupUILanguage>
      <InputLocale>en-US</InputLocale>
      <SystemLocale>en-US</SystemLocale>
      <UILanguage>en-US</UILanguage>
      <UserLocale>en-US</UserLocale>
    </component>
    <component name="Microsoft-Windows-Setup" $ATTRS>
      <DiskConfiguration>
        <WillShowUI>OnError</WillShowUI>
        <Disk wcm:action="add">
          <DiskID>0</DiskID>
          <WillWipeDisk>true</WillWipeDisk>
          $PARTITIONS
        </Disk>
      </DiskConfiguration>
      <ImageInstall>
        <OSImage>
          <InstallFrom>
            <MetaData wcm:action="add"><Key>/IMAGE/INDEX</Key><Value>$WIN_INDEX</Value></MetaData>
          </InstallFrom>
          <InstallTo><DiskID>0</DiskID><PartitionID>$OS_PARTITION</PartitionID></InstallTo>
          <WillShowUI>OnError</WillShowUI>
        </OSImage>
      </ImageInstall>
      <UserData>
        <AcceptEula>true</AcceptEula>
        <FullName>Lab</FullName>
        <Organization>Lab</Organization>
      </UserData>
    </component>
  </settings>
  <settings pass="specialize">
    <component name="Microsoft-Windows-Shell-Setup" $ATTRS>
      <ComputerName>$COMPUTER</ComputerName>
      <TimeZone>UTC</TimeZone>
    </component>
    <component name="Microsoft-Windows-TerminalServices-LocalSessionManager" $ATTRS>
      <fDenyTSConnections>false</fDenyTSConnections>
    </component>
    $CLIENT_SPECIALIZE
  </settings>
  <settings pass="oobeSystem">
    <component name="Microsoft-Windows-International-Core" $ATTRS>
      <InputLocale>en-US</InputLocale>
      <SystemLocale>en-US</SystemLocale>
      <UILanguage>en-US</UILanguage>
      <UserLocale>en-US</UserLocale>
    </component>
    <component name="Microsoft-Windows-Shell-Setup" $ATTRS>
      <OOBE>
        <HideEULAPage>true</HideEULAPage>
        <HideLocalAccountScreen>true</HideLocalAccountScreen>
        <HideOnlineAccountScreens>true</HideOnlineAccountScreens>
        <HideWirelessSetupInOOBE>true</HideWirelessSetupInOOBE>
        <ProtectYourPC>3</ProtectYourPC>
      </OOBE>
      <UserAccounts>
        $ADMIN_XML
        $ACCOUNTS
      </UserAccounts>
      <AutoLogon>
        <Enabled>true</Enabled>
        <Username>$WIN_ADMIN</Username>
        <LogonCount>1</LogonCount>
        <Password><Value>$PASS</Value><PlainText>true</PlainText></Password>
      </AutoLogon>
      <FirstLogonCommands>
$COMMANDS
      </FirstLogonCommands>
    </component>
  </settings>
</unattend>
EOF
    # Setup from the installer reads autounattend.xml; a generalised image reads unattend.xml.
    cp "$TMP/autounattend.xml" "$TMP/unattend.xml"
    genisoimage -quiet -J -r -V UNATTEND -o "$TMP/unattend.iso" "$TMP/autounattend.xml" "$TMP/unattend.xml" "${STARTUP_FILES[@]}"
    sudo mv "$TMP/unattend.iso" "$VM_DIR/$NAME-unattend.iso"
    sudo chmod 600 "$VM_DIR/$NAME-unattend.iso"

    echo "Creating disks ..."
    INSTALL_MEDIA=()
    if [ -n "$FROM_IMAGE" ]; then
        sudo qemu-img create -q -f qcow2 -F "$BASE_FMT" -b "$FROM_IMAGE" "$VM_DIR/$NAME.qcow2" "${DISK_GB}G"
    else
        sudo qemu-img create -q -f qcow2 "$VM_DIR/$NAME.qcow2" "${DISK_GB}G"
        INSTALL_MEDIA=(--disk "path=$WIN_ISO,device=cdrom,bus=sata")
    fi
    DISK_ARGS=(--disk "path=$VM_DIR/$NAME.qcow2,bus=sata")
    for i in "${!DATA_SIZES[@]}"; do
        sudo qemu-img create -q -f qcow2 "$(data_file "$i")" "${DATA_SIZES[$i]}G"
        DISK_ARGS+=(--disk "path=$(data_file "$i"),bus=sata")
    done

    # Emulated SATA + e1000e so Windows Setup needs no extra drivers.
    NIC_ARGS=()
    for i in "${!NET_NAMES[@]}"; do
        NIC_ARGS+=(--network "network=${NET_NAMES[$i]},model=e1000e,mac=${NET_MACS[$i]}$FILTER_OPT")
    done

    # Disk first, then DVD: the blank disk falls through to the Windows ISO on the
    # first boot and the installed disk wins afterwards.
    BOOT_ARGS=(--boot hd,cdrom)
    if [ "$FIRMWARE" = uefi ]; then
        BOOT_ARGS=(--boot uefi,hd,cdrom --tpm backend.type=emulator,backend.version=2.0,model=tpm-crb)
    fi

    if [ -n "$FROM_IMAGE" ]; then
        echo "Starting VM from the image (Windows runs its first-boot setup, a few minutes) ..."
    else
        echo "Starting VM (Windows installs unattended, 10-60 minutes) ..."
    fi
    virt-install --name "$NAME" --memory "$MEM_MB" --vcpus "$VCPUS" --cpu "$CPU_MODEL" \
        --import "${BOOT_ARGS[@]}" "${DISK_ARGS[@]}" "${INSTALL_MEDIA[@]}" \
        --disk "path=$VIRTIO_ISO,device=cdrom,bus=sata" \
        --disk "path=$VM_DIR/$NAME-unattend.iso,device=cdrom,bus=sata" \
        --os-variant "$OSINFO" "${NIC_ARGS[@]}" "${GPU_ARGS[@]}" \
        --channel unix,target.type=virtio,target.name=org.qemu.guest_agent.0 \
        --graphics vnc,listen=127.0.0.1 --noautoconsole

    if [ "$FIRMWARE" = uefi ] && [ -z "$FROM_IMAGE" ]; then
        # UEFI install media waits for "Press any key to boot from CD or DVD".
        for _ in $(seq 1 25); do
            virsh send-key "$NAME" KEY_ENTER >/dev/null 2>&1 || true
            sleep 1
        done
    fi
fi

( umask 077; printf 'vm: %s\nuser: %s\npassword: %s\n' "$NAME" "$LOGIN_USER" "$PASS" > ~/vm-secrets/"$NAME".txt )
echo "PROVISIONED $NAME"
