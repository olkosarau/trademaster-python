"""Run in the api container after deployment. Never resets an account."""
from concurrent.futures import ThreadPoolExecutor
from app.storage import bootstrap, connect, account, ready


def main():
    assert ready()
    before = account()
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: bootstrap(), range(8)))
    assert before == account()
    with connect() as conn:
        count, balance = conn.execute("""
            SELECT count(*) FILTER (WHERE ref='initial' AND type='paper_topup'), sum(amount)
            FROM ledger_entries WHERE account_id=%s
        """, (before["id"],)).fetchone()
        assert count == 1 and str(balance) == before["balance"]
    print("PostgreSQL migrations, bootstrap idempotency and ledger balance OK")


if __name__ == "__main__":
    main()
