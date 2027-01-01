# Renovate moves the digest when the base image is rebuilt, which brings its fixes in.
FROM node:26-bookworm-slim@sha256:91800df00693b328158b9ed5ed77eb28d63afdba500fed37789eed57dc17e214

# renovate: datasource=pypi depName=cli-agent-orchestrator
ARG CAO_VERSION=2.8.0
# renovate: datasource=npm depName=opencode-ai
ARG OPENCODE_VERSION=1.19.6
# renovate: datasource=npm depName=@openai/codex
ARG CODEX_VERSION=0.180.0
# renovate: datasource=pypi depName=setuptools
ARG SETUPTOOLS_VERSION=84.2.1

RUN apt-get update \
    && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends python3 python3-venv tmux ca-certificates git gh \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -m venv /opt/cao-venv \
    && /opt/cao-venv/bin/pip install --no-cache-dir "cli-agent-orchestrator==${CAO_VERSION}" "setuptools==${SETUPTOOLS_VERSION}" \
    && npm install --global "opencode-ai@${OPENCODE_VERSION}" "@openai/codex@${CODEX_VERSION}" \
    && groupadd --gid 10001 cao \
    && useradd --uid 10001 --gid 10001 --home-dir /home/cao --create-home cao

ENV PATH="/opt/cao-venv/bin:${PATH}" \
    HOME=/home/cao \
    XDG_CONFIG_HOME=/home/cao/.config \
    XDG_DATA_HOME=/home/cao/.local/share \
    XDG_CACHE_HOME=/home/cao/.cache \
    PYTHONUNBUFFERED=1

USER 10001:10001
WORKDIR /home/cao
EXPOSE 9889
