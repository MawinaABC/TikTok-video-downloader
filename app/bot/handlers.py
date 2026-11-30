from __future__ import annotations

import asyncio
import html
import logging
import tempfile
from pathlib import Path

from aiogram import F, Router
from aiogram.enums import ChatAction, ChatType
from aiogram.exceptions import TelegramBadRequest, TelegramEntityTooLarge
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InputMediaPhoto,
    Message,
    ReplyParameters,
)

from app.bot.keyboards import (
    build_direct_link_keyboard,
    build_media_keyboard,
    build_settings_keyboard,
)
from app.bot.storage import (
    AudioCache,
    AudioTrackRef,
    CooldownTracker,
    UserSettings,
    UserSettingsStore,
)
from app.services.models import (
    FileTooLargeError,
    MediaType,
    TikTokDownloadError,
    TikTokMedia,
    TikTokUnavailableError,
)
from app.services.tiktok import TikTokService
from app.services.url_parser import extract_tiktok_urls, has_any_tiktok_domain

logger = logging.getLogger(__name__)

TELEGRAM_CAPTION_LIMIT = 1024
MAX_MEDIA_GROUP_SIZE = 10

START_TEXT = (
    "👋 <b>Привет! Я бот для скачивания видео и фото из TikTok без водяного знака.</b>\n\n"
    "Просто отправь мне ссылку на ролик или фото-карусель из TikTok — я загружу медиа "
    "в высоком качестве без логотипа и приложу кнопку для скачивания аудиодорожки (MP3).\n\n"
    "<b>Что я умею:</b>\n"
    "• 🎬 Скачивать видео без водяного знака (HD и стандартное качество)\n"
    "• 🖼 Сохранять фото-посты и слайд-шоу альбомом в оригинальном качестве\n"
    "• 🎵 Извлекать оригинальный звук и музыку в формате MP3\n"
    "• 🔗 Распознавать любые ссылки (включая короткие <code>vm.tiktok.com</code>, <code>vt.tiktok.com</code> и текст с подписью)\n"
    "• 👥 Работать как в личных сообщениях, так и в групповых чатах\n\n"
    "Используй /settings для настройки качества и подписей или /help для подробной справки."
)

HELP_TEXT = (
    "📖 <b>Справка по использованию бота</b>\n\n"
    "<b>1. Как скачать видео или фото:</b>\n"
    "Открой нужный ролик в TikTok → нажми «Поделиться» → «Копировать ссылку» → отправь ссылку в этот чат.\n"
    "Можно вставлять сразу вместе с текстом или отправить до 3 ссылок в одном сообщении.\n\n"
    "<b>2. Поддерживаемые форматы ссылок:</b>\n"
    "• <code>https://www.tiktok.com/@user/video/...</code>\n"
    "• <code>https://www.tiktok.com/@user/photo/...</code>\n"
    "• <code>https://vm.tiktok.com/...</code> и <code>https://vt.tiktok.com/...</code>\n"
    "• <code>https://tiktok.com/t/...</code> и мобильные ссылки <code>m.tiktok.com</code>\n\n"
    "<b>3. Аудиодорожка (MP3):</b>\n"
    "Под каждым видео или слайд-шоу есть кнопка <b>«🎵 Скачать аудио (MP3)»</b> — нажми на неё, "
    "чтобы получить звук отдельным аудиофайлом.\n\n"
    "<b>4. Работа в группах:</b>\n"
    "Добавь бота в групповой чат — он будет автоматически отвечать на сообщения со ссылками TikTok "
    "и не будет мешать обычному общению.\n\n"
    "<b>5. Персональные настройки (/settings):</b>\n"
    "Выбирай приоритетное качество (HD / Стандарт), отображение описания под видео и показ кнопки MP3.\n\n"
    "<i>Если HD-видео превышает лимит Telegram (50 МБ), бот автоматически переключится на стандартное "
    "качество без водяного знака или выдаст прямую ссылку для скачивания.</i>"
)

