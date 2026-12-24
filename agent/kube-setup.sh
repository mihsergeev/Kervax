#!/usr/bin/env bash
# Kervax: enable read-only Kubernetes monitoring plus narrow control for the agent.
#
# The agent runs as the unprivileged user `kervax` (NoNewPrivileges,
# ProtectSystem=strict), so a root-only admin.conf is out of its reach. This script
# creates a dedicated ServiceAccount with NARROW RBAC (read everywhere plus a precise
# write: rollout restart of workloads and pod deletion) and writes the token into
# /etc/kervax/kube.json, readable only by root:kervax. Even a fully compromised agent
# stays bounded by this RBAC — it is not cluster-admin. Run as root on a control-plane
# node.
#
# Usage:  sudo bash kube-setup.sh                          # auto-detect the distribution
#         sudo KUBECTL="k3s kubectl" bash kube-setup.sh    # explicit kubectl
set -euo pipefail

# v2: RBAC gained READ on batch/cronjobs+jobs — the panel sees database dumps already set up
# v3: plus read on persistentvolumes/claims — the audit matches cluster volumes against backups
# 0.15: patch on deployments, statefulsets and daemonsets let the token rewrite any workload of
# the cluster - a privileged DaemonSet in kube-system with the host's root mounted, that is root
# on every node and the cluster admin. The panel only ever patches the restartedAt annotation of
# the pod template (rollout restart), so a ValidatingAdmissionPolicy now lets this account change
# nothing else in the pod template (its spec, labels and other annotations stay as they are; the
# rest of a workload's spec - replicas, strategy - gives no access to a node), and patch is
# granted only where the cluster has that API
# (admissionregistration.k8s.io/v1, Kubernetes 1.30): an older cluster gets no patch at all, and
# a rollout restart from the panel answers 403 there (deleting a pod still works). Patch on
# replicasets is gone (never used). The token goes to curl in its config on stdin, not in its
# arguments.
# 0.16: with nothing listening on *6443 the empty grep of the API port stopped the setup under
# set -e and pipefail before kube.json was written (6443 is the default, it stays the default).
# 0.17: the admission policy held only the pod template, and a patch could still change the rest of
# the workload: ownerReferences to an object that does not exist (the garbage collector deletes the
# workload) or persistentVolumeClaimRetentionPolicy Delete with replicas 0 (the PVCs of a
# StatefulSet and their data go). The rest of the spec, the workload's own labels, annotations,
# ownerReferences and finalizers, and the finalizers and ownerReferences of the template stay as
# they are now. The restart annotation the agent sets is kervax.io/restartedAt: the policy allowed
# only kubectl's kubectl.kubernetes.io/restartedAt and refused every rollout restart from the panel.
# 0.18: when the API does not answer, the check at the end prints one status code (000), not two.
KERVAX_SETUP_VERSION=0.18  # MAJOR.MINOR; compared component-wise (0.13 > 0.2!)
# Which nodes need this helper at all - read by the installer and by the ansible
# playbook, and evaluated as a shell condition ON THE NODE.
KERVAX_SETUP_WHEN="command -v k0s >/dev/null 2>&1 || command -v k3s >/dev/null 2>&1 || command -v microk8s >/dev/null 2>&1 || command -v kubelet >/dev/null 2>&1 || [ -e /etc/kubernetes/admin.conf ] || [ -d /var/lib/k0s ]"
# ...but never in bulk. This script creates a ServiceAccount and puts its token on the
# node - it GRANTS the panel access to the cluster. That is a decision a human makes for
# a specific cluster, not a conclusion from "there is a cluster here": the neighbouring
# cluster may be off limits on purpose. So the installer runs it (adding a node IS the
# explicit act), while a fleet-wide playbook run only updates it where it already is.
KERVAX_SETUP_MANUAL=1
NS=kube-system
SA=kervax-agent
OUT=/etc/kervax/kube.json

