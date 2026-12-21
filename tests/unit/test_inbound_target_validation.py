"""Валидация target и границ approve/revoke для утверждённых inbound'ов."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from services.core.panel.approved import (
    ApprovedInboundsService,
    InboundNotOnPanel,
    InvalidSyncTarget,
    LastApprovedInbound,
    NoApprovedInbounds,
    reload_approved_inbounds,
)


class _ApprovedStore:
    """Минимальный in-memory namespace с API ``ModelCache.approved_inbounds``."""

    def __init__(self, approved_ids=()):
        self.items = {
            f"approved_inbound_{i}": SimpleNamespace(inbound_id=i, sort_order=n)
            for n, i in enumerate(approved_ids)
        }

    async def all(self):
        return list(self.items.values())

    async def keys(self):
        return list(self.items)

    async def set(self, key, value, ttl=None):
        self.items[key] = value

    async def delete(self, key):
        self.items.pop(key, None)


def _cache(approved_ids):
    return SimpleNamespace(approved_inbounds=_ApprovedStore(approved_ids))


def _xui(panel_ids):
    xui = MagicMock()
    xui.get_inbounds = AsyncMock(
        return_value=[{"id": i, "remark": f"ib{i}", "protocol": "vless", "enable": True} for i in panel_ids]
    )
    return xui


def _rows(approved_ids):
    return [
        SimpleNamespace(inbound_id=i, sort_order=n)
        for n, i in enumerate(approved_ids)
    ]


def _repo(rows=(), remove_ok=True):
    repo = MagicMock()
    repo.list_ordered = AsyncMock(return_value=list(rows))
    repo.get = AsyncMock(return_value=SimpleNamespace(inbound_id=11))
    repo.add = AsyncMock(return_value=(SimpleNamespace(inbound_id=11, sort_order=0), True))
    repo.remove_if_not_last = AsyncMock(return_value=remove_ok)
    return repo


def _service(approved_ids=(11, 12), panel_ids=(11, 12), **repo_kwargs):
    return ApprovedInboundsService(_repo(**repo_kwargs), _xui(panel_ids)), _cache(approved_ids)


@pytest.mark.asyncio
async def test_default_target_is_approved_list():
    service, cache = _service()
    assert await service.resolve_target(cache, None) == [11, 12]


@pytest.mark.asyncio
async def test_target_outside_approved_rejected():
    service, cache = _service()
    with pytest.raises(InvalidSyncTarget) as exc:
        await service.resolve_target(cache, [11, 99])
    assert exc.value.invalid_inbound_ids == [99]
    assert exc.value.approved_inbound_ids == [11, 12]


@pytest.mark.asyncio
async def test_target_absent_on_panel_rejected():
    service, cache = _service(panel_ids=(11,))
    with pytest.raises(InvalidSyncTarget) as exc:
        await service.resolve_target(cache, [11, 12])
    assert exc.value.invalid_inbound_ids == [12]


@pytest.mark.asyncio
async def test_empty_target_rejected():
    service, cache = _service()
    with pytest.raises(InvalidSyncTarget):
        await service.resolve_target(cache, [])


@pytest.mark.asyncio
async def test_no_approved_inbounds_rejected():
    service, cache = _service(approved_ids=())
    with pytest.raises(NoApprovedInbounds):
        await service.resolve_target(cache, None)


@pytest.mark.asyncio
async def test_target_deduplicated_in_order():
    service, cache = _service()
    assert await service.resolve_target(cache, [12, 11, 12]) == [12, 11]


@pytest.mark.asyncio
async def test_approve_rejects_inbound_absent_on_panel():
    service, cache = _service(panel_ids=(11, 12))
    with pytest.raises(InboundNotOnPanel):
        await service.approve(MagicMock(), cache, 42, admin_tg_id=1)
    service.repo.add.assert_not_awaited()


@pytest.mark.asyncio
async def test_approve_persists_and_reloads_cache():
    service, cache = _service(rows=_rows((11,)), approved_ids=())
    _, created = await service.approve(MagicMock(), cache, 11, admin_tg_id=7)
    assert created is True
    service.repo.add.assert_awaited_once()
    assert [r.inbound_id for r in await cache.approved_inbounds.all()] == [11]


@pytest.mark.asyncio
async def test_reload_removes_revoked_without_exposing_empty_set():
    """Перезагрузка не должна показывать читателям пустой набор: это отключило бы
    создание ключей на время между очисткой и заполнением."""
    class _SlowStore(_ApprovedStore):
        async def set(self, key, value, ttl=None):
            await asyncio.sleep(0)  # даём читателю заглянуть в хранилище
            await super().set(key, value, ttl)

    store = _SlowStore(approved_ids=(11, 13))
    cache = SimpleNamespace(approved_inbounds=store)
    repo = _repo(rows=_rows((11, 12)))
    seen_empty = []
    stop = asyncio.Event()

    async def reader():
        while not stop.is_set():
            if not await store.all():
                seen_empty.append(True)
            await asyncio.sleep(0)

    task = asyncio.create_task(reader())
    try:
        assert await reload_approved_inbounds(cache, repo, MagicMock()) == [11, 12]
    finally:
        stop.set()
        await task

    assert seen_empty == []
    # Отозванный 13 исчез, 12 добавился.
    assert sorted(r.inbound_id for r in await store.all()) == [11, 12]


@pytest.mark.asyncio
async def test_syncable_target_skips_approved_missing_on_panel():
    service, cache = _service(approved_ids=(11, 77), panel_ids=(11, 12))
    assert await service.syncable_target(cache) == [11]


@pytest.mark.asyncio
async def test_revoke_unknown_inbound_returns_false():
    service, cache = _service()
    service.repo.get = AsyncMock(return_value=None)
    assert await service.revoke(MagicMock(), cache, 11) is False


@pytest.mark.asyncio
async def test_revoke_last_inbound_rejected():
    service, cache = _service(remove_ok=False)
    with pytest.raises(LastApprovedInbound):
        await service.revoke(MagicMock(), cache, 11)


@pytest.mark.asyncio
async def test_list_panel_marks_approved_and_missing():
    service, cache = _service(approved_ids=(11, 77), panel_ids=(11, 12))
    result = await service.list_panel(cache)
    flags = {item["inbound_id"]: item["approved"] for item in result["inbounds"]}
    assert flags == {11: True, 12: False}
    assert result["approved_ids"] == [11, 77]
    assert result["missing_approved_ids"] == [77]
