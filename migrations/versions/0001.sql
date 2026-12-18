CREATE TABLE users (
    id BIGSERIAL PRIMARY KEY,
    telegram_id BIGINT UNIQUE,
      username TEXT, first_name TEXT, language_code VARCHAR(8),
      xp_total INTEGER NOT NULL DEFAULT 0,
      level INTEGER NOT NULL DEFAULT 1,
      is_admin BOOLEAN NOT NULL DEFAULT FALSE,
      is_blocked BOOLEAN NOT NULL DEFAULT FALSE,
      bot_blocked BOOLEAN NOT NULL DEFAULT FALSE,
      notify_signals BOOLEAN NOT NULL DEFAULT TRUE,
      created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      last_active_at TIMESTAMPTZ
  );

CREATE TABLE user_consents (
    id BIGSERIAL PRIMARY KEY,
       user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
       doc_type VARCHAR(20) NOT NULL CHECK (doc_type IN
  ('terms','risk','privacy')),
    doc_version VARCHAR(20) NOT NULL,
       accepted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
       UNIQUE (user_id, doc_type, doc_version)
  );

CREATE TABLE api_keys (
       id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
       user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
       env VARCHAR(12) NOT NULL CHECK (env IN ('live','bybit_demo')),
       key_hint VARCHAR(8) NOT NULL,
       key_nonce BYTEA NOT NULL, key_enc BYTEA NOT NULL,
       secret_nonce BYTEA NOT NULL, secret_enc BYTEA NOT NULL,
       enc_key_version SMALLINT NOT NULL,
       permissions JSONB NOT NULL,
       ip_restricted BOOLEAN NOT NULL DEFAULT FALSE,
       expires_at TIMESTAMPTZ,
    status VARCHAR(12) NOT NULL DEFAULT 'active' CHECK (status IN
  ('active','revoked','invalid')),
       last_verified_at TIMESTAMPTZ,
       created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
  );

CREATE UNIQUE INDEX uq_api_keys_active ON api_keys (user_id, env) WHERE
  status = 'active';

CREATE TABLE accounts (
       id BIGSERIAL PRIMARY KEY,
       user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
       mode VARCHAR(12) NOT NULL CHECK (mode IN ('paper','bybit_demo','live')),
       currency VARCHAR(10) NOT NULL DEFAULT 'USDT',
       balance NUMERIC(24,8) NOT NULL DEFAULT 0,
       equity NUMERIC(24,8), available NUMERIC(24,8),
       synced_at TIMESTAMPTZ,
       UNIQUE (user_id, mode)
  );

CREATE TABLE ledger_entries (
    id BIGSERIAL PRIMARY KEY,
      account_id BIGINT NOT NULL REFERENCES accounts(id),
      type VARCHAR(20) NOT NULL CHECK (type IN
  ('paper_topup','trade_pnl','fee','funding','deposit','withdrawal','adjustment')),
      amount NUMERIC(24,8) NOT NULL,
      balance_after NUMERIC(24,8),
      trade_id BIGINT,
      ref TEXT,
      created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
  );

CREATE UNIQUE INDEX uq_ledger_ref ON ledger_entries (account_id, type, ref)
  WHERE ref IS NOT NULL;

CREATE TABLE orders (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
      user_id BIGINT NOT NULL REFERENCES users(id),
      account_id BIGINT NOT NULL REFERENCES accounts(id),
      mode VARCHAR(12) NOT NULL,
      symbol VARCHAR(30) NOT NULL,
      side VARCHAR(4) NOT NULL CHECK (side IN ('Buy','Sell')),
      order_type VARCHAR(12) NOT NULL CHECK (order_type IN ('Market','Limit')),
      qty NUMERIC(24,8) NOT NULL CHECK (qty > 0),
      price NUMERIC(24,8),
      reduce_only BOOLEAN NOT NULL DEFAULT FALSE,
      leverage NUMERIC(5,2) NOT NULL DEFAULT 1,
       stop_loss NUMERIC(24,8), take_profit NUMERIC(24,8),
       status VARCHAR(16) NOT NULL DEFAULT 'new' CHECK (status IN
         ('new','partially_filled','filled','cancelled','rejected')),
       reject_code VARCHAR(30),
       client_order_id VARCHAR(36) NOT NULL UNIQUE,
       exchange_order_id VARCHAR(64),
       signal_id UUID,
       entry_reason VARCHAR(12) NOT NULL DEFAULT 'manual'
         CHECK (entry_reason IN ('ai_signal','manual','simulator','bot')),
       trade_id BIGINT,
       created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
       updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
  );

