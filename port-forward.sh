#!/usr/bin/env bash
set -euo pipefail

CONTEXT=management-k3s
NODEPORT=false
# Only start the local Argo CD port-forward when NODEPORT is explicitly false.
# Keep kubectl in the foreground so the forwarding remains active until stopped.
if [[ "$NODEPORT" == false ]]; then
  kubectl --context "$CONTEXT" port-forward \
    --address 127.0.0.1 \
    svc/argocd-server -n argocd 8080:443
fi