# syntax=docker/dockerfile:1
# Images from one file:
#   --target app     pipeline jobs and the serving API (python -m reco ...), CPU torch
#   --target train   the same code on CUDA torch, for the Kubernetes GPU training Job
#   --target web     the static UI behind nginx, which also proxies /v1 to the API
# None carries a compiler, Node, npm, or pip's build cache.

# ---- build the UI
FROM node:22-slim AS web-build
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web/ ./
RUN npm run build

# ---- resolve Python dependencies into a virtualenv, from the pins in pyproject.toml
FROM python:3.11-slim AS deps
ARG TORCH_INDEX=https://download.pytorch.org/whl/cpu
COPY pyproject.toml /tmp/pyproject.toml
RUN python -m venv /venv \
 && python -c "import tomllib; print('\n'.join(tomllib.load(open('/tmp/pyproject.toml', 'rb'))['project']['dependencies']))" > /tmp/requirements.txt \
 && /venv/bin/pip install --no-cache-dir --extra-index-url ${TORCH_INDEX} -r /tmp/requirements.txt

FROM python:3.11-slim AS runtime
RUN useradd --create-home --uid 10001 reco && mkdir /data && chown reco /data
WORKDIR /app
COPY reco/ reco/
COPY migrations/ migrations/
COPY alembic.ini ./
ARG CODE_VERSION=unknown
ENV PATH=/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    RECO_DATA_DIR=/data \
    RECO_CODE_VERSION=$CODE_VERSION
VOLUME /data
EXPOSE 8000
ENTRYPOINT ["python", "-m", "reco"]
CMD ["serve", "--host", "0.0.0.0"]

# ---- app: CPU serving pods and CPU pipeline jobs
FROM runtime AS app
COPY --from=deps /venv /venv
USER reco

# ---- train: CUDA wheels; only the training Job uses this image
FROM deps AS deps-cuda
RUN /venv/bin/pip install --no-cache-dir --force-reinstall --no-deps torch==2.14.1 --index-url https://download.pytorch.org/whl/cu128

FROM runtime AS train
COPY --from=deps-cuda /venv /venv
USER reco
CMD ["train"]

# ---- web: static files and the edge configuration, as an unprivileged user
FROM nginxinc/nginx-unprivileged:1.29-alpine AS web
COPY deploy/nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=web-build /web/dist /usr/share/nginx/html
EXPOSE 8080
