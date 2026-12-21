-- Idempotent schema initialization for VPN platform (bot_db)
-- Compatible with PostgreSQL 16
-- Safe to re-run manually: all DDL uses IF NOT EXISTS or DO $$ guards.

-- ============================================================================
-- 1. Core tables without dependencies
-- ============================================================================

CREATE TABLE IF NOT EXISTS registrate_msg_user (
    tg_id int8 NOT NULL,
    is_msg int8 DEFAULT 0 NULL
);

CREATE TABLE IF NOT EXISTS cache (
    key TEXT NOT NULL PRIMARY KEY,
    value JSONB NOT NULL,
    expires_at TIMESTAMP WITH TIME ZONE
);

CREATE TABLE IF NOT EXISTS mass_mailing (
    id SERIAL PRIMARY KEY,
    title TEXT NOT NULL,
    emoji TEXT NOT NULL
);

-- ============================================================================
-- 2. Servers & Tariffs (tables that others depend on)
-- ============================================================================

CREATE TABLE IF NOT EXISTS servers
(
    id               SERIAL PRIMARY KEY,
    cluster_name     TEXT NOT NULL,
    server_name      TEXT NOT NULL,
    api_url          TEXT NOT NULL,
    subscription_url TEXT NOT NULL,
    login            TEXT NOT NULL,
    password         TEXT NOT NULL,
    UNIQUE (cluster_name, server_name)
);

CREATE TABLE IF NOT EXISTS tariff
(
    id SERIAL PRIMARY KEY,
    name_tariff TEXT NOT NULL,
    amount REAL NOT NULL DEFAULT 0.0,
    description TEXT,
    limit_ip INTEGER NOT NULL DEFAULT 0,
    period INTEGER NOT NULL DEFAULT 30,
    traffic_limit REAL NOT NULL DEFAULT 0.0
);

-- ============================================================================
-- 3. Users (depends on servers)
-- ============================================================================

CREATE TABLE IF NOT EXISTS users (
    tg_id int8 NOT NULL,
    username text NULL,
    first_name text NULL,
    last_name text NULL,
    language_code text NULL,
    balance REAL NOT NULL DEFAULT 0.0,
    is_bot bool DEFAULT false NULL,
    created_at timestamptz DEFAULT CURRENT_TIMESTAMP NULL,
    updated_at timestamptz DEFAULT CURRENT_TIMESTAMP NULL,
    is_admin bool DEFAULT false NULL,
    trial int4 DEFAULT 0 NOT NULL,
    server_id int4 NULL,
    check_referral bool DEFAULT false NULL,
    is_blocked bool DEFAULT false NULL,
    CONSTRAINT users_pkey PRIMARY KEY (tg_id)
    -- NOTE: FK fk_user_server (users.server_id -> servers.id) намеренно убран.
    -- Режим single-panel: таблица servers может быть пустой, конфиг сервера
    -- берётся из .env через get_env_server(). Жёсткий FK блокировал авто-регистрацию
    -- новых пользователей (bot шлёт server_id=2) при пустой servers.
    -- См. models/servers/server.py:get_env_server.
);

-- Add missing referral_id (migration 008; BIGINT per migration 016 —
-- хранит referrer_tg_id, который BIGINT; INTEGER вызывал `integer out of range`
-- для tg_id > 2^31-1).
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'users' AND column_name = 'referral_id'
    ) THEN
        ALTER TABLE users ADD COLUMN referral_id BIGINT;
    END IF;
END $$;

-- ============================================================================
-- 4. Payments (depends on users)
-- ============================================================================

CREATE TABLE IF NOT EXISTS payments
(
    id             SERIAL PRIMARY KEY,
    payment_id     TEXT UNIQUE,
    tg_id          BIGINT NOT NULL,
    amount         REAL   NOT NULL DEFAULT 0.0,
    status         TEXT                     DEFAULT 'pending',
    created_at     TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
    payment_type   TEXT NOT NULL,
    number_of_months INTEGER NOT NULL DEFAULT 1,
    discount_percent INTEGER NOT NULL DEFAULT 0,
    referral_discount REAL NOT NULL DEFAULT 0.0,
    balance_discount REAL NOT NULL DEFAULT 0.0,
    -- Момент захвата платежа для обработки (см. PaymentRepository.claim_pending).
    processing_started_at TIMESTAMP WITH TIME ZONE,
    -- Токен владельца захвата (claim-token): release/complete только при совпадении.
    processing_token TEXT,
    -- Момент перехода в 'succeeded' (см. PaymentRepository.complete_claim). NULL у исторических строк.
    succeeded_at TIMESTAMP WITH TIME ZONE,
    -- Целевой срок продления, зафиксированный до обращения к панели (см. reserve_renewal_expiry).
    renewal_expiry_time BIGINT
);