# --- auto-detect the kubectl entry point for this distribution ---
detect_kubectl() {
  if [ -n "${KUBECTL:-}" ]; then echo "$KUBECTL"; return; fi
  if command -v k0s >/dev/null 2>&1 && k0s status >/dev/null 2>&1; then echo "k0s kubectl"; return; fi
  if command -v k3s >/dev/null 2>&1 && [ -e /etc/rancher/k3s/k3s.yaml ]; then echo "k3s kubectl"; return; fi
  if command -v microk8s >/dev/null 2>&1; then echo "microk8s kubectl"; return; fi
  for cfg in /etc/kubernetes/admin.conf /root/.kube/config; do
    if command -v kubectl >/dev/null 2>&1 && [ -e "$cfg" ]; then echo "kubectl --kubeconfig $cfg"; return; fi
  done
  echo "" ; return
}
KC=$(detect_kubectl)
[ -z "$KC" ] && { echo "kube-setup: no kubectl or cluster distribution found" >&2; exit 1; }
echo "kube-setup: kubectl = $KC"

# --- the admission policy that keeps patch to rollout restart: applied BEFORE the role grants
#     patch, and the role grants it only if the cluster has the API ---
WORKLOAD_VERBS="get, list, watch"
if $KC get --raw /apis/admissionregistration.k8s.io/v1 2>/dev/null | grep -q '"validatingadmissionpolicies"'; then
  if $KC apply -f - <<'YAML'
apiVersion: admissionregistration.k8s.io/v1
kind: ValidatingAdmissionPolicy
metadata:
  name: kervax-agent-restart-only
  labels: { app.kubernetes.io/managed-by: kervax }
spec:
  failurePolicy: Fail
  matchConstraints:
    resourceRules:
      - apiGroups: ["apps"]
        apiVersions: ["*"]
        operations: ["UPDATE"]
        resources: ["deployments", "statefulsets", "daemonsets"]
  matchConditions:
    - name: kervax-agent
      expression: request.userInfo.username == "system:serviceaccount:kube-system:kervax-agent"
  variables:
    # the agent's own annotation and the one of kubectl rollout restart
    - name: rs
      expression: '["kervax.io/restartedAt", "kubectl.kubernetes.io/restartedAt"]'
    - name: na
      expression: object.spec.template.metadata.?annotations.orValue({})
    - name: oa
      expression: oldObject.spec.template.metadata.?annotations.orValue({})
    - name: kind
      expression: request.kind.kind
    # the API server itself bumps this one on a DaemonSet whose template changes
    - name: gen
      expression: '"deprecated.daemonset.template.generation"'
    - name: wna
      expression: object.metadata.?annotations.orValue({})
    - name: woa
      expression: oldObject.metadata.?annotations.orValue({})
  validations:
    - expression: object.spec.template.spec == oldObject.spec.template.spec
      message: the kervax agent may only restart a workload (restartedAt), not change its pod spec
    - expression: >-
        object.spec.template.metadata.?labels == oldObject.spec.template.metadata.?labels
        && object.spec.template.metadata.?finalizers == oldObject.spec.template.metadata.?finalizers
        && object.spec.template.metadata.?ownerReferences == oldObject.spec.template.metadata.?ownerReferences
        && variables.na.all(k, k in variables.rs || (k in variables.oa && variables.oa[k] == variables.na[k]))
        && variables.oa.all(k, k in variables.rs || k in variables.na)
      message: the kervax agent may only change the restartedAt annotation of the pod template
    # the rest of the workload as it is: an owner that does not exist gets it deleted by the garbage
    # collector, a retention policy Delete with replicas 0 deletes the PVCs of a StatefulSet
    - expression: >-
        object.metadata.?ownerReferences == oldObject.metadata.?ownerReferences
        && object.metadata.?finalizers == oldObject.metadata.?finalizers
        && object.metadata.?labels == oldObject.metadata.?labels
        && variables.wna.all(k, k == variables.gen || (k in variables.woa && variables.woa[k] == variables.wna[k]))
        && variables.woa.all(k, k == variables.gen || k in variables.wna)
      message: the kervax agent may not change the owners, finalizers, labels or annotations of a workload
    - expression: >-
        object.spec.?replicas == oldObject.spec.?replicas
        && object.spec.selector == oldObject.spec.selector
        && object.spec.?minReadySeconds == oldObject.spec.?minReadySeconds
        && object.spec.?revisionHistoryLimit == oldObject.spec.?revisionHistoryLimit
        && (variables.kind != "Deployment"
            || (object.spec.?strategy == oldObject.spec.?strategy
                && object.spec.?paused == oldObject.spec.?paused
                && object.spec.?progressDeadlineSeconds == oldObject.spec.?progressDeadlineSeconds))
        && (variables.kind != "StatefulSet"
            || (object.spec.?updateStrategy == oldObject.spec.?updateStrategy
                && object.spec.?serviceName == oldObject.spec.?serviceName
                && object.spec.?podManagementPolicy == oldObject.spec.?podManagementPolicy
                && object.spec.?volumeClaimTemplates == oldObject.spec.?volumeClaimTemplates
                && object.spec.?persistentVolumeClaimRetentionPolicy == oldObject.spec.?persistentVolumeClaimRetentionPolicy
                && object.spec.?ordinals == oldObject.spec.?ordinals))
        && (variables.kind != "DaemonSet" || object.spec.?updateStrategy == oldObject.spec.?updateStrategy)
      message: the kervax agent may only restart a workload, not change its spec
