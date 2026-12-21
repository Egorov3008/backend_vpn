import uuid
from typing import Optional

from core.utils import generate_random_email
from logger import logger
from models import Tariff, Key
from services.cache.service import CacheService
from services.core.connect_module.repositories.form_data import FormConnectionData
from services.core.keys.utils.calculator import ExpiryCalculator


class FormationKey:
    """Формирует ключ"""

    def __init__(
        self,
        cache: CacheService,
        connected_data: FormConnectionData,
        expiry: ExpiryCalculator,
    ):

        self.cache = cache
        self.connected_data = connected_data
        self.expiry = expiry

    async def form_new_key(
        self,
        tg_id: int,
        tariff: Tariff,
        server_id: int,
        number_of_months: int = 1,
    ) -> Optional[Key]:
        """Формирует новый объект ключа."""
        email = await self._generate_email()

        # Защита от дрейфа данных: все платные тарифы должны быть 30-дневными.
        # Если в БД оказался period != 30, логируем warning и приводим к 30,
        # чтобы ключи не создавались на 37/45/... дней. Бесплатные тарифы (триал,
        # 24-часовой ключ лендинга с period=1) не трогаем: иначе ключ лендинга
        # уходил в панель на 30 дней, хотя в БД у него 24 часа.
        tariff_period = tariff.period
        if (tariff.amount or 0) > 0 and tariff_period != 30:
            logger.warning(
                "Некорректный period платного тарифа, приводим к 30 дням",
                tariff_id=tariff.id,
                name_tariff=tariff.name_tariff,
                original_period=tariff_period,
            )
            tariff_period = 30

        new_expiry_time = self.expiry.key_duration_new_key(
            tariff_period, number_of_months
        )
        client_id = self._generate_client_id()
        server_data = await self.connected_data.data(user_id=tg_id, server_id=server_id)

        if not server_data:
            logger.error(
                "Не удалось получить данные сервера для создания ключа",
                tg_id=tg_id,
                server_id=server_id,
            )
            return None

        subscription_url = f"{server_data.get('subscription_url')}/{email}"

        # Набор для всех тарифов приходит из FormConnectionData: утверждённый
        # список, пересечённый с фактическими inbound'ами панели, а если панель
        # недоступна — утверждённый список из БД. Пока панель отвечает,
        # утверждённый inbound, удалённый из неё, сюда не попадает: иначе
        # add_client отклонил бы такой ключ.
        inbound_ids = server_data.get("inbound_ids", [])
        # Пустой набор — не создаём ключ с inbound_id=0: панель всё равно
        # отклонит add_client. Основная защита — проверка в
        # FormConnectionData.data(); это подстраховка для иного источника
        # server_data.
        if not inbound_ids:
            logger.error(
                "Нет inbound'ов для создания ключа",
                tg_id=tg_id,
                tariff_id=tariff.id,
            )
            return None
        primary_inbound_id = inbound_ids[0]

        key = Key(
            tg_id=tg_id,
            email=email,
            client_id=client_id,
            limit_ip=tariff.limit_ip,
            expiry_time=int(new_expiry_time),
            inbound_id=int(primary_inbound_id),
            inbound_ids=inbound_ids,
            key=subscription_url,
            tariff_id=tariff.id,
        )
        return key

    async def _generate_email(self):
        """Генератор имени ключа"""
        while True:
            email = generate_random_email()
            keys = await self.cache.keys.all()
            existing_key = any(k.email for k in keys if k.email == email)
            if not existing_key:
                return email

    def _generate_client_id(self) -> Optional[str]:
        """Генерирует client_id"""
        return str(uuid.uuid4())
