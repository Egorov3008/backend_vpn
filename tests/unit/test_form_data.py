"""FormConnectionData: в ключ идут только inbound'ы, реально существующие в панели.

Утверждённый inbound, удалённый из панели, не должен попадать в ключ — панель
отклонит ``add_client``. Сырой approved допустим только как резерв, когда панель
недоступна и не может ответить «таких inbound'ов нет».
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from services.core.connect_module.repositories.form_data import FormConnectionData


def _form(approved_ids, *, panel_inbounds=(), panel_error=False, with_session=True):
    cache = MagicMock()
    cache.approved_inbounds.all = AsyncMock(
        return_value=[
            SimpleNamespace(inbound_id=i, sort_order=n)
            for n, i in enumerate(approved_ids)
        ]
    )
    form = FormConnectionData(cache=cache, model_data=MagicMock())
    if not with_session:
        return form
    xui = MagicMock()
    if panel_error:
        xui.get_inbounds = AsyncMock(side_effect=RuntimeError("panel is down"))
    else:
        xui.get_inbounds = AsyncMock(
            return_value=[{"id": i} for i in panel_inbounds]
        )
    form.set_xui_session(xui)
    return form


async def test_keeps_only_approved_inbounds_present_on_panel():
    form = _form([11, 77], panel_inbounds=[11, 12])

    assert await form._get_inbound_ids(1, 1) == [11]


async def test_panel_without_approved_inbounds_yields_empty_set():
    """Панель ответила — подставлять сырой approved нельзя: add_client упадёт."""
    form = _form([11, 77], panel_inbounds=[12])

    assert await form._get_inbound_ids(1, 1) == []


async def test_panel_failure_falls_back_to_approved_set():
    form = _form([11, 77], panel_error=True)

    assert await form._get_inbound_ids(1, 1) == [11, 77]


async def test_no_panel_session_falls_back_to_approved_set():
    form = _form([11, 77], with_session=False)

    assert await form._get_inbound_ids(1, 1) == [11, 77]


def _server():
    return SimpleNamespace(
        api_url="http://panel",
        login="user",
        password="secret",
        subscription_url="https://sub.example",
    )


async def test_data_returns_none_when_panel_has_no_approved_inbounds():
    form = _form([11, 77], panel_inbounds=[12])
    form.server_data.get_data = AsyncMock(return_value=_server())

    assert await form.data(user_id=1, server_id=1) is None


async def test_data_returns_none_when_panel_is_unreachable_and_nothing_is_approved():
    """Ни утверждённых inbound'ов, ни панели: пользователь получает ошибку,
    а не ключ с несуществующим inbound'ом."""
    form = _form([], panel_error=True)
    form.server_data.get_data = AsyncMock(return_value=_server())

    assert await form.data(user_id=1, server_id=1) is None
