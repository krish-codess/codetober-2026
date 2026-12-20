# syntax=docker/dockerfile:1
# Two images from one file:
#   --target app   ingestion, evaluation and the retrieval API (python -m tant ...)
#   --target web   the static UI behind nginx, which also proxies /v1 to the API
# Neither carries a compiler, Node, npm, or pip's build cache.

# ---- build the UI
FROM node:22-slim AS web-build
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web/ ./
RUN npm run build

# ---- resolve Python dependencies into a virtualenv, from the pins in pyproject.toml
FROM python:3.11-slim AS deps
COPY pyproject.toml /tmp/pyproject.toml
RUN python -m venv /venv \
 && python -c "import tomllib; print('\n'.join(tomllib.load(open('/tmp/pyproject.toml', 'rb'))['project']['dependencies']))" > /tmp/requirements.txt \
 && /venv/bin/pip install --no-cache-dir -r /tmp/requirements.txt

# ---- fetch the embedding model once, at build time, so the running service never downloads anything
FROM deps AS model
ARG TANT_EMBED_MODEL=BAAI/bge-small-en-v1.5
RUN /venv/bin/python -c "from fastembed import TextEmbedding; TextEmbedding('${TANT_EMBED_MODEL}', cache_dir='/models')"

# ---- app: interpreter, pinned wheels, model, source, migrations
FROM python:3.11-slim AS app
RUN useradd --create-home --uid 10001 tant && mkdir /data && chown tant /data
WORKDIR /app
COPY --from=deps /venv /venv
COPY --from=model --chown=tant /models /models
COPY tant/ tant/
COPY migrations/ migrations/
COPY alembic.ini ./
ARG CODE_VERSION=unknown
ENV PATH=/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TANT_DATA_DIR=/data \
    TANT_MODEL_DIR=/models \
    TANT_CODE_VERSION=$CODE_VERSION \
    HF_HUB_OFFLINE=1
USER tant
VOLUME /data
EXPOSE 8000
ENTRYPOINT ["python", "-m", "tant"]
CMD ["serve", "--host", "0.0.0.0"]

# ---- web: static files and the edge configuration, as an unprivileged user
FROM nginxinc/nginx-unprivileged:1.29-alpine AS web
COPY deploy/nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=web-build /web/dist /usr/share/nginx/html
EXPOSE 8080
