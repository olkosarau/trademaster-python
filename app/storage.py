import os
from decimal import Decimal

START_BALANCE = Decimal("10000.00000000")


def connect():
    import psycopg
    return psycopg.connect(host=os.getenv("PGHOST","db"), port=int(os.getenv("PGPORT","5432")), dbname="trademaster", user="trademaster",
                           password=os.environ["POSTGRES_PASSWORD"], connect_timeout=3)


def head_revision():
    """Newest migration shipped with this release, so health never lags behind new migrations."""
    from pathlib import Path
    import re
    versions = Path(__file__).resolve().parent.parent / "migrations" / "versions"
    found = [m.group(1) for f in versions.glob("*.py")
             for m in [re.search(r'^revision = "([0-9]+)"', f.read_text(), re.M)] if m]
    return max(found)


def ready():
    with connect() as conn:
        return conn.execute("SELECT version_num FROM alembic_version").fetchone() == (head_revision(),)


def account():
    with connect() as conn:
        row = conn.execute("""
            SELECT a.id, a.balance, a.currency, a.cycle
              FROM service_identity s JOIN accounts a ON a.user_id = s.user_id
             WHERE s.name = 'operator' AND a.mode = 'paper'
        """).fetchone()
    if row is None:
        raise RuntimeError("Operator account has not been initialized")
    return dict(id=row[0], balance=str(row[1]), currency=row[2], cycle=row[3], mode="paper")


def bootstrap():
    with connect() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(839221)")
        if conn.execute("SELECT 1 FROM service_identity WHERE name='operator'").fetchone():
            return
        user = conn.execute("INSERT INTO users DEFAULT VALUES RETURNING id").fetchone()[0]
        conn.execute("INSERT INTO service_identity VALUES ('operator', %s)", (user,))
        ensure_paper(conn, user)


def ensure_paper(conn, user):
    row = conn.execute("""
        INSERT INTO accounts(user_id, mode, balance, equity, available)
        VALUES (%s, 'paper', %s, %s, %s) ON CONFLICT(user_id, mode) DO NOTHING RETURNING id
    """, (user, START_BALANCE, START_BALANCE, START_BALANCE)).fetchone()
    if row:
        conn.execute("""
            INSERT INTO ledger_entries(account_id,type,amount,balance_after,ref)
            VALUES (%s,'paper_topup',%s,%s,'initial')
        """, (row[0], START_BALANCE, START_BALANCE))


if __name__ == "__main__":
    bootstrap()
    from . import seed

    seed.run()
