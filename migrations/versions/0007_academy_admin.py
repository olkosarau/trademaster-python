from alembic import op

revision = "0007"
down_revision = "0006"


def upgrade():
    # Академия, админка и рассылки используют таблицы первой миграции; здесь только недостающее.
    op.execute("ALTER TABLE lessons ADD COLUMN module_title text")
    op.execute("ALTER TABLE broadcast_deliveries ADD COLUMN attempts int NOT NULL DEFAULT 0")
    op.execute("ALTER TABLE broadcast_deliveries ADD COLUMN due timestamptz NOT NULL DEFAULT now()")
    op.execute("CREATE INDEX broadcast_pending ON broadcast_deliveries(due) WHERE status='pending'")
    op.execute("""CREATE TABLE llm_keys(
        user_id bigint PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
        provider text NOT NULL CHECK (provider IN ('anthropic','openai')),
        key_hint text NOT NULL, nonce bytea NOT NULL, key_enc bytea NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now())""")
    op.execute("""CREATE TABLE mentor_messages(
        id bigserial PRIMARY KEY, user_id bigint NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        role text NOT NULL CHECK (role IN ('user','assistant')), content text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now())""")
    op.execute("CREATE INDEX mentor_recent ON mentor_messages(user_id,id DESC)")
    op.execute("""CREATE TABLE deposits(
        id bigserial PRIMARY KEY, user_id bigint NOT NULL REFERENCES users(id),
        kind text NOT NULL CHECK (kind IN ('deposit','withdrawal')),
        amount numeric(24,8) NOT NULL CHECK (amount > 0), currency text NOT NULL DEFAULT 'USDT',
        note text, created_by bigint NOT NULL REFERENCES users(id),
        created_at timestamptz NOT NULL DEFAULT now())""")
    op.execute("CREATE INDEX deposits_user ON deposits(user_id,id DESC)")
    op.execute("CREATE TABLE tg_updates_seen(update_id bigint PRIMARY KEY, seen timestamptz NOT NULL DEFAULT now())")
