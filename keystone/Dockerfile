# Keystone site controller (docs/keystone.md). Build from the repository root:
#   docker build -f keystone/Dockerfile -t keyup-keystone .
# MikroTik (RouterOS 7 container): build for the router's CPU and import the tar, e.g.
#   docker buildx build -f keystone/Dockerfile --platform linux/arm64 -o type=docker,dest=keystone-arm64.tar .
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends wireguard-tools iproute2 \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/keyup
COPY keystone/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
COPY lmrcommon ./lmrcommon
COPY edge/lmr_edge ./lmr_edge
COPY keystone/keystone ./keystone
ENV PYTHONPATH=/opt/keyup PYTHONUNBUFFERED=1
VOLUME ["/var/lib/keystone", "/etc/keystone"]
EXPOSE 8091/tcp 50010/udp
ENTRYPOINT ["python", "-m", "keystone", "-c", "/etc/keystone/keystone.yaml"]
