# Agent HQ: builds the Angular UI, then serves it and the API from one Python container.
FROM node:22-slim AS ui
WORKDIR /ui
COPY frontend/package*.json ./
RUN npm ci
COPY frontend/ ./
RUN npx ng build

FROM python:3.13-slim
# git: the knowledge library's Git sources (your Obsidian vault, runbook repos)
# tesseract-ocr: OCR for scanned PDFs (English included). For more languages, build with
#   --build-arg OCR_LANGS="deu fra" and set AHQ_OCR_LANGUAGES=eng+deu+fra
ARG OCR_LANGS=""
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates tesseract-ocr \
        $(for l in $OCR_LANGS; do echo tesseract-ocr-$l; done) \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
# The libraries first, exactly as locked in backend/uv.lock (the versions the deploy tests ran
# on), in a layer Docker reuses until the lock changes: a push that only changes code installs
# nothing. --locked fails the build if pyproject.toml changed without re-running `uv lock`.
COPY backend/pyproject.toml backend/uv.lock ./
RUN pip install --no-cache-dir uv==0.13.13 \
 && uv export --locked --no-emit-project --format requirements-txt -o /tmp/requirements.txt \
 && uv pip install --system --no-cache -r /tmp/requirements.txt
COPY backend/app ./app
# The example lab inventory, offered on Desktops & workbenches -> Lab setup (app/lab.py).
COPY deploy/lab/inventory.example.yaml ./app/lab_inventory.example.yaml
RUN uv pip install --system --no-cache --no-deps .
COPY --from=ui /ui/dist/frontend/browser ./static
# The sentry (docs/sentry.md) reads the tool servers' reports of refused calls from a shared
# volume here; created writable for all, so whichever container mounts it first sets it up.
RUN mkdir -p /var/log/agent-hq-sentry && chmod 1777 /var/log/agent-hq-sentry
ENV AHQ_DATA_DIR=/data
VOLUME /data
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
