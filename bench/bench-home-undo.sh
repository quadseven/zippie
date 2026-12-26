#!/bin/bash
# Breaks a stand-in home on purpose, once per line of the table in INSTALL.md, and
# lets home-watch.py --undo go back. Only on a throwaway cluster made by kind:
#   kind create cluster --name undo && bash bench-home-undo.sh kind-undo
# The pod has the strategy, probe and log lines of the real home, not its tunnel.
# About 25 minutes. IMAGE may name another image with sh, date and sleep.
set -u
CONTEXT=${1:?the context of a throwaway cluster, kind-...}
case "$CONTEXT" in kind-*) ;; *) echo "only a cluster made by kind, not $CONTEXT"; exit 2 ;; esac
HERE=$(cd "$(dirname "$0")" && pwd)
RUN=$(mktemp -d); cp "$HERE/home-watch.py" "$RUN/"   # its notes stay apart from the real ones
K=(kubectl --context "$CONTEXT" -n zippie)
export HOME_WATCH_KUBECTL="kubectl --context $CONTEXT -n zippie"
IMAGE=${IMAGE:-busybox:1.36}

home() { # case
  local image=$IMAGE
  [ "$1" != no-image ] || image=localhost/not-there:1
  "${K[@]}" apply -f - <<Y
apiVersion: apps/v1
kind: Deployment
metadata: {name: zippie-home}
spec:
  replicas: 1
  strategy: {type: Recreate}
  selector: {matchLabels: {app: zippie-home}}
  template:
    metadata: {labels: {app: zippie-home}}
    spec:
      terminationGracePeriodSeconds: 5
      containers:
        - name: bond-server
          image: $image
          readinessProbe:
            {exec: {command: [test, -e, /tmp/ready]}, initialDelaySeconds: 15, periodSeconds: 20}
          env: [{name: CASE, value: "$1"}]
          command:
            - sh
            - -c
            - |
              n=0
              [ "\$CASE" = not-ready ] || touch /tmp/ready
              [ "\$CASE" != exits ] || { echo "[transport] exited rc=1"; echo "[transport] exited rc=1"; }
              [ "\$CASE" != restarts ] || { sleep 20; exit 1; }
              while true; do
                [ "\$CASE" = no-packet ] || n=\$((n + 1))
                [ "\$CASE" = no-count ] || echo "\$(date '+%F %T'),000 INFO zippie.home_transport: stats {'transport': {'sent': 1, 'received': \$n}}"
                sleep 60
              done
Y
}

kubectl --context "$CONTEXT" create namespace zippie >/dev/null 2>&1
kubectl --context "$CONTEXT" create priorityclass zippie-home --value=90000 >/dev/null 2>&1
failed=0
for case in not-ready no-image restarts exits no-count no-packet; do
  echo "== $case"
  home good >/dev/null && "${K[@]}" rollout status deployment/zippie-home --timeout=180s >/dev/null || { echo "FAIL no good home"; exit 1; }
  until python3 "$RUN/home-watch.py" before; do sleep 2; done
  kept=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["set"])' "$RUN/home-revision.json")
  began=$(date +%s); home "$case" >/dev/null
  python3 "$RUN/home-watch.py" watch --undo | tee "$RUN/out"; code=${PIPESTATUS[0]}
  now=$("${K[@]}" get rs -l app=zippie-home -o jsonpath='{range .items[?(@.status.readyReplicas==1)]}{.metadata.name}{end}')
  if [ "$code" = 1 ] && [ "$now" = "$kept" ] && grep -q "WENT BACK" "$RUN/out"; then
    echo "PASS $case: old version ready $(($(date +%s) - began)) s after the bad one was installed"
  else echo "FAIL $case: exit $code, live $now, wanted $kept"; failed=1; fi
done
echo "== a good one stays"
python3 "$RUN/home-watch.py" before; home better >/dev/null
if python3 "$RUN/home-watch.py" watch --undo; then echo "PASS stays"; else echo "FAIL a good home was taken back"; failed=1; fi
[ $failed = 0 ] && echo "ALL PASS" || { echo FAILED; exit 1; }
