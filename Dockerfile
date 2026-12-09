ARG BUILD_FROM
FROM ${BUILD_FROM}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYATEROCHKA_MCP_CONFIG_DIR=/config/pyaterochka-mcp \
    PYATEROCHKA_CDP_URL=http://127.0.0.1:9222

RUN apk add --no-cache python3 py3-pip chromium xvfb x11vnc novnc \
    && mkdir -p /app /config/pyaterochka-mcp /data \
    && chmod 700 /config/pyaterochka-mcp

COPY source/pyaterochka_mcp-0.6.0a6 /tmp/pyaterochka-mcp
COPY app/ /app/
RUN pip3 install --no-cache-dir --break-system-packages \
      '/tmp/pyaterochka-mcp[capture]' 'uvicorn>=0.30,<1' 'starlette>=0.40,<1' \
    && rm -rf /tmp/pyaterochka-mcp

WORKDIR /app
CMD ["python3", "/app/run.py"]
