from pathlib import Path
from alembic import op

revision = "0001"
down_revision = None


def upgrade():
    sql = Path(__file__).with_name("0001.sql").read_text()
    for statement in sql.split(";"):
        if statement.strip():
            op.get_bind().exec_driver_sql(statement)


def downgrade():
    raise RuntimeError("Initial schema contains user data; restore a verified database backup.")
