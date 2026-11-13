FROM nginx:1.27-alpine
RUN apk add --no-cache iptables su-exec
COPY entrypoint.sh /usr/local/bin/secure-relay-entrypoint
COPY nginx.conf /etc/nginx/nginx.conf
RUN chmod 755 /usr/local/bin/secure-relay-entrypoint && mkdir -p /tmp/nginx/client /tmp/nginx/proxy /tmp/nginx/fastcgi /tmp/nginx/uwsgi /tmp/nginx/scgi && chown -R nginx:nginx /tmp/nginx
ENTRYPOINT ["/usr/local/bin/secure-relay-entrypoint"]