CREATE TABLE fills (
       id BIGSERIAL PRIMARY KEY,
       order_id UUID NOT NULL REFERENCES orders(id),
       trade_id BIGINT,
       price NUMERIC(24,8) NOT NULL, qty NUMERIC(24,8) NOT NULL,
       fee NUMERIC(24,8) NOT NULL DEFAULT 0,
       is_maker BOOLEAN NOT NULL DEFAULT FALSE,
       exec_id VARCHAR(64) UNIQUE,
       executed_at TIMESTAMPTZ NOT NULL
  );

CREATE TABLE trades (
    id BIGSERIAL PRIMARY KEY,
       user_id BIGINT NOT NULL REFERENCES users(id),
       account_id BIGINT NOT NULL REFERENCES accounts(id),
       mode VARCHAR(12) NOT NULL,
       symbol VARCHAR(30) NOT NULL,
       side VARCHAR(4) NOT NULL CHECK (side IN ('Buy','Sell')),
       qty NUMERIC(24,8) NOT NULL,
       leverage NUMERIC(5,2) NOT NULL,
       avg_entry NUMERIC(24,8) NOT NULL, avg_exit NUMERIC(24,8),
       stop_loss NUMERIC(24,8), take_profit NUMERIC(24,8),
       initial_risk NUMERIC(24,8) NOT NULL,
       sl_moved_away BOOLEAN NOT NULL DEFAULT FALSE,
       fee_total NUMERIC(24,8) NOT NULL DEFAULT 0,
       funding_total NUMERIC(24,8) NOT NULL DEFAULT 0,
       pnl_gross NUMERIC(24,8), pnl_net NUMERIC(24,8),
    roe_pct NUMERIC(12,4), rr_realized NUMERIC(8,3),
    status VARCHAR(12) NOT NULL DEFAULT 'open' CHECK (status IN
  ('open','closed','liquidated')),
    close_reason VARCHAR(12) CHECK (close_reason IN
  ('manual','sl','tp','liquidation','sync')),
       signal_id UUID,
       entry_reason VARCHAR(12) NOT NULL DEFAULT 'manual',
       opened_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
       closed_at TIMESTAMPTZ
  );

CREATE TABLE ai_signals (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
       symbol VARCHAR(30) NOT NULL,
       direction VARCHAR(5) NOT NULL CHECK (direction IN ('long','short')),
       score SMALLINT NOT NULL CHECK (score BETWEEN 0 AND 100),
       entry_low NUMERIC(24,8) NOT NULL, entry_high NUMERIC(24,8) NOT NULL,
       stop_loss NUMERIC(24,8) NOT NULL, take_profit NUMERIC(24,8) NOT NULL,
       risk_reward NUMERIC(5,2) NOT NULL,
       rationale TEXT NOT NULL, risk_factors TEXT, invalidation TEXT,
       features JSONB NOT NULL, news_refs JSONB,
       model VARCHAR(60), prompt_version VARCHAR(20),
       status VARCHAR(12) NOT NULL DEFAULT 'active' CHECK (status IN
         ('active','executed','expired','invalidated')),
       expires_at TIMESTAMPTZ NOT NULL,
       created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
  );

CREATE UNIQUE INDEX uq_signal_active ON ai_signals (symbol, direction) WHERE
  status = 'active';

CREATE TABLE signal_outcomes (
       signal_id UUID PRIMARY KEY REFERENCES ai_signals(id),
       result VARCHAR(8) NOT NULL CHECK (result IN ('tp','sl','expired')),
       mfe_pct NUMERIC(8,3), mae_pct NUMERIC(8,3),
       resolved_at TIMESTAMPTZ NOT NULL
  );

