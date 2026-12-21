-- Миграция (идемпотентная): админский список утверждённых inbound'ов панели.
--
-- Источник истины — эта таблица (+ кеш CacheService.approved_inbounds).
-- Набор наполняется через админские эндпоинты (/admin/inbounds/{id}/approve).
-- ВНИМАНИЕ: на чистой БД таблица создаётся пустой, env-сида больше нет. Пока
-- не утверждён хотя бы один inbound, создание ключей (триал, платёж, лендинг)
-- недоступно — утвердите inbound'ы сразу после миграции.
--
-- Применять на БД вручную до выката нового кода:
--   docker exec -i <postgres-container> psql -U <DB_USER> -d <DB_NAME> -v ON_ERROR_STOP=1 \
--     < db/migrations/20261104_approved_inbounds.sql
--
-- Порядок выката: миграция → деплой нового кода → approve до переключения
-- трафика. Эндпоинт approve есть только в новом коде, поэтому на рабочей БД
-- набор можно засеять сразу в этой же миграции (раскомментировать и подставить
-- реальные id):
--   INSERT INTO approved_inbounds (inbound_id, sort_order)
--   VALUES (2, 0), (3, 1), (4, 2)
--   ON CONFLICT (inbound_id) DO NOTHING;
-- Иначе между деплоем и первым approve создание ключей недоступно: платежи
-- остаются pending (спасает scripts/sweep_pending_payments.py), триал/лендинг
-- отвечают ошибкой.
--
-- Безопасна к повторному запуску: только создаёт новую таблицу и индекс.

BEGIN;

CREATE TABLE IF NOT EXISTS approved_inbounds
(
    inbound_id       INTEGER     PRIMARY KEY,
    sort_order       INTEGER     NOT NULL DEFAULT 0,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by_tg_id BIGINT
);

CREATE INDEX IF NOT EXISTS idx_approved_inbounds_order
    ON approved_inbounds (sort_order, inbound_id);

COMMIT;
