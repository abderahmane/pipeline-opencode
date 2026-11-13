#!/bin/sh
# Si l'IP a change, fermer le flux avant de relancer le relais par Docker.
set -eu
expected="$(cat /tmp/omniroute-target-ip 2>/dev/null || true)"
current="$(getent ahostsv4 omniroute 2>/dev/null | awk 'NR==1 {print $1}' || true)"
if [ -n "$expected" ] && [ "$expected" = "$current" ]; then
  exit 0
fi
echo 'OmniRoute IP changed or DNS unavailable; closing relay (fail-closed)' >&2
iptables -F OUTPUT || true
ip6tables -F OUTPUT || true
kill -TERM 1 || true
exit 1