CREATE TABLE news_items (
       id BIGSERIAL PRIMARY KEY,
       source VARCHAR(40) NOT NULL, url TEXT NOT NULL,
       url_hash CHAR(64) NOT NULL UNIQUE,
       title TEXT NOT NULL, published_at TIMESTAMPTZ,
       symbols TEXT[], sentiment NUMERIC(4,2), summary TEXT,
       created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
  );

CREATE TABLE sentiment_snapshots (
    id BIGSERIAL PRIMARY KEY,
       taken_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
       fear_greed SMALLINT, composite SMALLINT NOT NULL, components JSONB NOT NULL
  );

CREATE TABLE market_events (
       id BIGSERIAL PRIMARY KEY,
       symbol VARCHAR(30), kind VARCHAR(20) NOT NULL CHECK (kind IN
          ('volume_spike','price_move','funding_extreme','oi_jump','whale_tx')),
       magnitude NUMERIC(12,4), details JSONB,
       detected_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
  );

CREATE TABLE llm_usage (
       id BIGSERIAL PRIMARY KEY,
       purpose VARCHAR(20) NOT NULL, provider VARCHAR(20) NOT NULL, model
  VARCHAR(60) NOT NULL,
    tokens_in INTEGER, tokens_out INTEGER, cost_usd NUMERIC(10,6),
       latency_ms INTEGER, status VARCHAR(12) NOT NULL,
       created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
  );

CREATE TABLE lessons (
    id SERIAL PRIMARY KEY,
       module_code VARCHAR(20) NOT NULL, module_order SMALLINT NOT NULL,
       order_index SMALLINT NOT NULL, title TEXT NOT NULL,
       content_md TEXT NOT NULL, xp_reward INTEGER NOT NULL DEFAULT 20,
       version INTEGER NOT NULL DEFAULT 1, is_published BOOLEAN NOT NULL DEFAULT
  FALSE,
       UNIQUE (module_code, order_index)
  );

CREATE TABLE quiz_questions (
       id SERIAL PRIMARY KEY,
       lesson_id INTEGER NOT NULL REFERENCES lessons(id) ON DELETE CASCADE,
       question TEXT NOT NULL, options JSONB NOT NULL,
       correct_idx SMALLINT NOT NULL, explanation TEXT
  );

CREATE TABLE quiz_attempts (
       id BIGSERIAL PRIMARY KEY,
       user_id BIGINT NOT NULL REFERENCES users(id),
       lesson_id INTEGER NOT NULL REFERENCES lessons(id),
       question_ids INTEGER[] NOT NULL, answers JSONB NOT NULL,
       score NUMERIC(4,3) NOT NULL, passed BOOLEAN NOT NULL,
       created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
  );

CREATE TABLE user_progress (
       user_id BIGINT NOT NULL REFERENCES users(id),
       lesson_id INTEGER NOT NULL REFERENCES lessons(id),
       best_score NUMERIC(4,3), completed_at TIMESTAMPTZ,
       PRIMARY KEY (user_id, lesson_id)
  );

CREATE TABLE sim_scenarios (
    id SERIAL PRIMARY KEY,
       module_code VARCHAR(20), difficulty SMALLINT NOT NULL,
       symbol VARCHAR(30) NOT NULL, timeframe VARCHAR(8) NOT NULL,
       candles_before JSONB NOT NULL, candles_after JSONB NOT NULL,
       hint_md TEXT, is_published BOOLEAN NOT NULL DEFAULT FALSE
  );

CREATE TABLE sim_attempts (
       id BIGSERIAL PRIMARY KEY,
       user_id BIGINT NOT NULL REFERENCES users(id),
       scenario_id INTEGER NOT NULL REFERENCES sim_scenarios(id),
       side VARCHAR(4) NOT NULL, entry NUMERIC(24,8) NOT NULL,
       stop_loss NUMERIC(24,8) NOT NULL, take_profit NUMERIC(24,8),
    result VARCHAR(8) NOT NULL, rr_realized NUMERIC(8,3), score SMALLINT NOT
  NULL,
       created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
  );

