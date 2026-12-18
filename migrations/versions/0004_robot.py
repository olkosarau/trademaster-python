from alembic import op

revision = "0004"
down_revision = "0003"


def upgrade():
    op.execute("""INSERT INTO strategies(code,name,params_schema)
                  VALUES ('paper_radar_v1','Paper radar','{}') ON CONFLICT(code) DO NOTHING""")
    op.execute("""ALTER TABLE bot_instances ADD COLUMN day_utc date,
        ADD COLUMN day_equity numeric(24,8), ADD COLUMN heartbeat timestamptz,
        ADD COLUMN streak_since timestamptz, ADD COLUMN account_cycle integer""")
    op.execute("""CREATE UNIQUE INDEX uq_robot_paper ON bot_instances(user_id)
                  WHERE mode='paper'""")
    op.execute("""ALTER TABLE bot_decisions ADD COLUMN expires_at timestamptz,
        ADD COLUMN trade_id bigint REFERENCES trades(id)""")
    op.execute("CREATE INDEX bot_history ON bot_decisions(bot_id,id DESC)")
    # Stage 3 signals could have been derived from a fallback exchange.
    op.execute("UPDATE ai_signals SET status='expired' WHERE status='active'")


def downgrade():
    raise RuntimeError("Restore the pre-upgrade backup")
