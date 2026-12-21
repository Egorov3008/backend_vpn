"""Апгрейд лендинг-ключа (trial/paid) — переносит клиента на полный inbound-набор
и продлевает expiry_time напрямую в панели, без grace-отступа."""
from typing import Optional

from asyncpg import Pool

from client import XUISession
from logger import logger
from models import Key, Tariff
from services.cache.key_manager import CacheKeyManager
from services.cache.service import CacheService
from services.core.data.service import ServiceDataModel
from services.core.keys.utils.inbounds import (
    approved_inbound_ids,
    panel_present_inbound_ids,
)


async def upgrade_landing_key(
    xui_session: XUISession,
    model_data: ServiceDataModel,
    cache: CacheService,
    pool: Pool,
    key: Key,
    tariff: Tariff,
    new_expiry: int,
    transfer_tg: bool = True,
    payment_id: Optional[str] = None,
) -> Optional[Key]:
    """Апгрейд лендинг-ключа: baseline+overlay в панели, expiry_time = new_expiry.

    transfer_tg=True переносит владельца на key.converted_tg_id (обычный сценарий
    claim с лендинга — тот же клиент, что жил на псевдо-tg_id).
    payment_id — платёж, по которому выполнен апгрейд (платный путь). Записываем его
    в ключ, чтобы уникальный индекс keys.payment_id и предохранитель в creation_service
    покрывали и апгрейд, а не только новый ключ.
    """
    # В target — только inbound'ы, реально существующие в панели: утверждённый
    # inbound, удалённый из 3x-UI, заставил бы set_inbounds провалиться, и
    # платный claim с лендинга отвечал бы 500, пока админ не отзовёт строку.
    target_inbounds = await panel_present_inbound_ids(xui_session, cache)
    if target_inbounds is None:
        # Панель недоступна: взять набор неоткуда, кроме утверждённого списка
        # (set_inbounds всё равно не пройдёт, пока панель лежит).
        target_inbounds = await approved_inbound_ids(cache)
        logger.warning(
            "upgrade_landing_key: панель недоступна, берём утверждённый набор",
            extra={"email": key.email},
        )
    # Пустой target в set_inbounds отсоединил бы клиента от всех inbound'ов.
    if not target_inbounds:
        logger.error(
            "upgrade_landing_key: нет inbound'ов для переноса",
            extra={"email": key.email},
        )
        return None
    if not await xui_session.set_inbounds(
        key.email, target_inbounds, verify=True
    ):
        logger.error("upgrade_landing_key: set_inbounds провален", extra={"email": key.email})
        return None

    saved_expiry = key.expiry_time
    key.expiry_time = new_expiry
    if not await xui_session.extend_client_key(key):
        logger.error("upgrade_landing_key: extend_client_key провален", extra={"email": key.email})
        key.expiry_time = saved_expiry
        return None

    key.tariff_id = tariff.id
    key.name_tariff = tariff.name_tariff
    key.period = tariff.period
    key.amount = tariff.amount
    key.limit_ip = tariff.limit_ip or key.limit_ip
    key.notified_24h = False
    key.notified_10h = False
    key.notified_expired_grace = False
    if transfer_tg and key.converted_tg_id:
        key.tg_id = key.converted_tg_id
    if payment_id:
        key.payment_id = payment_id

    await model_data.keys.update(pool, key, search_data={"email": key.email})
    await cache.keys.set(CacheKeyManager.key(key.email), key)
    logger.info("upgrade_landing_key", extra={"email": key.email, "new_expiry": new_expiry})
    return key
