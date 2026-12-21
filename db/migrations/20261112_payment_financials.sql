-- Миграция (идемпотентная): финансовые поля ЮKassa для отчётов.
--
-- Зачем:
--   * В payments нет комиссии ЮKassa, чистой суммы зачисления и возвратов —
--     вебхук обрабатывает только payment.succeeded.
--   * payment_financials — 1:1 с платежом, заполняется фоновой синхронизацией
--     (services/finance/sync.py) из GET /v3/payments: income_amount, fee,
--     refunded_amount, payment_method, captured_at.
--   * refunds — по строке на возврат ЮKassa (на платёж их может быть несколько),
--     из GET /v3/refunds.
--   * Отдельные таблицы, а не колонки payments: объектная модель платежа и кеш
--     не должны знать о финансовом слое.
--
-- Применять вручную до выката нового кода:
--   docker exec -i <postgres-container> psql -U <DB_USER> -d <DB_NAME> -v ON_ERROR_STOP=1 \
--     < db/migrations/20261112_payment_financials.sql
-- Безопасна к повторному запуску.

BEGIN;

CREATE TABLE IF NOT EXISTS payment_financials
(
    payment_id       TEXT         PRIMARY KEY,
    -- income_amount из ЮKassa: сумма за вычетом комиссии и НДС с комиссии.
    income_amount    NUMERIC(12, 2),
    -- amount - income_amount.
    fee              NUMERIC(12, 2),
    refunded_amount  NUMERIC(12, 2) NOT NULL DEFAULT 0,
    -- bank_card, sbp, ...
    payment_method   TEXT,
    captured_at      TIMESTAMPTZ,
    synced_at        TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS refunds
(
    id                  TEXT           PRIMARY KEY,
    payment_id          TEXT           NOT NULL,
    -- pending | succeeded | canceled
    status              TEXT           NOT NULL,
    amount              NUMERIC(12, 2) NOT NULL,
    created_at          TIMESTAMPTZ    NOT NULL,
    cancellation_reason TEXT,
    synced_at           TIMESTAMPTZ    NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_refunds_payment_id ON refunds (payment_id);
CREATE INDEX IF NOT EXISTS idx_refunds_succeeded_created
    ON refunds (created_at) WHERE status = 'succeeded';
-- Очередь перечитывания pending-возвратов (services/finance/sync.py).
CREATE INDEX IF NOT EXISTS idx_refunds_pending_synced
    ON refunds (synced_at, created_at) WHERE status = 'pending';

-- Индексы под окна отчётов: сейчас по payments индекса на момент оплаты нет.
CREATE INDEX IF NOT EXISTS idx_payments_paid_at
    ON payments ((COALESCE(succeeded_at, created_at))) WHERE status = 'succeeded';
CREATE INDEX IF NOT EXISTS idx_payments_paid_at_tg
    ON payments ((COALESCE(succeeded_at, created_at)), tg_id) WHERE status = 'succeeded';

COMMIT;
