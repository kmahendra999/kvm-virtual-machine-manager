#!/usr/bin/env bash
# Creates lab VLAN networks on this KVM node (run once per node, needs sudo).
#
# Layout per VLAN id N:
#   lab0 (dummy trunk NIC) -> lab0.N (802.1Q sub-interface) -> brvlanN (bridge) -> libvirt network "vlanN"
# Guests attach to libvirt network "vlanN". To carry the VLANs to other nodes
# later, replace the dummy trunk "lab0" with a real NIC.
#
# Usage: setup-vlans.sh [vlan-id ...]        (default: 10 20 30)
set -euo pipefail

PARENT=lab0
VLANS="${*:-10 20 30}"
NETDIR=/etc/systemd/network
export LIBVIRT_DEFAULT_URI=qemu:///system

sudo modprobe dummy
sudo modprobe 8021q
printf 'dummy\n8021q\n' | sudo tee /etc/modules-load.d/kvm-lab.conf >/dev/null

sudo tee "$NETDIR/10-$PARENT.netdev" >/dev/null <<EOF
[NetDev]
Name=$PARENT
Kind=dummy
EOF

{
    printf '[Match]\nName=%s\n\n[Link]\nRequiredForOnline=no\n\n[Network]\nLinkLocalAddressing=no\n' "$PARENT"
    for id in $VLANS; do printf 'VLAN=%s.%s\n' "$PARENT" "$id"; done
} | sudo tee "$NETDIR/10-$PARENT.network" >/dev/null

for id in $VLANS; do
    sudo tee "$NETDIR/11-$PARENT.$id.netdev" >/dev/null <<EOF
[NetDev]
Name=$PARENT.$id
Kind=vlan

[VLAN]
Id=$id
EOF
    sudo tee "$NETDIR/11-$PARENT.$id.network" >/dev/null <<EOF
[Match]
Name=$PARENT.$id

[Link]
RequiredForOnline=no

[Network]
Bridge=brvlan$id
LinkLocalAddressing=no
EOF
    sudo tee "$NETDIR/12-brvlan$id.netdev" >/dev/null <<EOF
[NetDev]
Name=brvlan$id
Kind=bridge

[Bridge]
STP=no
EOF
    sudo tee "$NETDIR/12-brvlan$id.network" >/dev/null <<EOF
[Match]
Name=brvlan$id

[Link]
RequiredForOnline=no

[Network]
LinkLocalAddressing=no
ConfigureWithoutCarrier=yes
EOF
done

sudo chmod 644 "$NETDIR"/1[012]-*
sudo networkctl reload
sleep 3

for id in $VLANS; do
    if ! ip link show "brvlan$id" >/dev/null 2>&1; then
        echo "Bridge brvlan$id was not created (check: networkctl status)." >&2
        exit 1
    fi
    if ! virsh net-info "vlan$id" >/dev/null 2>&1; then
        xml="$(mktemp)"
        cat > "$xml" <<EOF
<network>
  <name>vlan$id</name>
  <forward mode='bridge'/>
  <bridge name='brvlan$id'/>
</network>
EOF
        virsh net-define "$xml" >/dev/null
        rm -f "$xml"
        virsh net-autostart "vlan$id" >/dev/null
        virsh net-start "vlan$id" >/dev/null
    fi
done

echo "--- interfaces"
ip -br link show | grep -E "^($PARENT|brvlan)" || true
echo "--- libvirt networks"
virsh net-list --all
