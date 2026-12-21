# Agent HQ web reader: text-only web tools (feeds, pages, search) as an MCP server.
FROM python:3.13-slim
WORKDIR /app
RUN pip install --no-cache-dir "fastmcp>=4.2" httpx feedparser trafilatura
COPY webreader_mcp.py .
RUN useradd --system --no-create-home reader
# Where it reports refused calls for the sentry (docs/sentry.md): a shared volume, writable by
# every tool server, each to a file of its own.
RUN mkdir -p /var/log/agent-hq-sentry && chmod 1777 /var/log/agent-hq-sentry
USER reader
EXPOSE 8800
CMD ["python", "webreader_mcp.py"]
