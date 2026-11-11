# Proxy sortant filtrant du pipeline (lot 15). Voir docker-compose.egress.yml.
FROM alpine:3.22@sha256:5291449c3df73caf6ed85e649dec1b9e818b39a5d8c871e97afc13e9cd5e8fa8
RUN apk add --no-cache squid
COPY squid.conf /etc/squid/squid.conf
COPY allowlist.txt /etc/squid/allowlist.txt
COPY allowlist-agent.txt /etc/squid/allowlist-agent.txt
COPY allowlist-scanner.txt /etc/squid/allowlist-scanner.txt
COPY allowlist-omniroute.txt /etc/squid/allowlist-omniroute.txt
# Config lisible par squid meme si COPY conserve un mode source restrictif.
# Le repertoire Alpine est normalise aussi ; squid ne peut modifier les fichiers.
RUN chown root:squid /etc/squid /etc/squid/squid.conf /etc/squid/allowlist.txt /etc/squid/allowlist-agent.txt /etc/squid/allowlist-scanner.txt /etc/squid/allowlist-omniroute.txt \
    && chmod 0750 /etc/squid \
    && chmod 0640 /etc/squid/squid.conf /etc/squid/allowlist.txt /etc/squid/allowlist-agent.txt /etc/squid/allowlist-scanner.txt /etc/squid/allowlist-omniroute.txt
# Journaux prives : ne pas rouvrir les pipes Docker apres abandon des privileges.
RUN mkdir -p /var/log/squid \
    && chown squid:squid /var/log/squid \
    && chmod 0750 /var/log/squid
USER squid
# Valider ecriture et syntaxe sous le meme utilisateur qu'au demarrage.
# Cela ne remplace pas une verification reelle de demarrage/connectivite.
RUN test -x /etc/squid \
    && test -r /etc/squid/squid.conf \
    && test -r /etc/squid/allowlist.txt \
    && test -r /etc/squid/allowlist-agent.txt \
    && test -r /etc/squid/allowlist-scanner.txt \
    && test -r /etc/squid/allowlist-omniroute.txt \
    && test ! -w /etc/squid/squid.conf \
    && test -w /var/log/squid \
    && umask 027 \
    && touch /var/log/squid/access.log /var/log/squid/cache.log \
    && squid -k parse
EXPOSE 3128
CMD ["squid", "-N", "-d", "1"]
