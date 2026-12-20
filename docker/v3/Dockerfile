# V3 candidate only. Local reviewed Linux/amd64 agent base; no downloads.
ARG BASE_IMAGE
FROM ${BASE_IMAGE}
USER root
RUN set -eu; printf '%s  %s\n' 9e0cb0e096666f955c3f72d1b517fd2cb5cca65c2876e1012492d955fc974a7b /usr/local/bin/opencode | sha256sum -c -; \
    test "$(/usr/local/bin/opencode --version)" = 'opencode v2.3.0'
LABEL org.opencode.scope="v3-native-direct-candidate" org.opencode.production-ready="false"
ENV OPENCODE_V2_EXPECTED_VERSION=2.3.0
USER 1000:1000
WORKDIR /tmp
ENTRYPOINT ["/usr/local/bin/opencode"]
CMD ["--version"]
