# Keystone site controller (docs/keystone.md). Build from the repository root:
#   docker build -f keystone/Dockerfile -t keyup-keystone .
# MikroTik (RouterOS 7 container): build for the router's CPU and import the tar, e.g.
#   docker buildx build -f keystone/Dockerfile --platform linux/arm64 -o type=docker,dest=keystone-arm64.tar .
FROM python:3.12-slim AS build
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev && rm -rf /var/lib/apt/lists/*
COPY keystone/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --prefix=/install -r /tmp/requirements.txt

FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends wireguard-tools iproute2 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /install /usr/local
WORKDIR /opt/keyup
COPY lmrcommon ./lmrcommon
COPY edge/lmr_edge ./lmr_edge
COPY keystone/keystone ./keystone
ENV PYTHONPATH=/opt/keyup PYTHONUNBUFFERED=1
VOLUME ["/var/lib/keystone", "/etc/keystone"]
EXPOSE 8091/tcp 50010/udp
ENTRYPOINT ["python", "-m", "keystone", "-c", "/etc/keystone/keystone.yaml"]
