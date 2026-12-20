from alembic import context
from sqlalchemy import create_engine, make_url

from mim.config import db_url

# psycopg2 is the driver dbt-postgres already installs; no second driver for migrations
engine = create_engine(make_url(db_url("admin")).set(drivername="postgresql+psycopg2"))
with engine.connect() as connection:
    context.configure(connection=connection, target_metadata=None, version_table_schema="public")
    with context.begin_transaction():
        context.run_migrations()
