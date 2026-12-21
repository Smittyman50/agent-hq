# Agent HQ MQTT publisher: lets agents publish status and commands to your broker, as an MCP server.
FROM python:3.13-slim
WORKDIR /app
RUN pip install --no-cache-dir "fastmcp>=4.2" "aiomqtt>=2.3"
COPY mqtt_publisher_mcp.py .
RUN useradd --system --no-create-home publisher
# Where it reports refused calls for the sentry (docs/sentry.md): a shared volume, writable by
# every tool server, each to a file of its own.
RUN mkdir -p /var/log/agent-hq-sentry && chmod 1777 /var/log/agent-hq-sentry
USER publisher
EXPOSE 8810
CMD ["python", "mqtt_publisher_mcp.py"]
