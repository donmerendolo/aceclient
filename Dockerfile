# aceclient as a container: the HTTP server on 6878, for Dispatcharr and players.
# See docs/docker.md (with a VPN: gluetun, in front of it).

FROM python:3.13-alpine@sha256:758d04216452bb905dc25d2c34792b88c111eb4306b754a4cabb655293fca8a5 AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.12 /uv /bin/uv
WORKDIR /src
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
# the project and its dependencies only, as uv.lock pins them; no uv, no sources
# in the final image
RUN UV_PROJECT_ENVIRONMENT=/opt/aceclient UV_PYTHON_DOWNLOADS=never \
    uv sync --frozen --no-dev --no-editable --compile-bytecode

FROM python:3.13-alpine@sha256:758d04216452bb905dc25d2c34792b88c111eb4306b754a4cabb655293fca8a5
# pip is not needed to run: one tool less in the image for an intruder to use
# (python3.*: whatever version the base image is, or a bump would keep pip)
RUN rm -rf /usr/local/lib/python3.*/site-packages/pip* /usr/local/bin/pip* \
    && adduser -D -H -u 10001 aceclient \
    && install -d -o aceclient -g aceclient -m 700 /var/lib/aceclient
COPY --from=build /opt/aceclient /opt/aceclient
ENV PATH=/opt/aceclient/bin:$PATH \
    STATE_DIRECTORY=/var/lib/aceclient \
    CONFIGURATION_DIRECTORY=/etc/aceclient \
    PYTHONUNBUFFERED=1
USER aceclient
VOLUME /var/lib/aceclient
EXPOSE 6878
HEALTHCHECK --interval=30s --timeout=5s \
    CMD wget -q -O /dev/null http://127.0.0.1:6878/status.json || exit 1
ENTRYPOINT ["aceclient"]
CMD ["--http", "6878", "--bind", "0.0.0.0"]