-- Существующие БД: колонки claim/renewal добавляем явно (CREATE TABLE выше на них не влияет).
ALTER TABLE payments ADD COLUMN IF NOT EXISTS processing_started_at TIMESTAMP WITH TIME ZONE;
ALTER TABLE payments ADD COLUMN IF NOT EXISTS processing_token TEXT;
ALTER TABLE payments ADD COLUMN IF NOT EXISTS succeeded_at TIMESTAMP WITH TIME ZONE;
ALTER TABLE payments ADD COLUMN IF NOT EXISTS renewal_expiry_time BIGINT;

-- Backfill safety: ensure existing rows have referral_discount before any NOT NULL enforcement
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'payments' AND column_name = 'referral_discount'
    ) THEN
        UPDATE payments SET referral_discount = 0.0 WHERE referral_discount IS NULL;
        ALTER TABLE payments ALTER COLUMN referral_discount SET NOT NULL;
    ELSE
        ALTER TABLE payments ADD COLUMN referral_discount REAL NOT NULL DEFAULT 0.0;
    END IF;
END $$;

-- ============================================================================
-- 5. Keys (depends on users, tariff)
-- ============================================================================

CREATE TABLE IF NOT EXISTS keys
(
    tg_id BIGINT NOT NULL,
    client_id TEXT NOT NULL,
    email TEXT NOT NULL,
    created_at BIGINT NOT NULL,
    expiry_time BIGINT NOT NULL,
    key TEXT NOT NULL,
    total_gb REAL NOT NULL DEFAULT 10.0,
    reset_date BIGINT NOT NULL DEFAULT 0,
    inbound_id INTEGER NOT NULL,
    notified_10h BOOLEAN NOT NULL DEFAULT FALSE,
    notified_24h BOOLEAN NOT NULL DEFAULT FALSE,
    tariff_id INTEGER,
    tariff_description TEXT,
    name_tariff TEXT,
    amount REAL,
    limit_ip INTEGER,
    period INTEGER,
    used_traffic REAL NOT NULL DEFAULT 0.0,
    server_info JSONB,
    converted_tg_id BIGINT,
    landing_uid VARCHAR(64),
    -- Платёж, по которому выдан ключ (см. uq_keys_payment_id ниже).
    payment_id TEXT,
    -- Флаг отправки уведомления об истечении ключа (см. key_expired_grace funnel).
    notified_expired_grace BOOLEAN DEFAULT FALSE,
    UNIQUE (tg_id, client_id),
    UNIQUE (email)
);

CREATE INDEX IF NOT EXISTS idx_keys_landing_uid ON keys(landing_uid)
    WHERE landing_uid IS NOT NULL;

-- Существующие БД: CREATE TABLE IF NOT EXISTS выше не добавляет колонки в уже созданную таблицу,
-- поэтому колонку дописываем явно (идемпотентно).
ALTER TABLE keys ADD COLUMN IF NOT EXISTS payment_id TEXT;

-- Один ключ на один платёж: защита от двойного создания ключа при гонке
-- вебхука и поллинга (см. db/migrations/20261011_payment_claim_and_key_payment_id.sql).
CREATE UNIQUE INDEX IF NOT EXISTS uq_keys_payment_id ON keys(payment_id)
    WHERE payment_id IS NOT NULL;

-- ============================================================================
-- 5a. User promo claims (one-time bonuses like +7 days for channel subscribe)
-- ============================================================================
CREATE TABLE IF NOT EXISTS user_promo_claims
(
    id SERIAL PRIMARY KEY,
    tg_id BIGINT NOT NULL REFERENCES users(tg_id) ON DELETE CASCADE,
    promo_id TEXT NOT NULL,
    claimed_at TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE (tg_id, promo_id)
);

CREATE INDEX IF NOT EXISTS idx_user_promo_claims_tg_id ON user_promo_claims(tg_id);

