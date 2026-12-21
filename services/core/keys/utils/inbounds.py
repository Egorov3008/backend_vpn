"""Inbound-set helpers for key creation/renewal.

The approved inbound set lives in the ``approved_inbounds`` table and is
mirrored into ``CacheService.approved_inbounds``. Keys are created with
those inbounds; the set of an existing client is changed by admin
operations (inbound sync, bulk renewal, change of date or tariff) or by a
landing-key upgrade. The 3x-ui panel cuts access
on its own once its client's ``expiryTime`` passes, so nothing here toggles
inbounds by status.
"""
from typing import List, Optional


async def approved_inbound_ids(cache) -> list[int]:
    """Утверждённый набор inbound'ов из кеша таблицы ``approved_inbounds``.

    Порядок задаёт ``sort_order`` (первый inbound — primary для ``keys.inbound_id``).
    Пустой список означает, что ни один inbound ещё не утверждён (или кеш не
    загрузился): создавать ключ в таком состоянии нельзя, вызывающий код
    обязан обработать пустой набор.
    """
    rows = await cache.approved_inbounds.all()
    ordered = sorted(
        rows,
        key=lambda r: (
            int(getattr(r, "sort_order", 0) or 0),
            int(r.inbound_id),
        ),
    )
    seen = set()
    out = []
    for row in ordered:
        ib_id = int(row.inbound_id)
        if ib_id not in seen:
            seen.add(ib_id)
            out.append(ib_id)
    return out


async def panel_present_inbound_ids(xui, cache) -> Optional[List[int]]:
    """Утверждённый набор, оставленный только по inbound'ам, которые есть в панели.

    ``None`` — панель недоступна: ``get_inbounds(strict=True)`` пробросил ошибку.
    Без ``strict`` ошибка панели превращается в пустой список, и «панель лежит»
    не отличить от «inbound'ов нет». Пустой список — панель ответила, но ни
    одного утверждённого inbound'а в ней нет; подставлять сырой approved в этом
    случае нельзя, ``add_client``/``attach`` отвергнет отсутствующий inbound.

    Утверждённый inbound, удалённый из панели, остаётся утверждённым (виден в
    ``missing_approved_ids``) и отзывается админом; в наборы клиентов он не идёт.
    """
    approved = await approved_inbound_ids(cache)
    try:
        raw = await xui.get_inbounds(strict=True)
    except Exception:
        return None
    present: set[int] = set()
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        ib_id = item.get("id")
        if ib_id is None:
            continue
        try:
            present.add(int(ib_id))
        except (TypeError, ValueError):
            continue
    return [i for i in approved if i in present]
