# Pipeline image: mim CLI, dbt project, migrations, Dagster definitions.
# Two stages: pip, wheels and the dbt package download happen in `build`; the runtime image gets
# the finished virtualenv and the source, and no compiler or package cache.

FROM python:3.11-slim AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH
COPY pyproject.toml ./
COPY mim ./mim
# editable: mim finds dbt/, migrations/ and report/ relative to its own source tree (/app)
RUN pip install -e ".[ui]"
COPY dbt ./dbt
RUN dbt deps --project-dir dbt --profiles-dir dbt

FROM python:3.11-slim AS runtime
ENV PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1 MIM_DATA_DIR=/data DAGSTER_HOME=/dagster
RUN useradd --create-home --uid 10001 mim \
    && mkdir -p /data /dagster /site \
    && chown mim:mim /data /dagster /site
WORKDIR /app
COPY --from=build /opt/venv /opt/venv
COPY --from=build --chown=mim:mim /app /app
COPY --chown=mim:mim alembic.ini ./
COPY --chown=mim:mim migrations ./migrations
# archived captures and CPI files committed with the repo: the real half of the seed data
COPY --chown=mim:mim data /seed
USER mim
ENTRYPOINT ["mim"]
CMD ["health"]
