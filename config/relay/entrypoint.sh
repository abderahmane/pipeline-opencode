#!/bin/sh
set -eu
# Resolve before closing egress; refuse ambiguous or missing addresses.
TARGET_IP="$(getent ahostsv4 omniroute | awk 'NR==1 {print $1}')"
case "$TARGET_IP" in
  ''|*[!0-9.]*) echo 'Invalid OmniRoute IPv4 resolution' >&2; exit 1 ;;
esac
# Do not accept loopback or public address as upstream.
case "$TARGET_IP" in
  10.*|172.1[6-9].*|172.2[0-9].*|172.3[01].*|192.168.*) ;;
  *) echo 'OmniRoute must resolve to a private IPv4 address' >&2; exit 1 ;;
esac
# Fail closed: every command must succeed before Nginx is started.
iptables -P OUTPUT DROP
ip6tables -P OUTPUT DROP
iptables -F OUTPUT
ip6tables -F OUTPUT
iptables -A OUTPUT -o lo -j ACCEPT
ip6tables -A OUTPUT -o lo -j ACCEPT
iptables -A OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
ip6tables -A OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
iptables -A OUTPUT -d "$TARGET_IP"/32 -p tcp --dport 20128 -j ACCEPT
# Confirm policies have been installed; no broad egress allowance.
[ "$(iptables -S OUTPUT | head -n 1)" = '-P OUTPUT DROP' ]
[ "$(ip6tables -S OUTPUT | head -n 1)" = '-P OUTPUT DROP' ]
mkdir -p /tmp/nginx/client /tmp/nginx/proxy /tmp/nginx/fastcgi /tmp/nginx/uwsgi /tmp/nginx/scgi
chown -R nginx:nginx /tmp/nginx
sed "s/__OMNIROUTE_IP__/$TARGET_IP/g" /etc/nginx/nginx.conf > /tmp/nginx.conf
# IP autorisee, controlee periodiquement par le healthcheck (fichier root).
printf '%s\n' "$TARGET_IP" > /tmp/omniroute-target-ip
chmod 0644 /tmp/omniroute-target-ip
# Nginx runs without root or CAP_NET_ADMIN after the firewall is set.
exec su-exec nginx:nginx nginx -e /tmp/nginx/error.log -c /tmp/nginx.conf -g 'daemon off;'