-- ============================================================================
-- 5c. Admin audit log — журнал деструктивных admin-операций
-- ============================================================================
-- См. миграцию 019. Сбой логирования не должен рвать операцию.
CREATE TABLE IF NOT EXISTS admin_audit_log
(
    id SERIAL PRIMARY KEY,
    admin_tg_id BIGINT,
    action TEXT NOT NULL,
    target TEXT,
    occurred_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_admin_audit_log_occurred_at
    ON admin_audit_log(occurred_at);
CREATE INDEX IF NOT EXISTS idx_admin_audit_log_action
    ON admin_audit_log(action);

-- ============================================================================
-- 5c2. Web login tokens — вход в веб-кабинет с подтверждением в боте
-- ============================================================================
-- См. миграцию db/migrations/20261015_web_login_tokens.sql.
CREATE TABLE IF NOT EXISTS web_login_tokens
(
    token_hash   TEXT PRIMARY KEY,
    poll_hash    TEXT NOT NULL UNIQUE,
    landing_uid  TEXT,
    status       TEXT NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending', 'confirmed', 'used')),
    tg_id        BIGINT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at   TIMESTAMPTZ NOT NULL,
    confirmed_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_web_login_tokens_expires_at
    ON web_login_tokens(expires_at);

-- ============================================================================
-- 5d. API clients — внешние потребители публичного REST API (Этап 4)
-- ============================================================================
-- См. миграцию 020. Хранится только hash ключа, не сырой ключ.
CREATE TABLE IF NOT EXISTS api_clients
(
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    key_prefix TEXT NOT NULL,
    key_hash TEXT NOT NULL UNIQUE,
    scopes TEXT[] NOT NULL DEFAULT '{}',
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    last_used_at TIMESTAMPTZ,
    revoked_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_api_clients_key_hash ON api_clients(key_hash);

-- Bind an api_clients key to a single origin domain (publish-all-endpoints
-- effort): NULL means unrestricted (existing keys, server-to-server use).
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'api_clients' AND column_name = 'allowed_domain'
    ) THEN
        ALTER TABLE api_clients ADD COLUMN allowed_domain TEXT;
    END IF;
END $$;

-- Ensure total_gb default matches model default (migration 008)
DO $$
BEGIN
    ALTER TABLE keys ALTER COLUMN total_gb SET DEFAULT 10.0;
EXCEPTION
    WHEN undefined_column THEN
        RAISE NOTICE 'Column keys.total_gb does not exist yet';
END $$;

-- Ensure unique constraint on email exists (migration 008)
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'uq_keys_email' AND conrelid = 'keys'::regclass
    ) THEN
        ALTER TABLE keys ADD CONSTRAINT uq_keys_email UNIQUE (email);
    END IF;
END $$;

-- ============================================================================
-- 6. Referral tables (depend on users)
-- ============================================================================

CREATE TABLE IF NOT EXISTS referrals (
    referral_id SERIAL PRIMARY KEY,
    referrer_id BIGINT NOT NULL,
    token TEXT NOT NULL UNIQUE,
    discount_percent REAL NOT NULL DEFAULT 15.0,
    max_usages INTEGER,
    current_usages INTEGER DEFAULT 0,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    is_active BOOLEAN DEFAULT TRUE
);

CREATE TABLE IF NOT EXISTS referral_links
(
    id SERIAL PRIMARY KEY,
    referrer_tg_id BIGINT NOT NULL,
    token TEXT NOT NULL UNIQUE,
    created_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS referral_redemptions
(
    id SERIAL PRIMARY KEY,
    referral_link_id INTEGER NOT NULL,
    referred_tg_id BIGINT NOT NULL UNIQUE,
    redeemed_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS referral_rewards
(
    id SERIAL PRIMARY KEY,
    referrer_tg_id BIGINT NOT NULL,
    reward_type TEXT NOT NULL,
    reward_value DECIMAL(10,2) NOT NULL,
    awarded_at TIMESTAMPTZ DEFAULT NOW(),
    is_claimed BOOLEAN DEFAULT FALSE
);

-- ============================================================================
-- 7. Notifications
-- ============================================================================

CREATE TABLE IF NOT EXISTS notifications
(
    tg_id BIGINT NOT NULL,
    notification_type TEXT NOT NULL,
    last_notification_time TIMESTAMP NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tg_id, notification_type)
);

-- ============================================================================
-- 8. Gift links (depends on users)
-- ============================================================================

CREATE TABLE IF NOT EXISTS gift_links
(
    id              SERIAL PRIMARY KEY NOT NULL,
    sender_tg_id    INTEGER NOT NULL,
    tariff_id       INTEGER NOT NULL,
    token           TEXT NOT NULL,
    created_at      TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
    recipient_tg_id BIGINT,
    email           TEXT,
    used_at         TIMESTAMP WITH TIME ZONE
);

-- ============================================================================
-- 9. Stocks (per-user discount format; migration 008)
-- ============================================================================

-- Per-user stocks table (new format).
-- If an old global-promo stocks table exists, leave it for migrations to handle.
CREATE TABLE IF NOT EXISTS stocks
(
    tg_id       BIGINT PRIMARY KEY,
    stock_type  TEXT NOT NULL CHECK (stock_type IN ('fix', 'percent')),
    value       DECIMAL(10,2) NOT NULL,
    is_active   BOOLEAN NOT NULL DEFAULT true,
    valid_until TIMESTAMPTZ,
    created_at  TIMESTAMPTZ DEFAULT NOW()
);

-- ============================================================================
-- 10. Indexes
-- ============================================================================

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'stocks' AND column_name = 'valid_until'
    ) THEN
        CREATE INDEX IF NOT EXISTS idx_stocks_active ON stocks(is_active, valid_until);
    END IF;
END $$;
CREATE INDEX IF NOT EXISTS idx_referrals_token ON referrals(token);
CREATE INDEX IF NOT EXISTS idx_referrals_active ON referrals(is_active) WHERE is_active = true;
CREATE INDEX IF NOT EXISTS idx_referral_links_token ON referral_links(token);
CREATE INDEX IF NOT EXISTS idx_referral_links_referrer ON referral_links(referrer_tg_id);
CREATE INDEX IF NOT EXISTS idx_referral_redemptions_link ON referral_redemptions(referral_link_id);
CREATE INDEX IF NOT EXISTS idx_referral_rewards_referrer ON referral_rewards(referrer_tg_id);

-- ============================================================================
-- 10a. Approved inbounds — утверждённый набор inbound'ов панели 3x-UI
-- ============================================================================
-- См. миграцию db/migrations/20261104_approved_inbounds.sql.
-- Набор наполняется через админские эндпоинты (/admin/inbounds/{id}/approve).
CREATE TABLE IF NOT EXISTS approved_inbounds
(
    inbound_id       INTEGER     PRIMARY KEY,
    sort_order       INTEGER     NOT NULL DEFAULT 0,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by_tg_id BIGINT
);

CREATE INDEX IF NOT EXISTS idx_approved_inbounds_order
    ON approved_inbounds (sort_order, inbound_id);

-- ============================================================================
-- 10b. Финансы ЮKassa — комиссия, зачисление и возвраты
-- ============================================================================
-- См. миграцию db/migrations/20261112_payment_financials.sql.
-- Заполняется синхронизацией services/finance/sync.py (GET /v3/payments, /v3/refunds).
CREATE TABLE IF NOT EXISTS payment_financials
(
    payment_id       TEXT         PRIMARY KEY,
    income_amount    NUMERIC(12, 2),
    fee              NUMERIC(12, 2),
    refunded_amount  NUMERIC(12, 2) NOT NULL DEFAULT 0,
    payment_method   TEXT,
    captured_at      TIMESTAMPTZ,
    synced_at        TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS refunds
(
    id                  TEXT           PRIMARY KEY,
    payment_id          TEXT           NOT NULL,
    status              TEXT           NOT NULL,
    amount              NUMERIC(12, 2) NOT NULL,
    created_at          TIMESTAMPTZ    NOT NULL,
    cancellation_reason TEXT,
    synced_at           TIMESTAMPTZ    NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_refunds_payment_id ON refunds (payment_id);
CREATE INDEX IF NOT EXISTS idx_refunds_succeeded_created
    ON refunds (created_at) WHERE status = 'succeeded';
CREATE INDEX IF NOT EXISTS idx_refunds_pending_synced
    ON refunds (synced_at, created_at) WHERE status = 'pending';

CREATE INDEX IF NOT EXISTS idx_payments_paid_at
    ON payments ((COALESCE(succeeded_at, created_at))) WHERE status = 'succeeded';
CREATE INDEX IF NOT EXISTS idx_payments_paid_at_tg
    ON payments ((COALESCE(succeeded_at, created_at)), tg_id) WHERE status = 'succeeded';

-- ============================================================================
-- 11. Self-healing: убрать ВСЕ внешние ключи (single-panel / loose schema mode)
-- Текущая рабочая БД не содержит FK; init-скрипт тоже их не объявляет выше.
-- Этот блок гарантированно удаляет любые FK, оставшиеся от старой «строгой»
-- схемы (например, при повторном ручном запуске поверх БД со старыми FK).
-- ============================================================================
DO $$
DECLARE
    r RECORD;
BEGIN
    FOR r IN
        SELECT n.nspname AS schema_name, c.relname AS table_name, con.conname AS constraint_name
        FROM pg_constraint con
        JOIN pg_class c ON c.oid = con.conrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE con.contype = 'f'
          AND n.nspname = 'public'
    LOOP
        EXECUTE format('ALTER TABLE %I.%I DROP CONSTRAINT %I',
                       r.schema_name, r.table_name, r.constraint_name);
    END LOOP;
END $$;
