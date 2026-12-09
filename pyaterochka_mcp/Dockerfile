ARG BUILD_FROM
FROM ${BUILD_FROM}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYATEROCHKA_MCP_CONFIG_DIR=/config/pyaterochka-mcp \
    PYATEROCHKA_CDP_URL=http://127.0.0.1:9222

RUN apk add --no-cache python3 py3-pip chromium xvfb x11vnc novnc curl patch \
    && mkdir -p /app /config/pyaterochka-mcp /data \
    && chmod 700 /config/pyaterochka-mcp

COPY upstream.lock /tmp/upstream.lock
COPY patches/ /patches/
COPY app/ /app/
RUN . /tmp/upstream.lock \
    && curl --fail --location --silent --show-error \
      "https://github.com/shi-kirill/pyaterochka-mcp/releases/download/${PYATEROCHKA_TAG}/pyaterochka_mcp-${PYATEROCHKA_VERSION}.tar.gz" \
      --output /tmp/upstream.tar.gz \
    && echo "$PYATEROCHKA_SDIST_SHA256  /tmp/upstream.tar.gz" | sha256sum -c - \
    && mkdir -p /tmp/pyaterochka-mcp \
    && tar -xzf /tmp/upstream.tar.gz -C /tmp/pyaterochka-mcp --strip-components=1 \
    && cd /tmp/pyaterochka-mcp \
    && patch -p1 < /patches/0001-ha-chromium-capture.patch \
    && patch -p1 < /patches/0002-ha-cdp-browser-bridge.patch \
    && pip3 install --no-cache-dir --break-system-packages \
      '/tmp/pyaterochka-mcp[capture]' 'uvicorn>=0.30,<1' 'starlette>=0.40,<1' \
    && rm -rf /tmp/pyaterochka-mcp /tmp/upstream.tar.gz /tmp/upstream.lock /patches

WORKDIR /app
CMD ["python3", "/app/run.py"]
