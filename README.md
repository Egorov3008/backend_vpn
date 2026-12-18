# VPN Platform — Backend

FastAPI backend: source of truth for VPN business logic (keys, payments, 3x-UI, YooKassa).
Extracted from the `platform/` monorepo; see [CLAUDE.md](CLAUDE.md) for architecture,
the standalone-deployment note (networking/DB/`shared/`/secrets), and API details.

## Quick start (dev)

```bash
cp .env.example .env.dev   # fill in values
docker compose -f docker-compose.dev.yml up -d --build
```

## Quick start (prod)

```bash
cp .env.example .env       # fill in values; BOT_SECRET_KEY/ADMIN_API_KEY must match platform/.env
docker compose up -d --build
```

The stack is self-contained: `postgres` (its own volume `backend_postgres_data`)
and `backend` share the internal `backend_net` network. No external networks and
no dependency on `platform/`. A fresh volume is initialized from
`db/schema_fixed.sql`; migrating existing data from the old platform Postgres is
a separate step (see CLAUDE.md).

## Tests / Lint

```bash
make test
make lint
```

## Production deployment (с 2026-12-18 — сервер tds-pro)

Прод-инстанс живёт на **tds-pro** (`tds-pro.space`, IP `178.236.240.33`, SSH-алиас
`tds-pro`, порт 65322), каталог `/opt/backend_vpn`. До 18.12.2026 стек работал на
старом сервере `2.26.23.88` — он остановлен и держится как резерв для отката
(контейнеры `backend`/`landing-pilot-nginx` остановлены, postgres-контейнер с
последним дампом оставлен).

### Состав стека

| Контейнер | Что делает |
|---|---|
| `backend` | FastAPI (uvicorn :8000), вся бизнес-логика: ключи, платежи, 3x-UI, YooKassa, планировщик (кэш-синк, панель-синк, уведомления — каждый час) |
| `backend-postgres` | PostgreSQL 16, том `backend_postgres_data`, порт наружу не публикуется — единственная точка доступа к БД |

### Сети Docker (фиксированные имена, создаются compose-файлом)

- `backend_net` — backend + postgres (к БД больше никто не допущен);
- `backend_api` — сюда ходят API-клиенты того же хоста (platform-web, vpn-miniapp) по имени `backend:8000`;
- `platform_default` — внешняя сеть edge-nginx (landing-pilot): через неё трафик сайта попадает в backend.

### Как трафик доходит до backend

Единственная публичная точка входа — **edge-nginx** проекта `landing-pilot`
(`/opt/landing-pilot` на tds-pro), который слушает 80/443/8443 и проксирует:

- `/api/v1/landing/*`, `/api/v1/mobile/*`, `/api/v1/public/*`, `/api/v1/miniapp/*` → backend (инжектит `X-Bot-Secret` для landing; public/mobile идут как есть — public требует Bearer `api_clients`, mobile — `X-App-Secret`);
- `/api/v1/web/*` → platform-web (свой session-механизм, секреты вырезает сам);
- **`/api/v1/*` (всё остальное: keys, payments, users, tariffs, auth)** → backend, но только при корректном `X-Bot-Secret` **от самого клиента** (nginx не инжектит, только сравнивает). Так ходит бот, оставшийся на старом сервере;
- `/api/v1/payments/webhook` → backend (без секрета; IP-allowlist YooKassa на бэкенде), также на отдельном порту 8443.

### Особенности окружения tds-pro

- **3x-UI панель** живёт на том же сервере (`https://tds-pro.space:11283/...`) —
  backend ходит к ней наружу по HTTPS, синхронизация ~4.6 s, ошибок нет.
- **Telegram с tds-pro напрямую недоступен** (блок на уровне сети датацентра).
  Для исходящих вызовов Telegram (уведомления админу об оплатах, воронки
  истечения ключей) поднят туннель: на старом сервере крутится контейнер
  `tg-proxy` (tinyproxy, 127.0.0.1:18080), на tds-pro — systemd-юнит
  `tg-tunnel.service` (`ssh -N -L 172.18.0.1:18080:127.0.0.1:18080 -L
  172.19.0.1:18080:... admin@2.26.23.88`). Backend использует переменные
  `HTTPS_PROXY=http://172.18.0.1:18080`, `HTTP_PROXY=...`,
  `NO_PROXY=localhost,127.0.0.1,postgres,backend,tds-pro.space,178.236.240.33`
  (заданы в docker-compose.yml, секция `environment`). В ufw разрешён вход на
  18080 только из `172.16.0.0/12`.
- У контейнера backend отключён IPv6 (`sysctls: net.ipv6.conf.all.disable_ipv6=1`),
  иначе исходящие зависают на IPv6-адресах.

### Сертификаты и домены

- Основной домен с 2026-12-18: **`tds-pro.space`** (+ `www.`, `cab.`, `mini.`,
  `api.`, `pay.`) → 178.236.240.33. Серт Let's Encrypt на 6 имён через
  acme.sh (webroot `/opt/landing-pilot/acme`), автообновление настроено
  (`Le_RenewHook` перезагружает nginx). Старый `tolko-dlya-svoih.ru`
  выведен из эксплуатации и не обслуживается.

### Обновление кода на проде

```bash
# на рабочей машине (старый сервер 2.26.23.88)
tar czf /tmp/b.tgz -C /home/admin backend_vpn --exclude='backend_vpn/.git' ...
scp /tmp/b.tgz tds-pro:/tmp/ && ssh tds-pro 'tar xzf /tmp/b.tgz -C /opt'
ssh tds-pro 'cd /opt/backend_vpn && docker compose up -d --build backend'
```

Здоровье: `docker ps` (оба контейнера healthy), `curl -s http://localhost:8000/health`
внутри контейнера → `{"status":"ok"}`. Вебхук-пробник ЮKassa:
`curl https://pay.tds-pro.space:8443/api/v1/payments/webhook` → `{"ok":true}`.

### Внешний API (публичные токены)

`/api/v1/public/*` — per-client Bearer-ключи (таблица `api_clients`, scopes
`tariffs:read`, `keys:write`, ...). Выпуск/ротация — только через админ-роуты
(`POST /admin/api-clients`, нужен `X-API-Key: ADMIN_API_KEY` + `X-Admin-Tg-Id`),
которые снаружи недоступны (edge их не отдаёт, админка живёт на
`admin.tds-pro.space`). История: на старом сервере публичные `/api/v1/public/`
проксировал edge того же landing-pilot — схема перенесена без изменений.