---
apiVersion: admissionregistration.k8s.io/v1
kind: ValidatingAdmissionPolicyBinding
metadata:
  name: kervax-agent-restart-only
  labels: { app.kubernetes.io/managed-by: kervax }
spec:
  policyName: kervax-agent-restart-only
  validationActions: [Deny]
YAML
  then
    WORKLOAD_VERBS="get, list, watch, patch"
  else
    echo "kube-setup: the admission policy did not apply - the account gets no patch (rollout restart is off)" >&2
  fi
else
  echo "kube-setup: no ValidatingAdmissionPolicy in this cluster (Kubernetes before 1.30) - the account gets no patch: rollout restart from the panel is off, pod deletion works" >&2
fi

# --- SA plus a narrow ClusterRole and binding (idempotent, apply) ---
$KC apply -f - <<YAML
apiVersion: v1
kind: ServiceAccount
metadata:
  name: ${SA}
  namespace: ${NS}
  labels: { app.kubernetes.io/managed-by: kervax }
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: ${SA}
  labels: { app.kubernetes.io/managed-by: kervax }
rules:
  # cluster-wide read for the dashboard (nodes/pods/workloads/events)
  - apiGroups: [""]
    resources: [nodes, namespaces, pods, pods/log, events, services]
    verbs: [get, list, watch]
  # patch = rollout restart (the restartedAt annotation in the template), held to exactly that by
  # the admission policy above; without the policy there is no patch
  - apiGroups: ["apps"]
    resources: [deployments, statefulsets, daemonsets]
    verbs: [${WORKLOAD_VERBS}]
  - apiGroups: ["apps"]
    resources: [replicasets]
    verbs: [get, list, watch]
  # READ ONLY on schedules: from them the panel understands a database dump is already
  # configured and stops asking for a separate backup. This grants no secret contents —
  # only names and specs.
  - apiGroups: ["batch"]
    resources: [cronjobs, jobs]
    verbs: [get, list, watch]
  # volumes: the backup audit checks whether hostPath/local directories are covered by
  # restic. This is the volume SPEC (path, class, size), not its contents — the
  # permission does not allow reading data.
  - apiGroups: [""]
    resources: [persistentvolumes, persistentvolumeclaims]
    verbs: [get, list, watch]
  # precise write: restarting a pod means deleting it (the controller recreates it)
  - apiGroups: [""]
    resources: [pods]
    verbs: [delete]
  # metrics, if metrics-server is installed (otherwise there is simply no data)
  - apiGroups: ["metrics.k8s.io"]
    resources: [pods, nodes]
    verbs: [get, list]
  # ingress hosts: the panel shows which domains the ingress controller serves. This is
  # the routing SPEC (host/path/backend), without secrets or TLS contents.
  - apiGroups: ["networking.k8s.io"]
    resources: [ingresses]
    verbs: [get, list, watch]
  # Gateway API (Envoy Gateway/Traefik/...): domains live in HTTPRoute.spec.hostnames
  # rather than Ingress. Route spec only, no secrets. No CRD means a 404 and an empty
  # result.
  - apiGroups: ["gateway.networking.k8s.io"]
    resources: [httproutes]
    verbs: [get, list, watch]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: ${SA}
  labels: { app.kubernetes.io/managed-by: kervax }
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: ${SA}
subjects:
  - kind: ServiceAccount
    name: ${SA}
    namespace: ${NS}
