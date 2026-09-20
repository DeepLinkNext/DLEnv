# Supply a trusted digest-pinned Debian 12/CPython 3.12 base for the same architecture.
ARG BASE_IMAGE
FROM ${BASE_IMAGE}
USER root
RUN apt-get update && apt-get install -y --no-install-recommends bubblewrap ca-certificates iproute2 docker.io \
    && rm -rf /var/lib/apt/lists/*
# Build context: extracted platform release + prepared platform/task rootfs.
COPY release/ /tmp/uenv-release/
RUN python3 /tmp/uenv-release/scripts/install_release.py --bundle /tmp/uenv-release --prefix /opt/uenv/platform
RUN python3 -c "import subprocess; p=subprocess.run(['/opt/uenv/platform/bin/uenv-worker','--help'],capture_output=True,text=True); assert p.returncode == 2 and 'Usage: uenv-worker' in p.stderr, p.stderr"
COPY rootfs/ /opt/uenv/rootfs/
RUN test -x /opt/uenv/rootfs/opt/uenv/python/bin/python3 \
    && test -f /opt/uenv/rootfs/opt/uenv/runtime.json
COPY entrypoint.py /opt/uenv/worker-entrypoint.py
ENTRYPOINT ["/opt/uenv/platform/venv/bin/python", "/opt/uenv/worker-entrypoint.py"]
