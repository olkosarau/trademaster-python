from alembic import op

revision = "0006"
down_revision = "0005"


def upgrade():
    op.execute("""CREATE TABLE tg_outbox(id bigserial PRIMARY KEY, bot_id bigint REFERENCES bot_instances(id),
        kind text NOT NULL, ref bigint NOT NULL, event_key text UNIQUE NOT NULL, message text NOT NULL,
        due timestamptz NOT NULL DEFAULT now(), attempts int NOT NULL DEFAULT 0, delivered timestamptz)""")
    op.execute("CREATE INDEX tg_due ON tg_outbox(due,id) WHERE delivered IS NULL")
    op.execute("""CREATE FUNCTION tg_enqueue() RETURNS trigger LANGUAGE plpgsql AS $$
      DECLARE b bigint; k text; r bigint; msg text;
      BEGIN
        IF TG_TABLE_NAME='bot_events' THEN
          IF NEW.kind NOT IN ('paused','halted','stopped') THEN RETURN NEW; END IF;
          b=NEW.bot_id; k='alert'; r=NEW.id; msg=COALESCE(NEW.details->>'reason',NEW.kind);
        ELSIF TG_TABLE_NAME='bot_decisions' THEN
          IF NEW.decision='skip' OR OLD.status=NEW.status THEN RETURN NEW; END IF;
          b=NEW.bot_id; k=NEW.status; r=NEW.id; msg=NEW.symbol||' · '||NEW.reason;
          IF k='confirmed' OR (k='blocked' AND OLD.status<>'proposed' AND NOT EXISTS(SELECT 1 FROM tg_outbox WHERE event_key='proposed:'||NEW.id)) THEN RETURN NEW; END IF;
        ELSIF TG_TABLE_NAME='trades' THEN
          IF NEW.managed_by<>'bot' OR NEW.status='open' OR OLD.status=NEW.status THEN RETURN NEW; END IF;
          SELECT id INTO b FROM bot_instances WHERE account_id=NEW.account_id;
          IF b IS NULL THEN RETURN NEW; END IF;
          k='paper_close'; r=NEW.id; msg=NEW.symbol||' · '||NEW.close_reason||' · PnL '||(NEW.pnl_gross-NEW.fee_total)||' USDT';
        ELSE
          IF NEW.state<>'closed' OR OLD.state=NEW.state THEN RETURN NEW; END IF;
          b=NEW.bot_id; k='exchange_close'; r=NEW.decision_id; msg=NEW.symbol||' · Закрыта · PnL '||NEW.net_pnl||' USDT';
        END IF;
        INSERT INTO tg_outbox(bot_id,kind,ref,event_key,message)
        VALUES(b,k,r,k||':'||r,msg) ON CONFLICT DO NOTHING;
        RETURN NEW;
      END $$""")
    for table, event in [
        ("bot_events", "INSERT"),
        ("bot_decisions", "UPDATE OF status"),
        ("trades", "UPDATE OF status"),
        ("exchange_entries", "UPDATE OF state"),
    ]:
        op.execute(
            f"CREATE TRIGGER notify_robot AFTER {event} ON {table} FOR EACH ROW EXECUTE FUNCTION tg_enqueue()"
        )
    op.execute("""CREATE TABLE position_commands(
        id uuid PRIMARY KEY, decision_id bigint NOT NULL REFERENCES exchange_entries(decision_id),
        kind text NOT NULL, amount numeric NOT NULL, expected numeric NOT NULL, state text NOT NULL,
        note text NOT NULL, created_at timestamptz NOT NULL DEFAULT now())""")
    op.execute("""CREATE UNIQUE INDEX position_command_pending ON position_commands(decision_id)
        WHERE state IN ('queued','sending')""")
    op.execute("""CREATE TABLE equity_samples(bot_id bigint REFERENCES bot_instances(id), bucket timestamptz,
        equity numeric NOT NULL, PRIMARY KEY(bot_id,bucket))""")
    op.execute("""CREATE TABLE research_runs(id bigserial PRIMARY KEY,user_id bigint REFERENCES users(id),
        params jsonb NOT NULL,result jsonb NOT NULL,created_at timestamptz DEFAULT now())""")
    op.execute("ALTER TABLE exchange_entries ADD COLUMN remaining numeric")
    op.execute("ALTER TABLE bot_decisions ADD COLUMN reference_price numeric")

    op.execute("""CREATE TABLE shadow_forecasts(signal_id uuid PRIMARY KEY REFERENCES ai_signals(id),
        probability numeric NOT NULL,baseline numeric NOT NULL,samples int NOT NULL)""")
    op.execute("""CREATE FUNCTION shadow_predict() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE n int; wins int; total int; global_wins int;
        BEGIN
        SELECT count(*),count(*) FILTER(WHERE o.result='tp'),
          count(*) FILTER(WHERE s.direction=NEW.direction AND s.score/10=NEW.score/10),
          count(*) FILTER(WHERE s.direction=NEW.direction AND s.score/10=NEW.score/10 AND o.result='tp')
          INTO total,global_wins,n,wins FROM signal_outcomes o JOIN ai_signals s ON s.id=o.signal_id
          WHERE o.result IN ('tp','sl');
        INSERT INTO shadow_forecasts VALUES(NEW.id,(wins+1.0)/(n+2),(global_wins+1.0)/(total+2),n);
        RETURN NEW; END $$""")
    op.execute(
        "CREATE TRIGGER shadow_signal AFTER INSERT ON ai_signals FOR EACH ROW EXECUTE FUNCTION shadow_predict()"
    )


def downgrade():
    raise RuntimeError("Restore a verified backup.")
