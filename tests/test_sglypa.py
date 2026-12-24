import random
from collections import defaultdict
from io import BytesIO

import pytest
from PIL import Image

from vivido.sglypa import (
    create_demotivator,
    generate_phrase,
    get_random_media,
    get_random_photo,
    get_sglypa_settings,
    learn_message,
    save_chat_media,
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

    async def get(self, key: str):
        return self.kv.get(key)

    async def set(self, key: str, value: str, expire: int | None = None, nx: bool = False) -> bool:
        self.kv[key] = value
        return True

    async def sadd(self, key: str, *values: str) -> int:
        before = len(self.sets[key])
        self.sets[key].update(values)
        return len(self.sets[key]) - before

    async def srandmember(self, key: str, count: int = 1) -> list[str]:
        items = list(self.sets.get(key, set()))
        if not items:
            return []
        return [random.choice(items) for _ in range(min(count, len(items)))]

    async def hincrby_batch(self, items: list[tuple[str, str, int]]) -> None:
        for key, field, amount in items:
            cur = int(self.hashes[key].get(field, "0"))
            self.hashes[key][field] = str(cur + amount)

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.hashes.get(key, {}))

    async def lpush_capped(self, key: str, value: str, max_len: int) -> None:
        self.lists[key].insert(0, value)
        del self.lists[key][max_len:]

    async def lrange(self, key: str, start: int = 0, stop: int = -1) -> list[str]:
        lst = self.lists.get(key, [])
        return lst[start:] if stop == -1 else lst[start : stop + 1]

    async def delete_by_pattern(self, pattern: str) -> int:
        prefix = pattern.rstrip("*")
        removed = 0
        for store in (self.kv, self.hashes, self.sets, self.lists):
            for k in [k for k in store if k.startswith(prefix)]:
                del store[k]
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
    assert enabled is True
    assert chance == 10

    await save_chat_media(42, "photo", "photo_123")
    await save_chat_media(42, "video", "video_456")

    assert await get_random_photo(42) == "photo_123"
    media = await get_random_media(42)
    assert media is not None
    assert media["file_id"] in {"photo_123", "video_456"}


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
