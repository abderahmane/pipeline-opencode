ARG NGINX_BASE_IMAGE=nginx:1.27-alpine
FROM ${NGINX_BASE_IMAGE}
RUN apk add --no-cache iptables su-exec
COPY entrypoint.sh /usr/local/bin/secure-relay-entrypoint
COPY healthcheck.sh /usr/local/bin/secure-relay-healthcheck
COPY nginx.conf /etc/nginx/nginx.conf
RUN chmod 755 /usr/local/bin/secure-relay-entrypoint /usr/local/bin/secure-relay-healthcheck && mkdir -p /tmp/nginx/client /tmp/nginx/proxy /tmp/nginx/fastcgi /tmp/nginx/uwsgi /tmp/nginx/scgi && chown -R nginx:nginx /tmp/nginx
HEALTHCHECK --interval=15s --timeout=5s --start-period=30s --retries=2 CMD ["/usr/local/bin/secure-relay-healthcheck"]
ENTRYPOINT ["/usr/local/bin/secure-relay-entrypoint"]