SETTINGS_TEXT = (
    "⚙️ <b>Настройки загрузки</b>\n\n"
    "Нажми на нужный пункт, чтобы изменить параметры под себя:"
)


def format_count(value: int | None) -> str | None:
    if value is None:
        return None
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if value >= 1_000:
        return f"{value / 1_000:.1f}K"
    return str(value)


def format_duration(seconds: int | None) -> str | None:
    if not seconds or seconds <= 0:
        return None
    mins, secs = divmod(seconds, 60)
    return f"{mins}:{secs:02d}"


def build_caption(
    media: TikTokMedia,
    *,
    show_caption: bool,
    is_hd: bool = False,
    used_quality_fallback: bool = False,
    photo_count: int | None = None,
) -> str | None:
    if not show_caption:
        return None

    lines: list[str] = []

    author_line = f"👤 <b>{html.escape(media.author.display_name)}</b>"
    if media.media_type == MediaType.VIDEO:
        badge = "HD" if is_hd else "SD"
        author_line += f" • <code>{badge}</code>"
    elif photo_count:
        author_line += f" • 🖼 {photo_count} фото"
    lines.append(author_line)

    stats_parts: list[str] = []
    if media.media_type == MediaType.VIDEO:
        dur = format_duration(media.duration)
        if dur:
            stats_parts.append(f"⏱ {dur}")
    plays = format_count(media.play_count)
    if plays:
        stats_parts.append(f"👁 {plays}")
    likes = format_count(media.like_count)
    if likes:
        stats_parts.append(f"❤️ {likes}")
    if stats_parts:
        lines.append("  ".join(stats_parts))

    if used_quality_fallback:
        lines.append("<i>ℹ️ HD-версия превышала лимит Telegram (50 МБ), отправлено стандартное качество без водяного знака.</i>")

    header = "\n".join(lines)

    title = (media.title or "").strip()
    if not title:
        return header[:TELEGRAM_CAPTION_LIMIT]

    escaped_title = html.escape(title)
    remaining = TELEGRAM_CAPTION_LIMIT - len(header) - 2  # "\n\n"
    if remaining <= 20:
        return header[:TELEGRAM_CAPTION_LIMIT]

    if len(escaped_title) > remaining:
        # Truncate raw title safely so we never cut an HTML entity in half
        raw_cut = title[: max(10, remaining - 3)]
        while len(html.escape(raw_cut)) + 3 > remaining and len(raw_cut) > 1:
            raw_cut = raw_cut[:-1]
        escaped_title = html.escape(raw_cut.rstrip()) + "..."

    return f"{header}\n\n{escaped_title}"


def _extract_entity_urls(message: Message) -> list[str]:
    urls: list[str] = []
    for entities in (message.entities, message.caption_entities):
        if not entities:
            continue
        for ent in entities:
            if ent.url:
                urls.append(ent.url)
    return urls


def _register_audio_key(
    media: TikTokMedia,
    settings: UserSettings,
    audio_cache: AudioCache,
) -> str | None:
    if not settings.show_audio_button or not media.music_url:
        return None
    ref = AudioTrackRef(
        music_url=media.music_url,
        title=media.music_title or media.title[:60] or "TikTok Audio",
        performer=media.music_author or media.author.display_name,
        video_id=media.video_id,
    )
    return audio_cache.put(ref)


async def _safe_delete_message(msg: Message | None) -> None:
    if msg is None:
        return
    try:
        await msg.delete()
    except Exception:
        pass


async def _safe_edit_status(msg: Message | None, text: str) -> None:
    if msg is None:
        return
    try:
        await msg.edit_text(text)
    except Exception:
        pass


