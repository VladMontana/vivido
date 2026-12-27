import json
import random

from vivido.connector import redis_manager

MAX_MEDIA_ITEMS = 300
MAX_PHOTO_ITEMS = 150
DEFAULT_CHANCE = 10
MEMORY_TTL_SECONDS = 30 * 24 * 60 * 60
_GLOBAL_ENABLED_KEY = "sglypa:global_enabled"


async def save_chat_media(chat_id: int, media_type: str, file_id: str) -> None:
    """Сохраняет file_id медиа в кольцевой буфер чата."""
    payload = json.dumps({"type": media_type, "file_id": file_id}, ensure_ascii=False)
    await redis_manager.lpush_capped(
        f"sglypa:{chat_id}:media", payload, MAX_MEDIA_ITEMS, ttl_seconds=MEMORY_TTL_SECONDS
    )
    if media_type == "photo":
        await redis_manager.lpush_capped(
            f"sglypa:{chat_id}:photos",
            file_id,
            MAX_PHOTO_ITEMS,
            ttl_seconds=MEMORY_TTL_SECONDS,
        )


async def get_random_media(chat_id: int) -> dict[str, str] | None:
    """Возвращает случайный сохранённый медиа-элемент чата."""
    items = await redis_manager.lrange(f"sglypa:{chat_id}:media", 0, -1)
    if not items:
        return None
    return json.loads(random.choice(items))


async def get_random_photo(chat_id: int) -> str | None:
    """Возвращает случайный file_id фото из истории чата."""
    items = await redis_manager.lrange(f"sglypa:{chat_id}:photos", 0, -1)
    if not items:
        return None
    return random.choice(items)


async def get_sglypa_settings(chat_id: int) -> tuple[bool, int]:
    """Возвращает (enabled, chance_percent) для чата."""
    enabled_raw = await redis_manager.get(f"chat_sglypa_enabled:{chat_id}")
    chance_raw = await redis_manager.get(f"chat_sglypa_chance:{chat_id}")

    enabled = enabled_raw == "1"
    chance = int(chance_raw) if chance_raw and chance_raw.isdigit() else DEFAULT_CHANCE
    chance = max(0, min(100, chance))
    return enabled, chance


async def is_sglypa_globally_enabled() -> bool:
    return await redis_manager.get(_GLOBAL_ENABLED_KEY) == "1"


async def set_sglypa_globally_enabled(enabled: bool) -> bool:
    return await redis_manager.set(_GLOBAL_ENABLED_KEY, "1" if enabled else "0")


async def set_sglypa_enabled(chat_id: int, enabled: bool) -> None:
    await redis_manager.set(f"chat_sglypa_enabled:{chat_id}", "1" if enabled else "0")


async def set_sglypa_chance(chat_id: int, chance: int) -> None:
    clamped = max(0, min(100, chance))
    await redis_manager.set(f"chat_sglypa_chance:{chat_id}", str(clamped))


async def clear_chat_memory(chat_id: int) -> int:
    """Полностью очищает память Маркова и медиа-архив указанного чата."""
    return await redis_manager.delete_by_pattern(f"sglypa:{chat_id}:*")
