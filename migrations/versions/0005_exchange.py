from alembic import op

revision = "0005"
down_revision = "0004"


def upgrade():
    op.execute("""CREATE UNIQUE INDEX bot_exchange_account ON bot_instances(user_id,mode)
                  WHERE mode IN ('bybit_demo','live')""")
    op.execute("""CREATE TABLE exchange_entries (
        decision_id bigint PRIMARY KEY REFERENCES bot_decisions(id),
        bot_id bigint NOT NULL REFERENCES bot_instances(id),
        key_id uuid NOT NULL, link varchar(36) UNIQUE NOT NULL, symbol text NOT NULL,
        payload jsonb NOT NULL, state text NOT NULL CHECK(state IN
        ('sending','accepted','open','closed','cancelled','rejected')),
        order_id text, filled numeric NOT NULL DEFAULT 0, avg_price numeric,
        fees numeric, executions jsonb NOT NULL DEFAULT '[]', exits jsonb NOT NULL DEFAULT '[]',
        net_pnl numeric, closed_at timestamptz, created_at timestamptz NOT NULL DEFAULT now())""")
    op.execute("""CREATE INDEX exchange_tracking ON exchange_entries(bot_id,state)""")
    op.execute("ALTER TABLE bot_instances ADD COLUMN exchange_key uuid")
    op.execute("""CREATE UNIQUE INDEX bot_bybit_identity ON bot_instances(mode,(params->>'exchange_uid'))
                  WHERE params ? 'exchange_uid'""")


def downgrade():
    raise RuntimeError("Restore a verified backup before downgrading.")
