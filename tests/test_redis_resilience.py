import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.filters import CommandObject
from aiogram.types import CallbackQuery, Message

from vivido.bot import handlers as handlers_mod
from vivido.bot import sglypa_handlers as sglypa_mod
from vivido.celery_worker.celery_app import celery_app
from vivido.connector import redis as redis_mod
from vivido.connector.redis import RedisManager


def _group_message(text: str = "/say") -> MagicMock:
    msg = MagicMock(spec=Message)
    msg.text = text
    msg.caption = None
    msg.message_id = 10
    msg.chat = MagicMock()
    msg.chat.id = 123
    msg.chat.type = "supergroup"
    msg.from_user = MagicMock()
    msg.from_user.id = 555
    msg.from_user.is_bot = False
    msg.reply_to_message = None
    msg.answer = AsyncMock()
    return msg


def _mock_candidate(ping_error: Exception | None = None) -> MagicMock:
    client = MagicMock()
    client.ping = AsyncMock(side_effect=ping_error) if ping_error else AsyncMock(return_value=True)
    client.aclose = AsyncMock()
    client.get = AsyncMock(return_value="cached-val")
    return client


@pytest.mark.asyncio
async def test_connect_ping_failure_keeps_client_none_and_closes_candidate(monkeypatch):
    candidate = _mock_candidate(ConnectionError("redis is down"))
    from_url = MagicMock(return_value=candidate)
    monkeypatch.setattr(redis_mod.redis, "from_url", from_url)

    manager = RedisManager("redis://localhost:6379/0", prefix="app")
    with pytest.raises(ConnectionError):
        await manager.connect()

    assert manager.client is None
    candidate.aclose.assert_awaited_once()
    kwargs = from_url.call_args.kwargs
    assert kwargs["retry_on_timeout"] is False
    assert kwargs["socket_connect_timeout"] == 2
    assert kwargs["socket_timeout"] == 3


@pytest.mark.asyncio
async def test_connect_success_swaps_client_atomically_and_closes_old(monkeypatch):
    old_client = _mock_candidate()
    candidate = _mock_candidate()
    monkeypatch.setattr(redis_mod.redis, "from_url", MagicMock(return_value=candidate))

    manager = RedisManager("redis://localhost:6379/0")
    manager.client = old_client
    await manager.connect()

    assert manager.client is candidate
    old_client.aclose.assert_awaited_once()
    candidate.ping.assert_awaited_once()


@pytest.mark.asyncio
async def test_ensure_connected_cooldown_and_lazy_recovery(monkeypatch):
    broken = _mock_candidate(ConnectionError("refused"))
    healthy = _mock_candidate()
    from_url = MagicMock(side_effect=[broken, healthy])
    monkeypatch.setattr(redis_mod.redis, "from_url", from_url)

    fake_clock = [1000.0]
    monkeypatch.setattr(
        redis_mod, "time", SimpleNamespace(monotonic=lambda: fake_clock[0])
    )

    manager = RedisManager("redis://localhost:6379/0", prefix="app", reconnect_cooldown=5.0)

    # Первая попытка падает, клиент остаётся None
    assert await manager.ensure_connected() is False
    assert manager.client is None
    assert from_url.call_count == 1

    # В пределах cooldown новые вызовы не пытаются снова коннектиться и не ждут сеть
    fake_clock[0] = 1002.0
    assert await manager.ensure_connected() is False
    with pytest.raises(RuntimeError):
        await manager.get("quality")
    assert from_url.call_count == 1
    assert broken.aclose.await_count == 1

    # После истечения cooldown обычный вызов get сам переподключается и отдаёт данные
    fake_clock[0] = 1006.0
    assert await manager.get("chat_quality:123") == "cached-val"
    assert manager.client is healthy
    healthy.get.assert_awaited_once_with(name="app:chat_quality:123")


@pytest.mark.asyncio
async def test_concurrent_reconnect_attempts_do_not_stampede_redis(monkeypatch):
    from_url = MagicMock(return_value=_mock_candidate(ConnectionError("down")))
    monkeypatch.setattr(redis_mod.redis, "from_url", from_url)

    manager = RedisManager("redis://localhost:6379/0", reconnect_cooldown=10.0)
    results = await asyncio.gather(*(manager.ensure_connected() for _ in range(15)))

    assert results == [False] * 15
    assert from_url.call_count == 1
    assert manager.client is None


@pytest.mark.asyncio
async def test_close_clears_client_before_closing():
    client = _mock_candidate()
    manager = RedisManager("redis://localhost:6379/0")
    manager.client = client

    await manager.close()
    assert manager.client is None
    client.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_quality_command_answers_user_when_redis_down(monkeypatch):
    msg = _group_message("/quality")
    monkeypatch.setattr(
        handlers_mod.redis_manager,
        "get",
        AsyncMock(side_effect=RuntimeError("Redis не подключен")),
    )

    await handlers_mod.handle_quality_command(msg, AsyncMock())

    msg.answer.assert_awaited_once()
    assert "Redis" in msg.answer.call_args.args[0]


