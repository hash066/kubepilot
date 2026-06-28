#!/bin/sh
# Build an in-cluster kubeconfig from the mounted ServiceAccount, seed config/policy from
# the ConfigMap on first boot, then run kubepilot. kubectl (unlike client-go) has no
# automatic in-cluster fallback, so we synthesise a kubeconfig from the SA mount.
set -eu

SA=/var/run/secrets/kubernetes.io/serviceaccount
if [ -f "$SA/token" ] && [ -n "${KUBERNETES_SERVICE_HOST:-}" ]; then
  kubectl config set-cluster incluster \
    --server="https://${KUBERNETES_SERVICE_HOST}:${KUBERNETES_SERVICE_PORT:-443}" \
    --certificate-authority="$SA/ca.crt" --embed-certs=true >/dev/null
  kubectl config set-credentials kubepilot --token="$(cat "$SA/token")" >/dev/null
  kubectl config set-context incluster --cluster=incluster --user=kubepilot \
    --namespace="$(cat "$SA/namespace" 2>/dev/null || echo default)" >/dev/null
  kubectl config use-context incluster >/dev/null
fi

# Seed policy.toml / config.toml from the read-only ConfigMap mount, but only if not yet
# on the state volume — so operator edits to the live files persist across restarts.
for f in policy.toml config.toml; do
  if [ -f "/etc/kubepilot/$f" ] && [ ! -f "${KUBEPILOT_HOME}/$f" ]; then
    cp "/etc/kubepilot/$f" "${KUBEPILOT_HOME}/$f"
  fi
done

exec kubepilot "$@"
