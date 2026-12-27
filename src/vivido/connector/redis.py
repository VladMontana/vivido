import asyncio
import time
from typing import Any

import redis.asyncio as redis
from redis.asyncio import Redis

from vivido.core.config import get_settings

settings = get_settings()

SOCKET_CONNECT_TIMEOUT_SECONDS = 2
SOCKET_TIMEOUT_SECONDS = 3
DEFAULT_RECONNECT_COOLDOWN_SECONDS = 5.0


class RedisManager:
    def __init__(
        self,
        redis_url: str,
        prefix: str = "app",
        reconnect_cooldown: float = DEFAULT_RECONNECT_COOLDOWN_SECONDS,
    ) -> None:
        self.redis_url = redis_url
        self.prefix = prefix
        self.client: Redis | None = None
        self._reconnect_cooldown = reconnect_cooldown
        self._next_reconnect_attempt: float = 0.0
        self._connect_lock: asyncio.Lock | None = None

    async def connect(self) -> None:
        """Проверяет соединение через PING и только при успехе подставляет клиент.

        При ошибке PING временный клиент закрывается, а ``self.client`` остаётся
        неизменным (``None``, если раньше подключения не было).
        """
        candidate = redis.from_url(
            self.redis_url,
            decode_responses=True,
            retry_on_timeout=False,
            socket_connect_timeout=SOCKET_CONNECT_TIMEOUT_SECONDS,
            socket_timeout=SOCKET_TIMEOUT_SECONDS,
            health_check_interval=30,
        )
        try:
            await candidate.ping()
        except Exception:
            try:
                await candidate.aclose()
            except Exception:
                pass
            raise

        old_client = self.client
        self.client = candidate
        self._next_reconnect_attempt = 0.0
        if old_client is not None:
            try:
                await old_client.aclose()
            except Exception:
                pass

    async def ensure_connected(self) -> bool:
        """Пытается восстановить соединение, если клиент не подключён.

        Имеет cooldown между неудачными попытками, чтобы не блокировать event loop
        таймаутами подключения на каждое входящее сообщение, когда Redis недоступен.
        """
        if self.client is not None:
            return True
        if time.monotonic() < self._next_reconnect_attempt:
            return False

        if self._connect_lock is None:
            self._connect_lock = asyncio.Lock()

        async with self._connect_lock:
            if self.client is not None:
                return True
            if time.monotonic() < self._next_reconnect_attempt:
                return False
            try:
                await self.connect()
            except Exception:
                self._next_reconnect_attempt = (
                    time.monotonic() + self._reconnect_cooldown
                )
                return False
        return self.client is not None

    def _get_active_client(self) -> Redis:
        """
        Возвращает активный Redis-клиент.

        :raises RuntimeError: если клиент ещё не подключён (connect() не вызывался или упал).
        :return: Redis-клиент.
        """
        if self.client is None:
            raise RuntimeError("Redis не подключен")

        return self.client

    async def _get_client(self) -> Redis:
        """Возвращает клиент, при необходимости пробуя переподключиться с cooldown."""
        if self.client is None:
            await self.ensure_connected()
        return self._get_active_client()

    def _build_key(self, key: str) -> str:
        """
        Добавляет префикс к ключу Redis.

        Например:
        key='anything'
        prefix='app'

        Итоговый ключ:
        app:anything

        :param key: исходный ключ.
        :return: ключ с префиксом.
        """
        return f"{self.prefix}:{key}"

    async def exists(self, key: str) -> bool:
        """
        Проверка существования ключа в Redis.
        :return: True, если ключ существует
        """
        client = await self._get_client()
        return bool(await client.exists(self._build_key(key)))

    async def set_if_not_exists(self, key: str, value: Any, expire: int | None = None) -> bool:
        """
        Установка значения в Redis, если ключ не существует.

        :return: True, если значение успешно установлено
        """
        client = await self._get_client()
        result = await client.set(name=self._build_key(key), value=value, nx=True, ex=expire)
        return bool(result)

    async def increment(self, key: str, amount: int = 1) -> int:
        """
        Инкремент значения в Redis.

        :return: Новое значение
        """
        client = await self._get_client()
        return await client.incrby(self._build_key(key), amount)

    async def expire(self, key: str, seconds: int) -> bool:
        """
        Установка времени жизни ключа в Redis.

        :return: True, если время жизни успешно установлено
        """
        client = await self._get_client()
        return await client.expire(self._build_key(key), seconds)

    async def set(self, key: str, value: Any, expire: int | None = None, nx: bool = False) -> bool:
        """
        Сохранение значения в Redis.

        :return: True, если значение успешно сохранено
        """
        client = await self._get_client()
        return bool(await client.set(name=self._build_key(key), value=value, ex=expire, nx=nx))

    async def get(self, key: str) -> Any:
        client = await self._get_client()
        return await client.get(name=self._build_key(key))

    async def delete(self, key: str) -> int:
        client = await self._get_client()
        return await client.delete(self._build_key(key))

    async def delete_by_pattern(self, pattern: str) -> int:
        """Удаляет все ключи, совпадающие с шаблоном (с учётом prefix)."""
        client = await self._get_client()
        full_pattern = self._build_key(pattern)
        deleted = 0
        batch: list[str] = []
        async for key in client.scan_iter(match=full_pattern, count=200):
            batch.append(key)
            if len(batch) >= 200:
                deleted += await client.delete(*batch)
                batch.clear()
        if batch:
            deleted += await client.delete(*batch)
        return deleted

    async def hincrby_batch(
        self, items: list[tuple[str, str, int]], ttl_seconds: int | None = None
    ) -> None:
        """Пакетно инкрементирует поля в хэшах Redis через pipeline."""
        if not items:
            return
        client = await self._get_client()
        async with client.pipeline(transaction=False) as pipe:
            full_keys: set[str] = set()
            for key, field, amount in items:
                full_key = self._build_key(key)
                pipe.hincrby(full_key, field, amount)
                full_keys.add(full_key)
            if ttl_seconds is not None:
                for full_key in full_keys:
                    pipe.expire(full_key, ttl_seconds)
            await pipe.execute()

    async def hgetall(self, key: str) -> dict[str, str]:
        """Возвращает все пары поле-значение хэша Redis."""
        client = await self._get_client()
        raw = await client.hgetall(self._build_key(key))
        return {str(k): str(v) for k, v in raw.items()}

    async def sadd(self, key: str, *values: str, ttl_seconds: int | None = None) -> int:
        """Добавляет значения в множество Redis."""
        if not values:
            return 0
        client = await self._get_client()
        full_key = self._build_key(key)
        added = await client.sadd(full_key, *values)
        if ttl_seconds is not None:
            await client.expire(full_key, ttl_seconds)
        return added

    async def srandmember(self, key: str, count: int = 1) -> list[str]:
        """Возвращает случайные элементы из множества Redis."""
        client = await self._get_client()
        result = await client.srandmember(self._build_key(key), number=count)
        return [str(item) for item in result] if result else []

    async def lpush_capped(
        self, key: str, value: str, max_len: int, ttl_seconds: int | None = None
    ) -> None:
        """Добавляет элемент в начало списка и обрезает список до max_len."""
        client = await self._get_client()
        full_key = self._build_key(key)
        async with client.pipeline(transaction=False) as pipe:
            pipe.lpush(full_key, value)
            pipe.ltrim(full_key, 0, max_len - 1)
            if ttl_seconds is not None:
                pipe.expire(full_key, ttl_seconds)
            await pipe.execute()

    async def lrange(self, key: str, start: int = 0, stop: int = -1) -> list[str]:
        """Возвращает срез списка Redis."""
        client = await self._get_client()
        items = await client.lrange(self._build_key(key), start, stop)
        return [str(item) for item in items]

    async def close(self) -> None:
        """
        Закрытие соединения с Redis.
        """
        client = self.client
        self.client = None
        if client is not None:
            await client.aclose()


redis_manager: RedisManager = RedisManager(redis_url=settings.redis_url, prefix="app")
