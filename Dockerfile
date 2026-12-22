FROM python:3.15-slim

ENV MCP_DATA_DIR=/data PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
# libpsl: needed by the MediaInfo library bundled with pymediainfo; ffmpeg: screenshots
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg libpsl5t64 && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install . && useradd --system --uid 10001 --no-create-home mcp && install -d -o mcp -g mcp -m 700 /data && \
    python -c "from pymediainfo import MediaInfo; assert MediaInfo.can_parse()" && \
    ffprobe -version >/dev/null && ffmpeg -hide_banner -filters | grep -q " zscale "

USER mcp
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8765/healthz').status==200 else 1)"
CMD ["plex-stack-mcp", "--transport", "streamable-http", "--host", "0.0.0.0", "--port", "8765"]
