# KubePilot — autonomous in-cluster SRE.
# Runs `kubepilot loop --auto` as a Deployment; heals low-risk directly, PRs the rest.
FROM python:3.11-slim

# kubectl: the loop shells it as an argv vector (never a shell string). Pin a known-good
# release. TARGETARCH is set automatically by buildkit (amd64/arm64).
ARG KUBECTL_VERSION=v1.31.3
ARG TARGETARCH=amd64
RUN set -eux; \
    apt-get update && apt-get install -y --no-install-recommends curl ca-certificates; \
    curl -fsSLo /usr/local/bin/kubectl \
      "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/${TARGETARCH}/kubectl"; \
    chmod +x /usr/local/bin/kubectl; \
    apt-get purge -y curl && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY . /app
# Install the package with the [llm] extra so the tier-two log-RCA providers resolve.
RUN pip install --no-cache-dir ".[llm]" && chmod +x /app/deploy/entrypoint.sh

ENV KUBEPILOT_HOME=/var/lib/kubepilot \
    KUBEPILOT_LOG_JSON=1 \
    KUBECONFIG=/var/lib/kubepilot/kubeconfig \
    PYTHONUNBUFFERED=1

# Run as a fixed non-root uid; state/audit/kubeconfig live on a mounted volume.
RUN useradd -u 65532 -m -d /home/nonroot nonroot \
    && mkdir -p /var/lib/kubepilot && chown -R 65532:65532 /var/lib/kubepilot
USER 65532

ENTRYPOINT ["/app/deploy/entrypoint.sh"]
CMD ["loop", "--auto", "--interval", "30"]
