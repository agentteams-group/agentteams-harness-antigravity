ARG MC_IMAGE=higress-registry.cn-hangzhou.cr.aliyuncs.com/higress/mc:20260216
FROM ${MC_IMAGE} AS mc
FROM golang:1.26-alpine AS controller
WORKDIR /build
COPY --from=at /agentteams-controller/ ./
RUN CGO_ENABLED=0 go build -o /out/agt ./cmd/agt && /out/agt time --help >/dev/null

FROM python:3.12-slim-bookworm AS runtime
ARG TARGETARCH
LABEL io.agentteams.harness.bwrap="1"
LABEL io.agentteams.harness.envproxy="project-https-v1"
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates util-linux jq bash libseccomp2 git bubblewrap \
    && rm -rf /var/lib/apt/lists/*
RUN set -eu; case "$TARGETARCH" in \
    arm64) suffix=arm; arch=arm64; hash=4ccca64dd7eb8aafcc0513350f4d7f3b46c71c2a71751eca329a0c492b4c59fe627d9e741786dcba0fb02c70143747392eb1380573ce0629690868afee409265 ;; \
    amd64) suffix=x64; arch=x64; hash=ec5844c3130cd78b9ccdb10ec9bf6f6ec960933b4cc3efe7c23c6a80b4635591d2a4b3cc9d8e25c5afe0b60adddca3452cbea67112bade42f09240ad5e1d3272 ;; \
    *) exit 1 ;; esac; \
    curl -fsSL "https://storage.googleapis.com/antigravity-public/antigravity-cli/1.6.4-4620199824064512/linux-$suffix/cli_linux_$arch.tar.gz" -o /tmp/cli.tar.gz; \
    echo "$hash  /tmp/cli.tar.gz" | sha512sum -c -; \
    tar -xOzf /tmp/cli.tar.gz antigravity > /usr/local/bin/agy; chmod 755 /usr/local/bin/agy; rm /tmp/cli.tar.gz
COPY --from=mc /usr/bin/mc /usr/local/bin/mc.bin
COPY --from=controller /out/agt /usr/local/bin/agt
COPY --from=at /shared/lib/telemetry/requirements.txt /tmp/telemetry.txt
RUN python -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir -r /tmp/telemetry.txt python-pptx==1.0.2
COPY --from=at /shared/lib/ /opt/agentteams/scripts/lib/
COPY --from=at /deepseek-harness/scripts/matrix_channel.py /opt/agentteams/transport/
COPY --from=at /plugins/teamharness/ /opt/agentteams/plugins/teamharness/
COPY --from=at /manager/agent/ /opt/agentteams/agent/
COPY --from=at /LICENSE /usr/share/licenses/agentteams/LICENSE
RUN chmod 755 /opt/agentteams/scripts/lib/mc-wrapper.sh && ln -sf /opt/agentteams/scripts/lib/mc-wrapper.sh /usr/local/bin/mc
COPY project_https.py project_runner.py isolated_python.py direct_run.py controls.py remote.py before_model.py tracing.py journal.py assets.py workspace.py inbox.py interactions.py turn.py account.py acp.py bridge.py relay.py tools.py at.md entrypoint.sh /opt/at/
COPY --chmod=755 health.py /opt/agentteams/harness-health
WORKDIR /opt/at
LABEL io.agentteams.harness.prompt-source="workspace-v1"
ENTRYPOINT ["/opt/venv/bin/python", "-I", "/opt/agentteams/scripts/lib/runtime_supervisor.py", "--runtime", "antigravity", "--", "/bin/bash", "/opt/at/entrypoint.sh"]