CREATE TABLE achievements (
       id SERIAL PRIMARY KEY, code VARCHAR(40) UNIQUE NOT NULL,
       title TEXT NOT NULL, description TEXT, xp_reward INTEGER NOT NULL DEFAULT 0
  );

CREATE TABLE user_achievements (
       user_id BIGINT NOT NULL REFERENCES users(id),
       achievement_id INTEGER NOT NULL REFERENCES achievements(id),
       unlocked_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
       PRIMARY KEY (user_id, achievement_id)
  );

CREATE TABLE xp_events (
       id BIGSERIAL PRIMARY KEY,
       user_id BIGINT NOT NULL REFERENCES users(id),
       source VARCHAR(30) NOT NULL, source_id TEXT NOT NULL,
       amount INTEGER NOT NULL,
       created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
       UNIQUE (user_id, source, source_id)
  );

CREATE TABLE admin_audit_log (
    id BIGSERIAL PRIMARY KEY,
       admin_user_id BIGINT NOT NULL REFERENCES users(id),
       action VARCHAR(50) NOT NULL, entity_type VARCHAR(30), entity_id TEXT,
       details JSONB, ip_address INET,
       created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
  );

CREATE TABLE broadcasts (
       id BIGSERIAL PRIMARY KEY,
       created_by BIGINT NOT NULL REFERENCES users(id),
       text_html TEXT NOT NULL, segment JSONB,
       status VARCHAR(12) NOT NULL DEFAULT 'draft' CHECK (status IN
          ('draft','confirmed','sending','done','cancelled')),
       total INTEGER DEFAULT 0, sent INTEGER DEFAULT 0, failed INTEGER DEFAULT 0,
       created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), finished_at TIMESTAMPTZ
  );

CREATE TABLE broadcast_deliveries (
       broadcast_id BIGINT NOT NULL REFERENCES broadcasts(id),
       user_id BIGINT NOT NULL REFERENCES users(id),
       status VARCHAR(10) NOT NULL, error TEXT,
       PRIMARY KEY (broadcast_id, user_id)
  );

CREATE TABLE idempotency_keys (
       user_id BIGINT NOT NULL, key VARCHAR(64) NOT NULL,
       request_hash CHAR(64) NOT NULL, response JSONB,
       created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
       PRIMARY KEY (user_id, key)
  );

CREATE INDEX idx_trades_user_open ON trades (user_id, mode) WHERE status =
  'open';

CREATE INDEX idx_trades_closed ON trades (closed_at DESC) WHERE status <>
  'open';

CREATE INDEX idx_trades_symbol ON trades (symbol, mode);

CREATE INDEX idx_orders_user_status ON orders (user_id, status);

CREATE INDEX idx_fills_order ON fills (order_id);

CREATE INDEX idx_ledger_account ON ledger_entries (account_id, created_at
  DESC);

CREATE INDEX idx_signals_status ON ai_signals (status, created_at DESC);

CREATE INDEX idx_news_published ON news_items (published_at DESC);

CREATE TABLE strategies (
    id SERIAL PRIMARY KEY,
    code VARCHAR(40) UNIQUE NOT NULL,
    name TEXT NOT NULL, description TEXT,
       params_schema JSONB NOT NULL,
       version INTEGER NOT NULL DEFAULT 1,
       is_active BOOLEAN NOT NULL DEFAULT TRUE
  );

CREATE TABLE bot_instances (
       id BIGSERIAL PRIMARY KEY,
       user_id BIGINT NOT NULL REFERENCES users(id),
       account_id BIGINT NOT NULL REFERENCES accounts(id),
       mode VARCHAR(12) NOT NULL CHECK (mode IN ('paper','bybit_demo','live')),
       strategy_id INTEGER NOT NULL REFERENCES strategies(id),
    params JSONB NOT NULL, limits JSONB NOT NULL,
    control VARCHAR(12) NOT NULL DEFAULT 'auto_confirm' CHECK (control IN
  ('auto','auto_confirm')),
    status VARCHAR(10) NOT NULL DEFAULT 'stopped'
          CHECK (status IN ('stopped','running','paused','halted')),
       halt_reason TEXT, peak_equity NUMERIC(24,8),
       started_at TIMESTAMPTZ, updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
  );

