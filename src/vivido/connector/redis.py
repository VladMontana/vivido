from typing import Any

import redis.asyncio as redis
from redis.asyncio import Redis

from vivido.core.config import get_settings

settings = get_settings()


class RedisManager:
    def __init__(self, redis_url: str, prefix: str = "app") -> None:
        self.redis_url = redis_url
        self.prefix = prefix
        self.client: Redis | None = None

    async def connect(self) -> None:
        self.client = redis.from_url(
            self.redis_url,
            decode_responses=True,
            retry_on_timeout=True,
            socket_connect_timeout=5,
            socket_timeout=5,
        )
        await self.client.ping()

    def _get_active_client(self) -> Redis:
        """
        Возвращает активный Redis-клиент.

        :raises RuntimeError: если connect() еще не был вызван.
        :return: Redis-клиент.
        """
        if self.client is None:
            raise RuntimeError("Redis не подключен. Сначала вызовите connect()")

        return self.client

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
        client = self._get_active_client()
        return bool(await client.exists(self._build_key(key)))

    async def set_if_not_exists(self, key: str, value: Any, expire: int | None = None) -> bool:
        """
        Установка значения в Redis, если ключ не существует.

        :return: True, если значение успешно установлено
        """
        client = self._get_active_client()
        result = await client.set(name=self._build_key(key), value=value, nx=True, ex=expire)
        return bool(result)

    async def increment(self, key: str, amount: int = 1) -> int:
        """
        Инкремент значения в Redis.

        :return: Новое значение
        """
        client = self._get_active_client()
        return await client.incrby(self._build_key(key), amount)

    async def expire(self, key: str, seconds: int) -> bool:
        """
        Установка времени жизни ключа в Redis.

        :return: True, если время жизни успешно установлено
        """
        client = self._get_active_client()
        return await client.expire(self._build_key(key), seconds)

    async def set(self, key: str, value: Any, expire: int | None = None, nx: bool = False) -> bool:
        """
        Сохранение значения в Redis.

        :return: True, если значение успешно сохранено
        """
        client = self._get_active_client()
        return bool(await client.set(name=self._build_key(key), value=value, ex=expire, nx=nx))

    async def get(self, key: str) -> Any:
        client = self._get_active_client()
        return await client.get(name=self._build_key(key))

    async def delete(self, key: str) -> int:
        client = self._get_active_client()
        return await client.delete(self._build_key(key))

    async def delete_by_pattern(self, pattern: str) -> int:
        """Удаляет все ключи, совпадающие с шаблоном (с учётом prefix)."""
        client = self._get_active_client()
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
        client = self._get_active_client()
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
        client = self._get_active_client()
        raw = await client.hgetall(self._build_key(key))
        return {str(k): str(v) for k, v in raw.items()}

    async def sadd(self, key: str, *values: str, ttl_seconds: int | None = None) -> int:
        """Добавляет значения в множество Redis."""
        if not values:
            return 0
        client = self._get_active_client()
        full_key = self._build_key(key)
        added = await client.sadd(full_key, *values)
        if ttl_seconds is not None:
            await client.expire(full_key, ttl_seconds)
        return added

    async def srandmember(self, key: str, count: int = 1) -> list[str]:
        """Возвращает случайные элементы из множества Redis."""
        client = self._get_active_client()
        result = await client.srandmember(self._build_key(key), number=count)
        return [str(item) for item in result] if result else []

    async def lpush_capped(
        self, key: str, value: str, max_len: int, ttl_seconds: int | None = None
    ) -> None:
        """Добавляет элемент в начало списка и обрезает список до max_len."""
        client = self._get_active_client()
        full_key = self._build_key(key)
        async with client.pipeline(transaction=False) as pipe:
            pipe.lpush(full_key, value)
            pipe.ltrim(full_key, 0, max_len - 1)
            if ttl_seconds is not None:
                pipe.expire(full_key, ttl_seconds)
            await pipe.execute()

    async def lrange(self, key: str, start: int = 0, stop: int = -1) -> list[str]:
        """Возвращает срез списка Redis."""
        client = self._get_active_client()
        items = await client.lrange(self._build_key(key), start, stop)
        return [str(item) for item in items]

    async def close(self) -> None:
        """
        Закрытие соединения с Redis.
        """
        if self.client is not None:
            await self.client.aclose()
            self.client = None


redis_manager: RedisManager = RedisManager(redis_url=settings.redis_url, prefix="app")
