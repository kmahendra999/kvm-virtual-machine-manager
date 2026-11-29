#!/bin/sh
# Starts the portal in its container. Prepares the data volume, then runs the portal as an unprivileged user.
set -eu

# The volume may arrive empty or owned by someone else (a fresh volume, a folder from the host).
install -d -m 700 /data/.ssh
install -d -m 700 /data/.kvm-portal
chown -R portal:portal /data

as_portal() { setpriv --reuid portal --regid portal --init-groups "$@"; }

# Key the portal uses to reach the nodes. Made once and kept in the volume.
if [ ! -f /data/.ssh/id_ed25519 ]; then
    as_portal ssh-keygen -q -t ed25519 -N "" -C kvm-portal -f /data/.ssh/id_ed25519
fi

# A write cut short by a crash leaves only a .tmp file beside the real one; the real file is intact.
rm -f /data/.kvm-portal/*.tmp

exec setpriv --reuid portal --regid portal --init-groups \
    python3 -m uvicorn app:app --host 0.0.0.0 --port 8080