@pytest.fixture
def sglypa_beta_open(monkeypatch):
    monkeypatch.setattr(sglypa_mod, "_sglypa_available", AsyncMock(return_value=True))


@pytest.mark.asyncio
async def test_say_command_answers_user_when_redis_down(monkeypatch, sglypa_beta_open):
    msg = _group_message("/say")
    monkeypatch.setattr(
        sglypa_mod, "generate_phrase", AsyncMock(side_effect=RuntimeError("Redis down"))
    )

    await sglypa_mod.handle_say_command(msg, AsyncMock())

    msg.answer.assert_awaited_once()
    assert "Redis" in msg.answer.call_args.args[0]


@pytest.mark.asyncio
async def test_meme_command_answers_user_when_photo_store_fails(monkeypatch, sglypa_beta_open):
    msg = _group_message("/meme")
    monkeypatch.setattr(
        sglypa_mod, "get_random_photo", AsyncMock(side_effect=RuntimeError("Redis down"))
    )

    await sglypa_mod.handle_meme_command(msg, AsyncMock())

    msg.answer.assert_awaited_once()
    assert "Redis" in msg.answer.call_args.args[0]


@pytest.mark.asyncio
async def test_meme_command_answers_user_when_media_list_fails(monkeypatch, sglypa_beta_open):
    msg = _group_message("/meme")
    monkeypatch.setattr(sglypa_mod, "get_random_photo", AsyncMock(return_value=None))
    monkeypatch.setattr(sglypa_mod, "generate_phrase", AsyncMock(return_value=None))
    monkeypatch.setattr(
        sglypa_mod, "get_random_media", AsyncMock(side_effect=RuntimeError("Redis down"))
    )

    await sglypa_mod.handle_meme_command(msg, AsyncMock())

    msg.answer.assert_awaited_once()
    assert "Redis" in msg.answer.call_args.args[0]


@pytest.mark.asyncio
async def test_dem_command_archive_photo_redis_failure_is_reported(monkeypatch, sglypa_beta_open):
    msg = _group_message("/dem")
    monkeypatch.setattr(
        sglypa_mod, "get_random_photo", AsyncMock(side_effect=RuntimeError("Redis down"))
    )
    dem_sender = AsyncMock()
    monkeypatch.setattr(sglypa_mod, "_send_demotivator_from_file_id", dem_sender)

    await sglypa_mod.handle_dem_command(msg, MagicMock(spec=CommandObject, args=""), AsyncMock())

    msg.answer.assert_awaited_once()
    assert "Redis" in msg.answer.call_args.args[0]
    dem_sender.assert_not_awaited()


@pytest.mark.asyncio
async def test_dem_command_phrase_redis_failure_is_reported(monkeypatch, sglypa_beta_open):
    msg = _group_message("/dem")
    photo = MagicMock()
    photo.file_id = "photo_file_id"
    msg.reply_to_message = MagicMock()
    msg.reply_to_message.photo = [photo]
    monkeypatch.setattr(
        sglypa_mod, "generate_phrase", AsyncMock(side_effect=RuntimeError("Redis down"))
    )
    dem_sender = AsyncMock()
    monkeypatch.setattr(sglypa_mod, "_send_demotivator_from_file_id", dem_sender)

    command: Any = MagicMock(spec=CommandObject)
    command.args = ""
    await sglypa_mod.handle_dem_command(msg, command, AsyncMock())

    msg.answer.assert_awaited_once()
    assert "Redis" in msg.answer.call_args.args[0]
    dem_sender.assert_not_awaited()


@pytest.mark.asyncio
async def test_sglypa_callback_redis_read_error_shows_alert(monkeypatch, sglypa_beta_open):
    cb = MagicMock(spec=CallbackQuery)
    cb.message = MagicMock(spec=Message)
    cb.message.chat = MagicMock()
    cb.message.chat.id = 321
    cb.message.chat.type = "group"
    cb.from_user = MagicMock()
    cb.from_user.id = 777
    cb.data = "sglypa:toggle"
    cb.answer = AsyncMock()

    bot = AsyncMock()
    bot.get_chat_member.return_value = SimpleNamespace(status="administrator")
    monkeypatch.setattr(
        sglypa_mod,
        "get_sglypa_settings",
        AsyncMock(side_effect=RuntimeError("Redis down")),
    )
    set_enabled = AsyncMock()
    monkeypatch.setattr(sglypa_mod, "set_sglypa_enabled", set_enabled)

    await sglypa_mod.handle_sglypa_callback(cb, bot)

    set_enabled.assert_not_awaited()
    assert cb.answer.await_count >= 1
    assert all(call.kwargs.get("show_alert") is True for call in cb.answer.call_args_list[1:])


def test_celery_broker_transport_timeouts_configured():
    opts = celery_app.conf.broker_transport_options
    assert opts["socket_connect_timeout"] == 3
    assert opts["socket_timeout"] == 5