def create_router(
    *,
    tiktok_service: TikTokService,
    settings_store: UserSettingsStore,
    audio_cache: AudioCache,
    cooldown_tracker: CooldownTracker,
    max_links_per_message: int = 3,
) -> Router:
    router = Router(name="tiktok_bot")

    @router.message(CommandStart())
    async def handle_start(message: Message) -> None:
        await message.answer(START_TEXT)

    @router.message(Command("help"))
    async def handle_help(message: Message) -> None:
        await message.answer(HELP_TEXT)

    @router.message(Command("settings"))
    async def handle_settings(message: Message) -> None:
        user_id = message.from_user.id if message.from_user else message.chat.id
        settings = settings_store.get(user_id)
        await message.answer(
            SETTINGS_TEXT,
            reply_markup=build_settings_keyboard(settings),
        )

    @router.callback_query(F.data.startswith("set:"))
    async def handle_settings_callback(callback: CallbackQuery) -> None:
        user_id = callback.from_user.id
        action = (callback.data or "").split(":", 1)[1]

        if action == "hd":
            settings = settings_store.toggle_hd(user_id)
            notice = "Качество: HD" if settings.prefer_hd else "Качество: Стандарт"
        elif action == "caption":
            settings = settings_store.toggle_caption(user_id)
            notice = "Подпись включена" if settings.show_caption else "Подпись скрыта"
        elif action == "audio":
            settings = settings_store.toggle_audio_button(user_id)
            notice = "Кнопка MP3 включена" if settings.show_audio_button else "Кнопка MP3 скрыта"
        else:
            await callback.answer("Неизвестная настройка.", show_alert=False)
            return

        if isinstance(callback.message, Message):
            try:
                await callback.message.edit_reply_markup(
                    reply_markup=build_settings_keyboard(settings)
                )
            except TelegramBadRequest:
                pass
        await callback.answer(notice)

    @router.callback_query(F.data.startswith("aud:"))
    async def handle_audio_callback(callback: CallbackQuery) -> None:
        key = (callback.data or "")[4:]
        user_id = callback.from_user.id

        wait_sec = cooldown_tracker.check_and_touch(user_id)
        if wait_sec > 0:
            await callback.answer(
                f"Подождите {wait_sec:.0f} сек. перед следующей загрузкой.",
                show_alert=False,
            )
            return

        ref = audio_cache.get(key)
        if ref is None and key.startswith("id:"):
            # Recover seamlessly after container restart by re-fetching metadata using video_id
            video_id = key[3:]
            await callback.answer("🎵 Загружаю аудиодорожку...")
            try:
                media = await tiktok_service.fetch_media_by_id(video_id)
                if media.music_url:
                    ref = AudioTrackRef(
                        music_url=media.music_url,
                        title=media.music_title or media.title[:60] or "TikTok Audio",
                        performer=media.music_author or media.author.display_name,
                        video_id=media.video_id,
                    )
                    audio_cache.put(ref)
            except Exception as exc:
                logger.warning("Failed to refresh audio metadata for video_id=%s: %s", video_id, exc)
        else:
            if ref is not None:
                await callback.answer("🎵 Загружаю аудиодорожку...")

        if ref is None:
            await callback.answer(
                "Ссылка на аудио устарела. Отправьте ссылку на видео ещё раз.",
                show_alert=True,
            )
            return

        chat = callback.message.chat if callback.message else None
        bot = callback.bot
        if chat is None or bot is None:
            return

        try:
            await bot.send_chat_action(chat.id, ChatAction.UPLOAD_DOCUMENT)
        except Exception:
            pass

        reply_params = (
            ReplyParameters(
                message_id=callback.message.message_id,
                allow_sending_without_reply=True,
            )
            if callback.message
            else None
        )

        try:
            with tempfile.TemporaryDirectory(prefix="ttbot_aud_") as tmp_dir:
                downloaded = await tiktok_service.download_audio(
                    ref.music_url,
                    Path(tmp_dir),
                    title=ref.title,
                    performer=ref.performer,
                )
                await bot.send_audio(
                    chat_id=chat.id,
                    audio=FSInputFile(downloaded.file_path),
                    title=downloaded.title,
                    performer=downloaded.performer,
                    reply_parameters=reply_params,
                )
        except FileTooLargeError:
            await bot.send_message(
                chat_id=chat.id,
                text="⚠️ Аудиофайл превышает ограничение Telegram (50 МБ).",
            )
        except Exception as exc:
            logger.exception("Error downloading/sending audio: %s", exc)
            await bot.send_message(
                chat_id=chat.id,
                text="❌ Не удалось скачать аудиодорожку. Попробуйте повторить позже.",
            )

    @router.message(F.text | F.caption)
    async def handle_message(message: Message) -> None:
        raw_text = message.text or message.caption or ""
        entity_urls = _extract_entity_urls(message)
        urls = extract_tiktok_urls(
            raw_text,
            entity_urls=entity_urls,
            max_links=max_links_per_message,
        )

        is_private = message.chat.type == ChatType.PRIVATE

        if not urls:
            if not is_private:
                return
            if has_any_tiktok_domain(raw_text, entity_urls=entity_urls):
                await message.reply(
                    "⚠️ Похоже, это ссылка на профиль или главную страницу TikTok.\n"
                    "Пришлите ссылку на конкретное видео или фото-пост."
                )
            else:
                await message.reply(
                    "📎 Отправьте ссылку на видео или фото-пост из TikTok — я скачаю медиа без водяного знака.\n"
                    "Команды: /help • /settings"
                )
            return

        user_id = message.from_user.id if message.from_user else message.chat.id
        wait_sec = cooldown_tracker.check_and_touch(user_id)
        if wait_sec > 0:
            if is_private:
                await message.reply(
                    f"⏳ Слишком частые запросы. Подождите {max(1, int(wait_sec + 0.5))} сек. и отправьте снова."
                )
            return

        settings = settings_store.get(user_id)
        for index, url in enumerate(urls, start=1):
            prefix = f"({index}/{len(urls)}) " if len(urls) > 1 else ""
            await _process_single_url(
                message=message,
                url=url,
                prefix=prefix,
                settings=settings,
                tiktok_service=tiktok_service,
                audio_cache=audio_cache,
            )

    return router


