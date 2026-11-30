# KVM Virtual Machine Manager: the portal in a container.
# The KVM nodes stay ordinary servers; the portal reaches them over SSH.
# Same base and packages as the systemd install (portal/deploy/install.sh).
FROM ubuntu:24.04

RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      python3 python3-libvirt python3-fastapi python3-uvicorn python3-websockets \
      novnc spice-html5 openssh-client sshpass ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# Everything the portal must keep lives under /data (its home): accounts and settings in
# /data/.kvm-portal, its SSH key and the nodes' host keys in /data/.ssh.
RUN useradd --system --uid 10001 --home-dir /data --shell /bin/sh portal \
 && mkdir -p /data && chown portal:portal /data

COPY portal/backend /app/backend
COPY portal/frontend /app/frontend
COPY scripts/node/provision-vm.sh /app/node/provision-vm.sh
COPY portal/deploy/docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN sed -i 's/\r$//' /app/node/provision-vm.sh /usr/local/bin/docker-entrypoint.sh \
 && chmod 755 /usr/local/bin/docker-entrypoint.sh

ENV HOME=/data \
    PORTAL_DATA=/data/.kvm-portal \
    PORTAL_REMOTE_ONLY=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

VOLUME /data
EXPOSE 8080
WORKDIR /app/backend

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/auth/status', timeout=4)" || exit 1

ENTRYPOINT ["docker-entrypoint.sh"]
