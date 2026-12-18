from alembic import op

revision = "0002"
down_revision = "0001"


def upgrade():
    op.execute("""CREATE TABLE user_sessions (
        digest char(64) PRIMARY KEY, user_id bigint NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        expires_at timestamptz NOT NULL, source_bot bigint)""")
    op.execute("CREATE INDEX sessions_expiry ON user_sessions(expires_at)")
    op.execute("""CREATE TABLE used_launches (
        digest char(64) PRIMARY KEY, expires_at timestamptz NOT NULL)""")
    op.execute("CREATE INDEX launches_expiry ON used_launches(expires_at)")
    op.execute("""CREATE TABLE personal_bots (
        user_id bigint PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
        bot_id bigint UNIQUE NOT NULL, username text NOT NULL,
        nonce bytea NOT NULL, token_enc bytea NOT NULL, verified_at timestamptz NOT NULL DEFAULT now())""")
    op.execute("""CREATE UNIQUE INDEX uq_api_keys_connected ON api_keys(user_id,env)
        WHERE status IN ('active','invalid')""")


def downgrade():
    raise RuntimeError("Restore a backup to roll back the cabinet migration")