async def _process_single_url(
    *,
    message: Message,
    url: str,
    prefix: str,
    settings: UserSettings,
    tiktok_service: TikTokService,
    audio_cache: AudioCache,
) -> None:
    status_msg: Message | None = None
    reply_params = ReplyParameters(
        message_id=message.message_id,
        allow_sending_without_reply=True,
    )
    try:
        status_msg = await message.answer(
            f"⏳ {prefix}Получаю данные из TikTok...",
            reply_parameters=reply_params,
        )
    except Exception:
        pass

    try:
        media = await tiktok_service.fetch_media(url)
        audio_key = _register_audio_key(media, settings, audio_cache)

        with tempfile.TemporaryDirectory(prefix="ttbot_") as tmp_dir:
            tmp_path = Path(tmp_dir)

            if media.media_type == MediaType.PHOTO_SLIDESHOW:
                await _safe_edit_status(
                    status_msg,
                    f"🖼 {prefix}Скачиваю фото ({len(media.images)} шт.)...",
                )
                if message.bot:
                    try:
                        await message.bot.send_chat_action(message.chat.id, ChatAction.UPLOAD_PHOTO)
                    except Exception:
                        pass

                downloaded_photos = await tiktok_service.download_photos(media, tmp_path)
                caption = build_caption(
                    media,
                    show_caption=settings.show_caption,
                    photo_count=len(downloaded_photos.file_paths),
                )

                if len(downloaded_photos.file_paths) == 1:
                    await message.answer_photo(
                        photo=FSInputFile(downloaded_photos.file_paths[0]),
                        caption=caption,
                        reply_markup=build_media_keyboard(audio_key),
                        reply_parameters=reply_params,
                    )
                else:
                    paths = downloaded_photos.file_paths
                    for batch_idx in range(0, len(paths), MAX_MEDIA_GROUP_SIZE):
                        batch = paths[batch_idx : batch_idx + MAX_MEDIA_GROUP_SIZE]
                        batch_caption = caption if batch_idx == 0 else None

                        if len(batch) == 1:
                            await message.answer_photo(
                                photo=FSInputFile(batch[0]),
                                caption=batch_caption,
                                reply_parameters=reply_params if batch_idx == 0 else None,
                            )
                        else:
                            media_group = [
                                InputMediaPhoto(
                                    media=FSInputFile(p),
                                    caption=batch_caption if i == 0 else None,
                                )
                                for i, p in enumerate(batch)
                            ]
                            await message.answer_media_group(
                                media=media_group,
                                reply_parameters=reply_params if batch_idx == 0 else None,
                            )

                        if batch_idx + MAX_MEDIA_GROUP_SIZE < len(paths):
                            await asyncio.sleep(0.5)

                    if audio_key:
                        await message.answer(
                            "🎵 Вы также можете скачать оригинальный звук из этого фото-поста:",
                            reply_markup=build_media_keyboard(audio_key),
                            reply_parameters=reply_params,
                        )
            else:
                await _safe_edit_status(
                    status_msg,
                    f"⬇️ {prefix}Скачиваю видео без водяного знака...",
                )
                if message.bot:
                    try:
                        await message.bot.send_chat_action(message.chat.id, ChatAction.UPLOAD_VIDEO)
                    except Exception:
                        pass

                downloaded_video = await tiktok_service.download_video(
                    media,
                    tmp_path,
                    prefer_hd=settings.prefer_hd,
                )
                caption = build_caption(
                    media,
                    show_caption=settings.show_caption,
                    is_hd=downloaded_video.is_hd,
                    used_quality_fallback=downloaded_video.used_quality_fallback,
                )

                thumb = (
                    FSInputFile(downloaded_video.thumbnail_path)
                    if downloaded_video.thumbnail_path
                    else None
                )

                await message.answer_video(
                    video=FSInputFile(downloaded_video.file_path),
                    thumbnail=thumb,
                    duration=media.duration,
                    width=media.width,
                    height=media.height,
                    supports_streaming=True,
                    caption=caption,
                    reply_markup=build_media_keyboard(audio_key),
                    reply_parameters=reply_params,
                )

        await _safe_delete_message(status_msg)

    except FileTooLargeError as exc:
        await _safe_delete_message(status_msg)
        size_mb = (
            f" ({exc.size_bytes / (1024 * 1024):.1f} МБ)"
            if exc.size_bytes
            else ""
        )
        direct_url = exc.direct_url or (exc.media.best_direct_video_url if exc.media else None)
        audio_key = (
            _register_audio_key(exc.media, settings, audio_cache)
            if exc.media is not None
            else None
        )
        if direct_url:
            await message.answer(
                f"📦 {prefix}Видео{size_mb} превышает лимит Telegram (50 МБ), "
                "поэтому его нельзя отправить файлом прямо в чат.\n\n"
                "Вы можете скачать его без водяного знака по прямой кнопке ниже:",
                reply_markup=build_direct_link_keyboard(direct_url, audio_key=audio_key),
                reply_parameters=reply_params,
            )
        else:
            await message.answer(
                f"📦 {prefix}Видео{size_mb} превышает лимит Telegram (50 МБ).",
                reply_parameters=reply_params,
            )

    except TelegramEntityTooLarge:
        await _safe_delete_message(status_msg)
        await message.answer(
            f"📦 {prefix}Файл оказался слишком большим для отправки через Telegram (лимит 50 МБ).",
            reply_parameters=reply_params,
        )

    except TikTokUnavailableError as exc:
        await _safe_delete_message(status_msg)
        await message.answer(f"⚠️ {prefix}{exc}", reply_parameters=reply_params)

    except TikTokDownloadError as exc:
        await _safe_delete_message(status_msg)
        await message.answer(f"❌ {prefix}{exc}", reply_parameters=reply_params)

    except Exception as exc:
        logger.exception("Unhandled error while processing TikTok URL %s: %s", url, exc)
        await _safe_delete_message(status_msg)
        await message.answer(
            f"❌ {prefix}Произошла непредвиденная ошибка при обработке ссылки. Попробуйте ещё раз чуть позже.",
            reply_parameters=reply_params,
        )
