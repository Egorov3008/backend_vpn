from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from services.core.keys.utils.landing_upgrade import upgrade_landing_key

# Утверждённый набор, который тест кладёт в кеш.
APPROVED_INBOUND_IDS = [11, 12]
APPROVED_ROWS = [
    SimpleNamespace(inbound_id=i, sort_order=n)
    for n, i in enumerate(APPROVED_INBOUND_IDS)
]
PANEL_INBOUNDS = [{"id": i} for i in APPROVED_INBOUND_IDS]


def _key(expiry_time=1000, converted_tg_id=None, tg_id=-1):
    k = MagicMock()
    k.email = "a@b.c"
    k.key = "https://sub.example/a@b.c"
    k.expiry_time = expiry_time
    k.converted_tg_id = converted_tg_id
    k.tg_id = tg_id
    k.inbound_ids = [7]
    k.client_id = "c1"
    k.limit_ip = 1
    return k


def _tariff():
    return MagicMock(id=10, period=7, amount=0.0, name_tariff="trial", limit_ip=1)


@pytest.mark.asyncio
async def test_upgrade_success_updates_key_and_persists():
    key = _key(converted_tg_id=42, tg_id=-1)
    xui = MagicMock()
    xui.get_inbounds = AsyncMock(return_value=PANEL_INBOUNDS)
    xui.set_inbounds = AsyncMock(return_value=True)
    xui.extend_client_key = AsyncMock(return_value=True)

    model_data = MagicMock()
    model_data.keys.update = AsyncMock()
    cache = MagicMock()
    cache.keys.set = AsyncMock()
    cache.approved_inbounds.all = AsyncMock(return_value=APPROVED_ROWS)
    pool = MagicMock()
    tariff = _tariff()

    result = await upgrade_landing_key(
        xui_session=xui,
        model_data=model_data,
        cache=cache,
        pool=pool,
        key=key,
        tariff=tariff,
        new_expiry=8000,
        transfer_tg=True,
    )

    assert result is key
    xui.set_inbounds.assert_awaited_once_with(
        key.email, APPROVED_INBOUND_IDS, verify=True
    )
    xui.extend_client_key.assert_awaited_once()
    assert key.expiry_time == 8000
    assert key.tariff_id == tariff.id
    assert key.name_tariff == tariff.name_tariff
    assert key.period == tariff.period
    assert key.amount == tariff.amount
    assert key.limit_ip == tariff.limit_ip
    assert key.notified_24h is False
    assert key.notified_10h is False
    assert key.notified_expired_grace is False
    # transfer_tg=True and converted_tg_id is truthy → tg_id transferred
    assert key.tg_id == 42
    model_data.keys.update.assert_awaited_once_with(pool, key, search_data={"email": key.email})
    cache.keys.set.assert_awaited_once()


@pytest.mark.asyncio
async def test_upgrade_no_transfer_tg_keeps_original_tg_id():
    key = _key(converted_tg_id=42, tg_id=-1)
    xui = MagicMock()
    xui.get_inbounds = AsyncMock(return_value=PANEL_INBOUNDS)
    xui.set_inbounds = AsyncMock(return_value=True)
    xui.extend_client_key = AsyncMock(return_value=True)

    model_data = MagicMock()
    model_data.keys.update = AsyncMock()
    cache = MagicMock()
    cache.keys.set = AsyncMock()
    cache.approved_inbounds.all = AsyncMock(return_value=APPROVED_ROWS)

    result = await upgrade_landing_key(
        xui_session=xui,
        model_data=model_data,
        cache=cache,
        pool=MagicMock(),
        key=key,
        tariff=_tariff(),
        new_expiry=8000,
        transfer_tg=False,
    )

    assert result is key
    assert key.tg_id == -1


@pytest.mark.asyncio
async def test_upgrade_skips_approved_inbound_missing_on_panel():
    """Удалённый из панели утверждённый inbound не должен ломать апгрейд."""
    key = _key(converted_tg_id=42, tg_id=-1)
    xui = MagicMock()
    xui.get_inbounds = AsyncMock(return_value=[{"id": 11}])
    xui.set_inbounds = AsyncMock(return_value=True)
    xui.extend_client_key = AsyncMock(return_value=True)

    model_data = MagicMock()
    model_data.keys.update = AsyncMock()
    cache = MagicMock()
    cache.keys.set = AsyncMock()
    cache.approved_inbounds.all = AsyncMock(
        return_value=[
            SimpleNamespace(inbound_id=11, sort_order=0),
            SimpleNamespace(inbound_id=77, sort_order=1),
        ]
    )

    result = await upgrade_landing_key(
        xui_session=xui,
        model_data=model_data,
        cache=cache,
        pool=MagicMock(),
        key=key,
        tariff=_tariff(),
        new_expiry=8000,
        transfer_tg=True,
    )

    assert result is key
    xui.set_inbounds.assert_awaited_once_with(key.email, [11], verify=True)


