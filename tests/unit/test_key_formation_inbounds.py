"""Формирование ключа не должно проходить с пустым набором inbound'ов."""
from unittest.mock import AsyncMock, MagicMock

from services.core.keys.utils.formtion import FormationKey


def _deps(server_inbound_ids=None):
    cache = MagicMock()
    cache.keys.all = AsyncMock(return_value=[])

    connected_data = MagicMock()
    connected_data.data = AsyncMock(
        return_value={
            "subscription_url": "https://sub.example",
            "inbound_ids": list(server_inbound_ids or []),
        }
    )
    expiry = MagicMock()
    expiry.key_duration_new_key = MagicMock(return_value=1_800_000_000_000)
    return FormationKey(cache=cache, connected_data=connected_data, expiry=expiry), cache


def _tariff(amount: float) -> MagicMock:
    return MagicMock(
        id=7,
        amount=amount,
        period=30,
        limit_ip=1,
        name_tariff="Стандарт",
    )


async def test_without_inbound_ids_returns_none():
    """FormConnectionData не нашёл ни одного inbound'а — ключ не создаём."""
    formation, _ = _deps()

    key = await formation.form_new_key(tg_id=1, tariff=_tariff(199.0), server_id=1)

    assert key is None


async def test_uses_panel_filtered_list_not_raw_approved_set():
    """В ключ идёт набор, уже отфильтрованный по панели, а не сырой approved.

    Approved inbound, которого больше нет в панели, не должен попасть в ключ:
    add_client на нём провалится.
    """
    formation, _ = _deps(server_inbound_ids=[11])

    key = await formation.form_new_key(tg_id=1, tariff=_tariff(199.0), server_id=1)

    assert key is not None
    assert key.inbound_ids == [11]
    assert key.inbound_id == 11


