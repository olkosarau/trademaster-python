import os
from alembic import context
from sqlalchemy import URL, create_engine

url = URL.create("postgresql+psycopg", username="trademaster",
                 password=os.environ["POSTGRES_PASSWORD"], host=os.getenv("PGHOST","db"), port=int(os.getenv("PGPORT","5432")), database="trademaster")
with create_engine(url).begin() as connection:
    connection.exec_driver_sql("SELECT pg_advisory_xact_lock(839220)")
    context.configure(connection=connection)
    with context.begin_transaction():
        context.run_migrations()
