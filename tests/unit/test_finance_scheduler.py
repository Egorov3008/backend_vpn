"""Регистрация ежедневной синхронизации финансов в планировщике."""
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from background.scheduler import SyncScheduler, create_scheduler
from services.finance import sync as finance_sync_module


def _settings(**overrides):
    base = {
        "daily_payments_report_enabled": False,
        "finance_sync_enabled": True,
        "finance_sync_tz": "Europe/Moscow",
        "finance_sync_hour": 4,
        "finance_sync_lookback_days": 7,
        **overrides,
    }
    return MagicMock(**base)


def test_finance_sync_job_registered_at_configured_hour():
    with patch("config.settings", _settings(finance_sync_hour=5)):
        scheduler = create_scheduler(service_data=MagicMock(), pool=MagicMock())

    job = scheduler.get_job("finance_sync")
    assert job is not None
    fields = {f.name: str(f) for f in job.trigger.fields}
    assert fields["hour"] == "5"
    assert fields["minute"] == "30"


def test_finance_sync_job_absent_when_disabled():
    with patch("config.settings", _settings(finance_sync_enabled=False)):
        scheduler = create_scheduler(service_data=MagicMock(), pool=MagicMock())

    assert scheduler.get_job("finance_sync") is None


def test_finance_sync_job_absent_without_yookassa_credentials():
    settings = _settings(yookassa_shop_id="", yookassa_secret_key="")
    with patch("config.settings", settings):
        scheduler = create_scheduler(service_data=MagicMock(), pool=MagicMock())

    assert scheduler.get_job("finance_sync") is None


class _RecordingSyncService:
    """Подменяет FinanceSyncService и запоминает, запускали ли сам проход."""

    instances: list = []

    def __init__(self, pool, source=None):
        self.source = source or SimpleNamespace(configured=True)
        self.ran = False
        type(self).instances.append(self)

    async def run(self, *args, **kwargs):
        self.ran = True
        return {"payments": {"truncated": False}}


async def test_run_finance_sync_does_nothing_when_disabled(monkeypatch):
    _RecordingSyncService.instances = []
    monkeypatch.setattr(finance_sync_module, "FinanceSyncService", _RecordingSyncService)

    with patch("config.settings", _settings(finance_sync_enabled=False)):
        await SyncScheduler(service_data=MagicMock(), pool=MagicMock()).run_finance_sync()

    assert _RecordingSyncService.instances == []


async def test_run_finance_sync_skips_without_yookassa_credentials(monkeypatch):
    class _Unconfigured(_RecordingSyncService):
        def __init__(self, pool, source=None):
            super().__init__(pool, source=SimpleNamespace(configured=False))

    _RecordingSyncService.instances = []
    monkeypatch.setattr(finance_sync_module, "FinanceSyncService", _Unconfigured)

    with patch("config.settings", _settings()):
        await SyncScheduler(service_data=MagicMock(), pool=MagicMock()).run_finance_sync()

    # Сервис создан, но без кредов проход (и поход в ЮKassa) не запускается.
    assert len(_RecordingSyncService.instances) == 1
    assert _RecordingSyncService.instances[0].ran is False


class _RunRecordingService(_RecordingSyncService):
    """Запоминает окно, переданное в run(), и при желании падает."""

    error = None

    def __init__(self, pool, source=None):
        super().__init__(pool, source=source)
        self.window = None

    async def run(self, start, end, **kwargs):
        self.window = (start, end)
        if self.error:
            raise self.error
        return await super().run(start, end, **kwargs)


async def test_run_finance_sync_passes_configured_lookback_window(monkeypatch):
    _RecordingSyncService.instances = []
    monkeypatch.setattr(finance_sync_module, "FinanceSyncService", _RunRecordingService)

    with patch("config.settings", _settings(finance_sync_lookback_days=7)):
        before = datetime.now(ZoneInfo("Europe/Moscow"))
        await SyncScheduler(service_data=MagicMock(), pool=MagicMock()).run_finance_sync()
        after = datetime.now(ZoneInfo("Europe/Moscow"))

    service = _RecordingSyncService.instances[0]
    start, end = service.window
    assert end - start == timedelta(days=7)
    assert before <= end <= after
    assert str(start.tzinfo) == "Europe/Moscow"


async def test_run_finance_sync_does_not_raise_on_source_error(monkeypatch):
    class _FailingSync(_RunRecordingService):
        error = finance_sync_module.FinanceSourceError("ЮKassa недоступна")

    _RecordingSyncService.instances = []
    monkeypatch.setattr(finance_sync_module, "FinanceSyncService", _FailingSync)

    with patch("config.settings", _settings()):
        await SyncScheduler(service_data=MagicMock(), pool=MagicMock()).run_finance_sync()

    # Ошибка источника логируется, джоба завершается штатно.
    assert _RecordingSyncService.instances[0].window is not None
