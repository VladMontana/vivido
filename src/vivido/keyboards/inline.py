from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from vivido.core import get_source_button_text


def get_source_keyboard(url: str) -> InlineKeyboardMarkup:
    """Возвращает инлайн-кнопку для перехода к оригинальному видео."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=get_source_button_text(url), url=url)]
        ]
    )


def get_add_to_group_keyboard(bot_username: str | None) -> InlineKeyboardMarkup:
    """Возвращает инлайн-кнопку для добавления бота в группу."""
    if not bot_username:
        return InlineKeyboardMarkup(inline_keyboard=[])
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="➕ Добавить в группу",
                    url=f"https://t.me/{bot_username}?startgroup=true",
                )
            ]
        ]
    )


def get_quality_keyboard(current_quality: int = 1080) -> InlineKeyboardMarkup:
    """Возвращает инлайн-клавиатуру выбора качества видео для чата."""
    btn_1080_text = (
        "🎬 1080p (Full HD) ✅" if current_quality == 1080 else "🎬 1080p (Full HD)"
    )
    btn_720_text = "⚡ 720p (Быстрее) ✅" if current_quality == 720 else "⚡ 720p (Быстрее)"

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=btn_1080_text, callback_data="set_quality:1080"),
                InlineKeyboardButton(text=btn_720_text, callback_data="set_quality:720"),
            ]
        ]
    )


def get_sglypa_keyboard(enabled: bool = True, chance: int = 10) -> InlineKeyboardMarkup:
    """Возвращает инлайн-клавиатуру настроек режима Сглыпы для чата."""
    toggle_text = "🟢 Сглыпа: Вкл" if enabled else "🔴 Сглыпа: Выкл"
    chance_buttons = [
        InlineKeyboardButton(
            text=f"{value}% ✅" if chance == value else f"{value}%",
            callback_data=f"sglypa:chance:{value}",
        )
        for value in (0, 5, 10, 20, 30)
    ]
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=toggle_text, callback_data="sglypa:toggle")],
            chance_buttons,
            [InlineKeyboardButton(text="🗑 Очистить память чата", callback_data="sglypa:clear")],
        ]
    )


def get_sglypa_clear_confirm_keyboard() -> InlineKeyboardMarkup:
    """Возвращает клавиатуру подтверждения очистки памяти чата."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="⚠️ Да, очистить память",
                    callback_data="sglypa:clear_confirm",
                ),
                InlineKeyboardButton(text="Отмена", callback_data="sglypa:clear_cancel"),
            ]
        ]
    )
