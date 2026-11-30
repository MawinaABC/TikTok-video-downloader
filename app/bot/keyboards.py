from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.bot.storage import UserSettings


def build_media_keyboard(audio_key: str | None) -> InlineKeyboardMarkup | None:
    if not audio_key:
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🎵 Скачать аудио (MP3)",
                    callback_data=f"aud:{audio_key}",
                )
            ]
        ]
    )


def build_direct_link_keyboard(
    direct_url: str,
    audio_key: str | None = None,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="⬇️ Скачать видео по прямой ссылке",
                url=direct_url,
            )
        ]
    ]
    if audio_key:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🎵 Скачать аудио (MP3)",
                    callback_data=f"aud:{audio_key}",
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_settings_keyboard(settings: UserSettings) -> InlineKeyboardMarkup:
    quality_label = "HD (максимальное)" if settings.prefer_hd else "Стандарт (быстрее)"
    caption_label = "Вкл" if settings.show_caption else "Выкл"
    audio_label = "Вкл" if settings.show_audio_button else "Выкл"

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"🎬 Качество видео: {quality_label}",
                    callback_data="set:hd",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"📝 Подпись и статистика: {caption_label}",
                    callback_data="set:caption",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"🎵 Кнопка «Скачать MP3»: {audio_label}",
                    callback_data="set:audio",
                )
            ],
        ]
    )