CREATE UNIQUE INDEX uq_bot_active ON bot_instances (user_id, mode)
     WHERE status IN ('running','paused');

CREATE TABLE bot_decisions (
    id BIGSERIAL PRIMARY KEY,
    bot_id BIGINT NOT NULL REFERENCES bot_instances(id),
    symbol VARCHAR(30) NOT NULL,
    decision VARCHAR(10) NOT NULL CHECK (decision IN
         ('open','add','reduce','close','move_sl','skip')),
       status VARCHAR(10) NOT NULL CHECK (status IN
         ('proposed','confirmed','rejected','expired','executed','blocked')),
       features JSONB NOT NULL, scenario JSONB, risk_check JSONB,
       reason TEXT NOT NULL, order_id UUID,
       created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), decided_at TIMESTAMPTZ
  );

CREATE TABLE bot_events (
    id BIGSERIAL PRIMARY KEY,
    bot_id BIGINT NOT NULL REFERENCES bot_instances(id),
     kind VARCHAR(20) NOT NULL CHECK (kind IN
  ('started','stopped','paused','halted',
       'kill_switch','limit_hit','error','reconcile_mismatch')),
     details JSONB, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
  );

CREATE TABLE backtest_runs (
    id BIGSERIAL PRIMARY KEY,
    strategy_id INTEGER NOT NULL REFERENCES strategies(id),
    params JSONB NOT NULL, period_from TIMESTAMPTZ NOT NULL, period_to
  TIMESTAMPTZ NOT NULL,
    fee_model JSONB NOT NULL, metrics JSONB, status VARCHAR(10) NOT NULL,
       created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
  );

ALTER TABLE users ADD COLUMN live_allowed boolean NOT NULL DEFAULT false,
  ADD COLUMN auto_trading_allowed boolean NOT NULL DEFAULT false,
  ADD COLUMN live_auto_allowed boolean NOT NULL DEFAULT false;
ALTER TABLE accounts ADD COLUMN cycle integer NOT NULL DEFAULT 1,
  ADD UNIQUE(id, user_id, mode);
ALTER TABLE trades ADD COLUMN cycle integer NOT NULL DEFAULT 1,
  ADD COLUMN initial_margin numeric(24,8),
  ADD COLUMN managed_by text NOT NULL DEFAULT 'manual' CHECK (managed_by IN ('manual','bot')),
  ADD FOREIGN KEY(account_id,user_id,mode) REFERENCES accounts(id,user_id,mode);
ALTER TABLE bot_instances ADD FOREIGN KEY(account_id,user_id,mode) REFERENCES accounts(id,user_id,mode);
ALTER TABLE orders ADD FOREIGN KEY(account_id,user_id,mode) REFERENCES accounts(id,user_id,mode),
  ADD COLUMN bot_decision_id bigint REFERENCES bot_decisions(id),
  ADD FOREIGN KEY(trade_id) REFERENCES trades(id),
  ADD FOREIGN KEY(signal_id) REFERENCES ai_signals(id);
ALTER TABLE trades ADD FOREIGN KEY(signal_id) REFERENCES ai_signals(id);
ALTER TABLE fills ADD FOREIGN KEY(trade_id) REFERENCES trades(id);
ALTER TABLE ledger_entries ADD FOREIGN KEY(trade_id) REFERENCES trades(id);
ALTER TABLE bot_decisions ADD COLUMN decision_key text UNIQUE,
  ADD FOREIGN KEY(order_id) REFERENCES orders(id);
CREATE TABLE service_identity (
  name text PRIMARY KEY,
  user_id bigint NOT NULL UNIQUE REFERENCES users(id)
);