---
apiVersion: v1
kind: Secret
metadata:
  name: ${SA}-token
  namespace: ${NS}
  annotations: { kubernetes.io/service-account.name: ${SA} }
  labels: { app.kubernetes.io/managed-by: kervax }
type: kubernetes.io/service-account-token
YAML

# --- wait for the controller to fill the Secret with a token ---
echo -n "kube-setup: waiting for the token"
for _ in $(seq 1 30); do
  TOKEN=$($KC get secret ${SA}-token -n ${NS} -o jsonpath='{.data.token}' 2>/dev/null | base64 -d 2>/dev/null || true)
  [ -n "$TOKEN" ] && break
  echo -n "."; sleep 1
done
echo
[ -z "${TOKEN:-}" ] && { echo "kube-setup: the token never appeared" >&2; exit 1; }
CA=$($KC get secret ${SA}-token -n ${NS} -o jsonpath='{.data.ca\.crt}')  # already base64

# server: the kube-api on this node listens locally, so we use 127.0.0.1 and expose nothing
PORT=$(ss -ltn 2>/dev/null | grep -oE ':6443' | head -1 | tr -d ':' || true); PORT=${PORT:-6443}
SERVER="https://127.0.0.1:${PORT}"

# --- write kube.json (root:kervax, 0640) ---
install -d -m 0755 "$(dirname "$OUT")"
umask 077
cat > "$OUT" <<JSON
{"server":"${SERVER}","ca":"${CA}","token":"${TOKEN}"}
JSON
# only the agent (kervax) and root may read it
if getent group kervax >/dev/null 2>&1; then chgrp kervax "$OUT"; fi
chmod 0640 "$OUT"

# version marker for the panel (it compares with the served one and flags outdated ones).
# IMPORTANT: the PARENT /var/lib/kervax is listed explicitly — otherwise, under the active
# `umask 077` (set above for kube.json), install creates it as 0700 and the unprivileged
# agent cannot enter it, so the marker is unreadable and the panel flags "? -> outdated"
# forever. (On a kube-only node it is kube-setup that creates /var/lib/kervax first, which
# is where this surfaced.) The chmod on .ver is explicit too: without it the file lands as
# 0600 root and is again unreadable.
install -d -m 0755 /var/lib/kervax /var/lib/kervax/versions
echo "$KERVAX_SETUP_VERSION" > /var/lib/kervax/versions/kube-setup.ver
chmod 0644 /var/lib/kervax/versions/kube-setup.ver

echo "kube-setup: done -> $OUT (server=$SERVER)"
echo "kube-setup: verifying read access..."
if command -v curl >/dev/null 2>&1; then
  # the token in curl's config on stdin: on its command line every user of the node sees it in ps
  code=$(printf 'header = "Authorization: Bearer %s"\n' "$TOKEN" | curl -sS -K - -o /dev/null -w '%{http_code}' \
        --cacert <(echo "$CA" | base64 -d) "$SERVER/api/v1/nodes" || true)
  echo "kube-setup: GET /api/v1/nodes -> HTTP $code (200 = ok)"
fi