@pytest.mark.asyncio
async def test_upgrade_uses_approved_set_when_panel_is_down():
    """Панель недоступна — берём утверждённый набор (set_inbounds всё равно
    вернёт False, пока панель лежит)."""
    key = _key(converted_tg_id=42, tg_id=-1)
    xui = MagicMock()
    xui.get_inbounds = AsyncMock(side_effect=RuntimeError("panel is down"))
    xui.set_inbounds = AsyncMock(return_value=True)
    xui.extend_client_key = AsyncMock(return_value=True)

    model_data = MagicMock()
    model_data.keys.update = AsyncMock()
    cache = MagicMock()
    cache.keys.set = AsyncMock()
    cache.approved_inbounds.all = AsyncMock(return_value=APPROVED_ROWS)

    result = await upgrade_landing_key(
        xui_session=xui,
        model_data=model_data,
        cache=cache,
        pool=MagicMock(),
        key=key,
        tariff=_tariff(),
        new_expiry=8000,
        transfer_tg=True,
    )

    assert result is key
    xui.set_inbounds.assert_awaited_once_with(
        key.email, APPROVED_INBOUND_IDS, verify=True
    )


@pytest.mark.asyncio
async def test_upgrade_without_approved_inbounds_returns_none_without_set_inbounds():
    """Пустой утверждённый набор: набор клиента не трогаем (иначе detach всех
    inbound'ов). Панель при этом читается, а set_inbounds/БД — нет."""
    key = _key(expiry_time=1000, converted_tg_id=42)
    xui = MagicMock()
    xui.get_inbounds = AsyncMock(return_value=PANEL_INBOUNDS)
    xui.set_inbounds = AsyncMock(return_value=True)
    xui.extend_client_key = AsyncMock(return_value=True)

    model_data = MagicMock()
    model_data.keys.update = AsyncMock()
    cache = MagicMock()
    cache.keys.set = AsyncMock()
    cache.approved_inbounds.all = AsyncMock(return_value=[])

    result = await upgrade_landing_key(
        xui_session=xui,
        model_data=model_data,
        cache=cache,
        pool=MagicMock(),
        key=key,
        tariff=_tariff(),
        new_expiry=8000,
        transfer_tg=True,
    )

    assert result is None
    xui.set_inbounds.assert_not_awaited()
    xui.extend_client_key.assert_not_awaited()
    model_data.keys.update.assert_not_awaited()
    cache.keys.set.assert_not_awaited()
    assert key.expiry_time == 1000


@pytest.mark.asyncio
async def test_upgrade_set_inbounds_failure_returns_none_and_preserves_expiry():
    key = _key(expiry_time=1000, converted_tg_id=42)
    xui = MagicMock()
    xui.get_inbounds = AsyncMock(return_value=PANEL_INBOUNDS)
    xui.set_inbounds = AsyncMock(return_value=False)
    xui.extend_client_key = AsyncMock(return_value=True)

    model_data = MagicMock()
    model_data.keys.update = AsyncMock()
    cache = MagicMock()
    cache.keys.set = AsyncMock()
    cache.approved_inbounds.all = AsyncMock(return_value=APPROVED_ROWS)

    result = await upgrade_landing_key(
        xui_session=xui,
        model_data=model_data,
        cache=cache,
        pool=MagicMock(),
        key=key,
        tariff=_tariff(),
        new_expiry=8000,
        transfer_tg=True,
    )

    assert result is None
    xui.extend_client_key.assert_not_awaited()
    model_data.keys.update.assert_not_awaited()
    cache.keys.set.assert_not_awaited()
    # expiry_time never touched since we failed before setting it
    assert key.expiry_time == 1000


@pytest.mark.asyncio
async def test_upgrade_extend_client_key_failure_restores_expiry():
    key = _key(expiry_time=1000, converted_tg_id=42)
    xui = MagicMock()
    xui.get_inbounds = AsyncMock(return_value=PANEL_INBOUNDS)
    xui.set_inbounds = AsyncMock(return_value=True)
    xui.extend_client_key = AsyncMock(return_value=False)

    model_data = MagicMock()
    model_data.keys.update = AsyncMock()
    cache = MagicMock()
    cache.keys.set = AsyncMock()
    cache.approved_inbounds.all = AsyncMock(return_value=APPROVED_ROWS)

    result = await upgrade_landing_key(
        xui_session=xui,
        model_data=model_data,
        cache=cache,
        pool=MagicMock(),
        key=key,
        tariff=_tariff(),
        new_expiry=8000,
        transfer_tg=True,
    )

    assert result is None
    # expiry_time restored to the pre-upgrade value on failure
    assert key.expiry_time == 1000
    model_data.keys.update.assert_not_awaited()
    cache.keys.set.assert_not_awaited()


@pytest.mark.asyncio
async def test_upgrade_no_converted_tg_id_does_not_transfer():
    key = _key(converted_tg_id=None, tg_id=-1)
    xui = MagicMock()
    xui.get_inbounds = AsyncMock(return_value=PANEL_INBOUNDS)
    xui.set_inbounds = AsyncMock(return_value=True)
    xui.extend_client_key = AsyncMock(return_value=True)

    model_data = MagicMock()
    model_data.keys.update = AsyncMock()
    cache = MagicMock()
    cache.keys.set = AsyncMock()
    cache.approved_inbounds.all = AsyncMock(return_value=APPROVED_ROWS)

    result = await upgrade_landing_key(
        xui_session=xui,
        model_data=model_data,
        cache=cache,
        pool=MagicMock(),
        key=key,
        tariff=_tariff(),
        new_expiry=8000,
        transfer_tg=True,
    )

    assert result is key
    assert key.tg_id == -1
