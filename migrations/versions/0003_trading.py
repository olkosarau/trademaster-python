from alembic import op

revision = "0003"
down_revision = "0002"


def upgrade():
    op.execute("""ALTER TABLE trades
        ADD COLUMN liq_price numeric(24,8),
        ADD COLUMN realized_pnl numeric(24,8) NOT NULL DEFAULT 0,
        ADD COLUMN realized_gross numeric(24,8) NOT NULL DEFAULT 0,
        ADD COLUMN partial_closes integer NOT NULL DEFAULT 0,
        ADD COLUMN adds integer NOT NULL DEFAULT 0,
        ADD COLUMN rules_ok boolean NOT NULL DEFAULT false,
        ADD COLUMN client_order_id varchar(36),
        ADD COLUMN price_source varchar(16)""")
    op.execute("""CREATE UNIQUE INDEX uq_trades_client_order ON trades(user_id, client_order_id)
        WHERE client_order_id IS NOT NULL""")
    op.execute("CREATE INDEX idx_trades_user_status ON trades(user_id, status)")
    op.execute("""CREATE TABLE limit_orders (
        id bigserial PRIMARY KEY,
        user_id bigint NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        symbol varchar(30) NOT NULL,
        side varchar(4) NOT NULL CHECK (side IN ('Buy','Sell')),
        qty numeric(24,8) NOT NULL CHECK (qty > 0),
        price numeric(24,8) NOT NULL CHECK (price > 0),
        leverage numeric(5,2) NOT NULL,
        stop_loss numeric(24,8) NOT NULL,
        take_profit numeric(24,8),
        status varchar(10) NOT NULL DEFAULT 'pending'
            CHECK (status IN ('pending','filled','canceled','expired','rejected')),
        note text,
        trade_id bigint REFERENCES trades(id),
        client_order_id varchar(36) NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        expires_at timestamptz NOT NULL)""")
    op.execute("CREATE UNIQUE INDEX uq_limit_client_order ON limit_orders(user_id, client_order_id)")
    op.execute("""CREATE UNIQUE INDEX uq_limit_pending_symbol ON limit_orders(user_id, symbol)
        WHERE status = 'pending'""")


def downgrade():
    raise RuntimeError("Restore a backup to roll back the trading migration")
