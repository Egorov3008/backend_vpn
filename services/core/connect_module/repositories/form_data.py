from typing import Dict, Any, Optional, List

from config import settings
from logger import logger
from services.cache.service import CacheService
from services.core.data.service import ServiceDataModel
from services.core.keys.utils.inbounds import (
    approved_inbound_ids,
    panel_present_inbound_ids,
)


class FormConnectionData:
    """Класс получения данных для подключения к серверу"""

    def __init__(self, cache: CacheService, model_data: ServiceDataModel):
        self.cache = cache
        self.server_data = model_data.servers
        self._xui = None

    def set_xui_session(self, xui) -> None:
        """Устанавливает XUISession для получения inbounds из панели."""
        self._xui = xui

    async def _get_available_inbound_ids_from_panel(self) -> Optional[List[int]]:
        """Inbound'ы панели, пересечённые с утверждённым набором.

        ``None`` — набор определить нельзя (сессии панели нет или панель
        ответила ошибкой): вызывающий код решает, годен ли резервный источник.
        Пустой список — панель ответила, но ни одного утверждённого inbound'а в
        ней нет. Подставлять в этом случае сырой approved нельзя: ``add_client``
        отклонит отсутствующий inbound, и пользователь получит ошибку вместо
        ключа.
        """
        if not self._xui:
            logger.error(
                "XUISession не установлен для получения inbounds из панели",
                class_name=self.__class__.__name__,
                method="_get_available_inbound_ids_from_panel",
            )
            return None

        available = await panel_present_inbound_ids(self._xui, self.cache)
        if available is None:
            logger.error("Ошибка при получении inbounds из панели")
            return None

        logger.debug(
            "Доступные inbounds из панели",
            available_count=len(available),
        )
        return available

    async def _get_inbound_ids(self, user_id: int, server_id: int) -> List[int]:
        """Возвращает список inbound_ids для привязки клиента."""
        # 1. Панель — основной источник: только реально существующие inbound'ы.
        panel_inbounds = await self._get_available_inbound_ids_from_panel()
        if panel_inbounds is not None:
            if panel_inbounds:
                return panel_inbounds
            logger.error(
                "В панели нет ни одного утверждённого inbound'а",
                user_id=user_id,
                server_id=server_id,
            )
            return []

        # 2. Панель недоступна: резервный источник — утверждённый список из БД.
        #    Ключ всё равно не создастся, пока панель лежит, но набор остаётся
        #    консистентным с approved и не подмешивает несуществующие inbound'ы
        #    (панель ответить не смогла, а не сказала, что их нет).
        approved = await approved_inbound_ids(self.cache)
        if approved:
            logger.warning(
                "Панель недоступна, используем утверждённый список inbound'ов",
                approved_inbound_ids=approved,
            )
            return approved

        logger.error(
            "Нет доступных inbounds",
            user_id=user_id,
            server_id=server_id,
        )
        return []

    async def data(self, user_id: int, server_id: int) -> Optional[Dict[str, Any]]:
        """Возвращает данные для формы"""
        server = await self.server_data.get_data(server_id)
        if not server:
            # Fallback: single-panel mode — credentials from .env
            from models.servers.server import get_env_server
            server = get_env_server()
            logger.debug("Используем сервер из .env", server_id=server_id)

        if not server:
            logger.error("Сервер не найден", server_id=server_id)
            return None

        inbound_ids = await self._get_inbound_ids(user_id, server_id)
        if not inbound_ids:
            logger.error(
                "Не удалось получить inbound_ids",
                user_id=user_id,
                server_id=server_id,
            )
            return None

        subscription_url = settings.xui_subscription_url or server.subscription_url

        return {
            "api_url": server.api_url,
            "login": server.login,
            "password": server.password,
            "inbound_ids": inbound_ids,
            "subscription_url": subscription_url,
        }
