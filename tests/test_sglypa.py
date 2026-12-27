import random
from collections import defaultdict
from io import BytesIO
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image

from vivido.connector.redis import RedisManager
from vivido.sglypa import (
    MEMORY_TTL_SECONDS,
    clear_chat_memory,
    create_demotivator,
    generate_phrase,
    get_random_media,
    get_random_photo,
    get_sglypa_settings,
    is_sglypa_globally_enabled,
    learn_message,
    save_chat_media,
    set_sglypa_chance,
    set_sglypa_enabled,
    set_sglypa_globally_enabled,
    tokenize_text,
)
from vivido.sglypa import markov as markov_mod
from vivido.sglypa import storage as storage_mod


class FakeRedisManager:
    def __init__(self) -> None:
        self.kv: dict[str, str] = {}
        self.hashes: dict[str, dict[str, str]] = defaultdict(dict)
        self.sets: dict[str, set[str]] = defaultdict(set)
        self.lists: dict[str, list[str]] = defaultdict(list)
        self.ttls: dict[str, int] = {}

    async def get(self, key: str):
        return self.kv.get(key)

    async def set(
        self, key: str, value: str, expire: int | None = None, nx: bool = False
    ) -> bool:
        self.kv[key] = value
        if expire is not None:
            self.ttls[key] = expire
        else:
            self.ttls.pop(key, None)
        return True

    async def sadd(self, key: str, *values: str, ttl_seconds: int | None = None) -> int:
        before = len(self.sets[key])
        self.sets[key].update(values)
        if ttl_seconds is not None:
            self.ttls[key] = ttl_seconds
        return len(self.sets[key]) - before

    async def srandmember(self, key: str, count: int = 1) -> list[str]:
        items = list(self.sets.get(key, set()))
        if not items:
            return []
        return [random.choice(items) for _ in range(min(count, len(items)))]

    async def hincrby_batch(
        self, items: list[tuple[str, str, int]], ttl_seconds: int | None = None
    ) -> None:
        keys: set[str] = set()
        for key, field, amount in items:
            cur = int(self.hashes[key].get(field, "0"))
            self.hashes[key][field] = str(cur + amount)
            keys.add(key)
        if ttl_seconds is not None:
            for key in keys:
                self.ttls[key] = ttl_seconds

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.hashes.get(key, {}))

    async def lpush_capped(
        self, key: str, value: str, max_len: int, ttl_seconds: int | None = None
    ) -> None:
        self.lists[key].insert(0, value)
        del self.lists[key][max_len:]
        if ttl_seconds is not None:
            self.ttls[key] = ttl_seconds

    async def lrange(self, key: str, start: int = 0, stop: int = -1) -> list[str]:
        lst = self.lists.get(key, [])
        return lst[start:] if stop == -1 else lst[start : stop + 1]

    async def delete_by_pattern(self, pattern: str) -> int:
        prefix = pattern.rstrip("*")
        removed = 0
        for store in (self.kv, self.hashes, self.sets, self.lists):
            for k in [k for k in store if k.startswith(prefix)]:
                del store[k]
                self.ttls.pop(k, None)
                removed += 1
        return removed


def test_tokenize_text_filters_urls_and_commands() -> None:
    assert tokenize_text("/say привет") == []
    assert tokenize_text("   ") == []
    assert tokenize_text("Глянь https://youtube.com/shorts/abc какой-то мем!") == [
        "глянь",
        "какой-то",
        "мем",
    ]


def test_tokenize_text_filters_long_tokens() -> None:
    long_41 = "а" * 41
    exact_40 = "б" * 40
    text = f"привет {long_41} {exact_40} мир"
    assert tokenize_text(text) == ["привет", exact_40, "мир"]
    assert tokenize_text("x" * 100) == []


