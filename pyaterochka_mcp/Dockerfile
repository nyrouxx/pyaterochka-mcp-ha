ARG BUILD_FROM
FROM ${BUILD_FROM}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYATEROCHKA_MCP_CONFIG_DIR=/config/pyaterochka-mcp

RUN apk add --no-cache python3 py3-pip chromium xvfb openbox x11vnc novnc websockify \
    && mkdir -p /app /config/pyaterochka-mcp /data \
    && chmod 700 /config/pyaterochka-mcp

COPY app/ /app/
COPY upstream/ /tmp/pyaterochka-mcp/
COPY --chmod=755 run.sh discover.sh options.sh /app/
RUN pip3 install --no-cache-dir --break-system-packages \
      /tmp/pyaterochka-mcp 'uvicorn>=0.30,<1' 'starlette>=0.40,<1' 'websockets>=14,<16' \
    && rm -rf /tmp/pyaterochka-mcp

WORKDIR /app
CMD ["/app/run.sh"]
