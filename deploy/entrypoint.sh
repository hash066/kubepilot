#!/bin/sh
# Build an in-cluster kubeconfig from the mounted ServiceAccount, link config/policy to
# the ConfigMap, then run kubepilot. kubectl (unlike client-go) has no
# automatic in-cluster fallback, so we synthesise a kubeconfig from the SA mount.
set -eu

SA=/var/run/secrets/kubernetes.io/serviceaccount
if [ -f "$SA/token" ] && [ -n "${KUBERNETES_SERVICE_HOST:-}" ]; then
  kubectl config set-cluster incluster \
    --server="https://${KUBERNETES_SERVICE_HOST}:${KUBERNETES_SERVICE_PORT:-443}" \
    --certificate-authority="$SA/ca.crt" --embed-certs=true >/dev/null
  # Point at the file, do not copy the token: the kubelet rotates it, a copy goes stale.
  kubectl config set users.kubepilot.tokenFile "$SA/token" >/dev/null
  kubectl config set-context incluster --cluster=incluster --user=kubepilot \
    --namespace="$(cat "$SA/namespace" 2>/dev/null || echo default)" >/dev/null
  kubectl config use-context incluster >/dev/null
fi

# The ConfigMap is the source of truth for policy and config. Link to it instead of copying:
# the kubelet refreshes the mounted files and the loop re-reads the policy every pass, so
# `require_approval_all = true` stops automatic fixes without a restart.
for f in policy.toml config.toml; do
  if [ -f "/etc/kubepilot/$f" ]; then
    ln -sfn "/etc/kubepilot/$f" "${KUBEPILOT_HOME}/$f"
  fi
done

exec kubepilot "$@"