@pytest.mark.asyncio
async def test_markov_learn_and_generate(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_redis = FakeRedisManager()
    monkeypatch.setattr(markov_mod, "redis_manager", fake_redis)

    assert await generate_phrase(100) is None
    assert await learn_message(100, "/help") is False

    await learn_message(100, "привет как дела бро")
    await learn_message(100, "привет ты где бро")

    phrase = await generate_phrase(100, seed_text="привет")
    assert phrase is not None
    assert phrase.startswith("Привет")
    assert len(phrase.split()) >= 2


@pytest.mark.asyncio
async def test_storage_media_and_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_redis = FakeRedisManager()
    monkeypatch.setattr(storage_mod, "redis_manager", fake_redis)

    enabled, chance = await get_sglypa_settings(42)
    assert enabled is False
    assert chance == 10

    await set_sglypa_enabled(42, True)
    enabled, chance = await get_sglypa_settings(42)
    assert enabled is True
    assert chance == 10

    await set_sglypa_enabled(42, False)
    enabled, chance = await get_sglypa_settings(42)
    assert enabled is False

    await save_chat_media(42, "photo", "photo_123")
    await save_chat_media(42, "video", "video_456")

    assert await get_random_photo(42) == "photo_123"
    media = await get_random_media(42)
    assert media is not None
    assert media["file_id"] in {"photo_123", "video_456"}


@pytest.mark.asyncio
async def test_global_switch_defaults_off_and_preserves_chat_settings(monkeypatch):
    fake_redis = FakeRedisManager()
    monkeypatch.setattr(storage_mod, "redis_manager", fake_redis)
    assert not await is_sglypa_globally_enabled()

    await set_sglypa_enabled(42, True)
    await set_sglypa_chance(42, 20)
    await save_chat_media(42, "photo", "p1")
    assert await set_sglypa_globally_enabled(True)
    assert await is_sglypa_globally_enabled()
    assert await set_sglypa_globally_enabled(False)
    assert not await is_sglypa_globally_enabled()
    assert await get_sglypa_settings(42) == (True, 20)
    assert await get_random_photo(42) == "p1"
    assert "sglypa:global_enabled" not in fake_redis.ttls


@pytest.mark.asyncio
async def test_memory_ttl_and_settings_without_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_redis = FakeRedisManager()
    monkeypatch.setattr(markov_mod, "redis_manager", fake_redis)
    monkeypatch.setattr(storage_mod, "redis_manager", fake_redis)

    await set_sglypa_enabled(42, True)
    await set_sglypa_chance(42, 20)
    assert "chat_sglypa_enabled:42" not in fake_redis.ttls
    assert "chat_sglypa_chance:42" not in fake_redis.ttls

    assert await learn_message(42, "привет как дела") is True
    assert fake_redis.ttls["sglypa:42:starts"] == MEMORY_TTL_SECONDS
    hash_keys = [k for k in fake_redis.hashes if k.startswith("sglypa:42:")]
    assert hash_keys
    for key in hash_keys:
        assert fake_redis.ttls[key] == MEMORY_TTL_SECONDS

    await save_chat_media(42, "photo", "p1")
    assert fake_redis.ttls["sglypa:42:media"] == MEMORY_TTL_SECONDS
    assert fake_redis.ttls["sglypa:42:photos"] == MEMORY_TTL_SECONDS

    # Повторная активность продлевает (перезаписывает) TTL
    fake_redis.ttls["sglypa:42:media"] = 10
    await save_chat_media(42, "photo", "p2")
    assert fake_redis.ttls["sglypa:42:media"] == MEMORY_TTL_SECONDS


@pytest.mark.asyncio
async def test_clear_chat_memory_keeps_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_redis = FakeRedisManager()
    monkeypatch.setattr(markov_mod, "redis_manager", fake_redis)
    monkeypatch.setattr(storage_mod, "redis_manager", fake_redis)

    await set_sglypa_enabled(42, True)
    await set_sglypa_chance(42, 30)
    await learn_message(42, "привет мир сглыпа")
    await save_chat_media(42, "photo", "photo_42")

    # Другой чат не должен пострадать
    await set_sglypa_enabled(43, True)
    await learn_message(43, "другой чат живёт")
    await save_chat_media(43, "photo", "photo_43")

    deleted = await clear_chat_memory(42)
    assert deleted > 0

    for store in (fake_redis.kv, fake_redis.hashes, fake_redis.sets, fake_redis.lists):
        assert not [k for k in store if k.startswith("sglypa:42:")]

    assert await get_sglypa_settings(42) == (True, 30)
    assert await get_sglypa_settings(43) == (True, 10)
    assert await get_random_photo(43) == "photo_43"


@pytest.mark.asyncio
async def test_redis_manager_ttl_params_and_backward_compatibility() -> None:
    manager = RedisManager(redis_url="redis://localhost:6379/0", prefix="app")
    client = MagicMock()
    pipe = MagicMock()
    pipe.execute = AsyncMock(return_value=[])
    pipe.__aenter__ = AsyncMock(return_value=pipe)
    pipe.__aexit__ = AsyncMock(return_value=False)
    client.pipeline = MagicMock(return_value=pipe)
    client.sadd = AsyncMock(return_value=1)
    client.expire = AsyncMock(return_value=True)
    manager.client = client

    # Без ttl_seconds поведение прежнее — expire не вызывается
    await manager.hincrby_batch([("h1", "a", 1), ("h1", "b", 1)])
    pipe.expire.assert_not_called()
    await manager.lpush_capped("l1", "v", 10)
    pipe.expire.assert_not_called()
    await manager.sadd("s1", "a")
    client.expire.assert_not_called()

    # hincrby_batch ставит expire один раз на уникальный ключ
    await manager.hincrby_batch(
        [("h1", "a", 1), ("h1", "b", 2), ("h2", "a", 1)], ttl_seconds=120
    )
    expire_args = sorted(call.args for call in pipe.expire.call_args_list)
    assert expire_args == [("app:h1", 120), ("app:h2", 120)]

    pipe.expire.reset_mock()
    await manager.lpush_capped("l1", "v", 10, ttl_seconds=60)
    pipe.expire.assert_called_once_with("app:l1", 60)

    await manager.sadd("s1", "a", ttl_seconds=90)
    client.expire.assert_awaited_once_with("app:s1", 90)


def test_create_demotivator_produces_valid_jpeg() -> None:
    src = Image.new("RGB", (400, 300), (120, 40, 200))
    buf = BytesIO()
    src.save(buf, format="JPEG")

    out_bytes = create_demotivator(buf.getvalue(), "Когда залил фикс в прод", "и оно сработало")
    assert len(out_bytes) > 0

    with Image.open(BytesIO(out_bytes)) as result:
        assert result.format == "JPEG"
        assert result.width > 400
        assert result.height > 300
