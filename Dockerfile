ARG MC_IMAGE=higress-registry.cn-hangzhou.cr.aliyuncs.com/higress/mc:20260216
ARG AGENTTEAMS_CONTROLLER_IMAGE=higress-registry.cn-hangzhou.cr.aliyuncs.com/agentteams/agentteams-controller:v1.2.6
FROM ${MC_IMAGE} AS mc
FROM ${AGENTTEAMS_CONTROLLER_IMAGE} AS controller
# Fixed native SDK capability: durable User input while a tool result is held.
FROM rust:1.99.1-bookworm AS native-sdk
ARG CODEX_SDK_REF=cc8ab2ea5654c15673ca3095fee461c88429a0c3
ARG TARGETARCH
RUN apt-get update && apt-get install -y --no-install-recommends \
    clang cmake pkg-config libssl-dev libcap-dev libasound2-dev python3 curl && rm -rf /var/lib/apt/lists/*
RUN git clone --depth 1 --branch rust-v0.180.0 https://github.com/openai/codex.git /build/codex \
    && test "$(git -C /build/codex rev-parse HEAD)" = "${CODEX_SDK_REF}"
COPY patches/codex-durable-user-input.patch /tmp/codex-durable-user-input.patch
RUN git -C /build/codex apply /tmp/codex-durable-user-input.patch
COPY patches/codex-trace-content.patch /tmp/codex-trace-content.patch
RUN git -C /build/codex apply /tmp/codex-trace-content.patch
COPY patches/codex-mcp-local-results.patch /tmp/codex-mcp-local-results.patch
COPY patches/codex-mcp-outcomes.patch /tmp/codex-mcp-outcomes.patch
COPY patches/codex-workspace-prompt.patch /tmp/codex-workspace-prompt.patch
RUN git -C /build/codex apply /tmp/codex-mcp-local-results.patch \
    && git -C /build/codex apply /tmp/codex-mcp-outcomes.patch \
    && git -C /build/codex apply /tmp/codex-workspace-prompt.patch
WORKDIR /build/codex/codex-rs
# Use the exact locked Rust bindings without recursively cloning Chromium.
# Verify both sandbox artifacts against the digests in the pinned Codex tree.
COPY scripts/prepare-v8.sh /tmp/prepare-v8.sh
RUN bash /tmp/prepare-v8.sh
ENV RUSTY_V8_ARCHIVE=/build/v8/lib.a.gz RUSTY_V8_SRC_BINDING_PATH=/build/v8/binding.rs
# The release tag bumps the workspace version but leaves local packages at 0.0.0.
RUN sed -i 's/^version = "0\.0\.0"$/version = "0.180.0"/' Cargo.lock
RUN --mount=type=cache,target=/usr/local/cargo/registry \
    --mount=type=cache,target=/usr/local/cargo/git \
    --mount=type=cache,id=at129-codex-sdk-${TARGETARCH},target=/build/codex/codex-rs/target,sharing=locked \
    CARGO_INCREMENTAL=0 CARGO_PROFILE_RELEASE_DEBUG=0 cargo build --locked --release -p codex-app-server --bin codex-app-server \
    && cp target/release/codex-app-server /usr/local/bin/codex-app-server
# Build the public CLI from the same pinned Core as the protocol assets.
FROM higress-registry.cn-hangzhou.cr.aliyuncs.com/higress/golang:1.26-alpine AS public-cli
WORKDIR /build
COPY --from=at /agentteams-controller/ ./
RUN --mount=type=cache,target=/go/pkg/mod --mount=type=cache,target=/root/.cache/go-build \
    CGO_ENABLED=0 go build -o /out/agt ./cmd/agt && /out/agt assistant --help > /dev/null && /out/agt time --help > /dev/null

FROM node:22.22-bookworm-slim
ARG CODEX_VERSION=0.180.0
ARG NPM_REGISTRY=https://registry.npmjs.org/
RUN apt-get update && apt-get install -y --no-install-recommends \
    bubblewrap libcap2 libasound2 ca-certificates curl git jq python3 python3-venv tini \
    && rm -rf /var/lib/apt/lists/*
RUN --mount=type=cache,target=/root/.npm npm install --global --no-audit --no-fund --loglevel=info \
    --registry="${NPM_REGISTRY}" --fetch-timeout=60000 --fetch-retries=1 "@openai/codex@${CODEX_VERSION}"
COPY --from=native-sdk /usr/local/bin/codex-app-server /usr/local/bin/codex-app-server
# App Server resolves the code-mode host beside its own executable.
# Reuse the matching native companion from the platform-specific npm package.
RUN set -eu; \
    set -- "$(npm root -g)"/@openai/codex/node_modules/@openai/codex-linux-*/vendor/*/bin/codex-code-mode-host; \
    test "$#" -eq 1; test -x "$1"; \
    ln -s "$1" /usr/local/bin/codex-code-mode-host; \
    /usr/local/bin/codex-code-mode-host --help >/dev/null
COPY --from=mc /usr/bin/mc /usr/local/bin/mc.bin
COPY --from=public-cli /out/agt /usr/local/bin/agt
# AT is a named BuildKit context, pinned by Makefile or overridden for local tests.
COPY --from=at /shared/lib/ /opt/agentteams/scripts/lib/
COPY --from=at /deepseek-harness/scripts/*.py /opt/agentteams/transport/
COPY --from=at /plugins/teamharness/ /opt/agentteams/plugins/teamharness/
COPY --from=at /manager/agent/skills/worker-management/scripts/safe-extract-worker-skill.py /manager/agent/skills/worker-management/scripts/push-worker-skills.sh /opt/agentteams/agent/skills/worker-management/scripts/
COPY --from=at /manager/agent/skills/worker-management/references/skills-management.md /opt/agentteams/agent/skills/worker-management/references/
COPY --from=at /LICENSE /usr/share/licenses/agentteams/LICENSE
COPY pyproject.toml /opt/agentteams/codex/pyproject.toml
COPY src/ /opt/agentteams/codex/src/
COPY configs/requirements.toml /etc/codex/requirements.toml
RUN python3 -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir /opt/agentteams/codex -r /opt/agentteams/scripts/lib/telemetry/requirements.txt \
    && chmod 0755 /usr/local/bin/mc.bin /opt/agentteams/scripts/lib/mc-wrapper.sh \
    && ln -s /opt/agentteams/scripts/lib/mc-wrapper.sh /usr/local/bin/mc
RUN useradd --uid 10302 --user-group --no-create-home --home-dir /home/member member
COPY scripts/account.py /opt/at/account.py
COPY scripts/entrypoint.sh /opt/agentteams/entrypoint.sh
COPY scripts/agent-tools-path.sh /etc/profile.d/agent-tools-path.sh
RUN chmod +x /opt/agentteams/entrypoint.sh
# Package the same skill scanner as the QwenPaw Manager without its agent runtime.
RUN /opt/venv/bin/pip install --no-cache-dir --no-deps python-dotenv==1.2.1 \
    && /opt/venv/bin/pip download --no-cache-dir --no-deps --only-binary=:all: -d /tmp/skill-scan qwenpaw==2.2.2.post1 \
    && echo "5ac4b86940870edb76c29ba4fdcbf9f144693d74ac0dbcc221ef60c85adfdee7  /tmp/skill-scan/qwenpaw-2.2.2.post1-py3-none-any.whl" | sha256sum -c - \
    && /opt/venv/bin/python -c 'import glob,sysconfig,zipfile; z=zipfile.ZipFile(glob.glob("/tmp/skill-scan/*.whl")[0]); z.extractall(sysconfig.get_paths()["purelib"], [f for f in z.namelist() if f.startswith(("qwenpaw/security/skill_scanner/", "qwenpaw-2.2.2.post1.dist-info/licenses/")) or f in ("qwenpaw/constant.py", "qwenpaw/exceptions.py")])' \
    && /opt/venv/bin/python -c 'from qwenpaw.security.skill_scanner.scanner import SkillScanner; SkillScanner()' \
    && rm -rf /tmp/skill-scan
ENV PYTHONPATH=/opt/agentteams/scripts/lib:/opt/agentteams/transport \
    PATH=/opt/venv/bin:${PATH}
EXPOSE 8088
COPY health_adapter.py /opt/agentteams/health_adapter.py
RUN printf '#!/bin/sh\nexec /opt/venv/bin/python /opt/agentteams/health_adapter.py "$@"\n' > /opt/agentteams/harness-health \
    && chmod 0755 /opt/agentteams/harness-health

ENV AGENTTEAMS_WORKER_SKILL_HOT_RELOAD=1
LABEL io.agentteams.harness.prompt-source="workspace-v1"
ENTRYPOINT ["/usr/bin/tini", "--", "/opt/agentteams/entrypoint.sh"]
