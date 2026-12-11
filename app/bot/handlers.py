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
    InputMediaVideo,
    Message,
    ReplyParameters,
)

from app.bot.keyboards import (
    build_direct_link_keyboard,
    build_media_keyboard,
    build_settings_keyboard,
    build_youtube_fallback_keyboard,
)
from app.bot.storage import (
    AudioCache,
    AudioTrackRef,
    CooldownTracker,
    UserSettings,
    UserSettingsStore,
)
from app.services.downloader import MediaDownloader
from app.services.models import (
    FileTooLargeError,
    MediaAuthRequiredError,
    MediaDownloadError,
    MediaItem,
    MediaType,
    MediaUnavailableError,
    Platform,
    YouTubeFallbackCardError,
)
from app.services.url_parser import (
    ParsedMediaUrl,
    detect_unsupported_platform_url,
    extract_media_urls,
)

logger = logging.getLogger(__name__)

TELEGRAM_CAPTION_LIMIT = 1024
MAX_MEDIA_GROUP_SIZE = 10

START_TEXT = (
    "👋 <b>Привет! Я бот для скачивания видео, фото и музыки из TikTok, Instagram и YouTube.</b>\n\n"
    "Просто отправь мне ссылку — я загружу медиа в высоком качестве (из TikTok — без водяного знака) "
    "и приложу кнопку для скачивания аудиодорожки (MP3).\n\n"
    "<b>Что я умею:</b>\n"
    "• 🎬 <b>TikTok:</b> видео без водяного знака (HD/SD), фото-слайд-шоу и MP3-звук\n"
    "• 📸 <b>Instagram:</b> Reels, видео, фото-посты, карусели (фото + видео) и MP3-звук\n"
    "• ▶️ <b>YouTube:</b> видео и Shorts в лучшем качестве до 50 МБ, а также MP3-аудио\n"
    "• 🔗 Распознаю любые ссылки (включая короткие и встроенные в текст, до 3 ссылок в сообщении)\n"
    "• 👥 Работаю как в личных сообщениях, так и в групповых чатах\n\n"
    "Используй /settings для настройки качества и подписей или /help для подробной справки."
)

HELP_TEXT = (
    "📖 <b>Справка по использованию бота</b>\n\n"
    "<b>1. Как скачать медиа:</b>\n"
    "Скопируй ссылку на публикацию в TikTok, Instagram или YouTube и отправь её в этот чат.\n"
    "Можно вставлять вместе с обычным текстом или отправить до 3 ссылок в одном сообщении.\n\n"
    "<b>2. Поддерживаемые ссылки:</b>\n"
    "• <b>TikTok:</b> <code>tiktok.com/@user/video/...</code>, <code>/photo/...</code>, "
    "<code>vm.tiktok.com/...</code>, <code>vt.tiktok.com/...</code>, <code>tiktok.com/t/...</code>\n"
    "• <b>Instagram:</b> <code>instagram.com/reel/...</code>, <code>/reels/...</code>, "
    "<code>/p/...</code>, <code>/tv/...</code>, <code>/share/...</code>, <code>instagr.am/...</code>\n"
    "• <b>YouTube:</b> <code>youtube.com/watch?v=...</code>, <code>youtu.be/...</code>, "
    "<code>youtube.com/shorts/...</code>, <code>music.youtube.com/...</code>\n\n"
    "<b>3. Аудиодорожка (MP3):</b>\n"
    "Под каждым видео, YouTube-роликом, Reel или слайд-шоу TikTok есть кнопка "
    "<b>«🎵 Скачать аудио (MP3)»</b> — нажми её, чтобы получить звук отдельным аудиофайлом.\n\n"
    "<b>4. Большие файлы (> 50 МБ):</b>\n"
    "Если HD-видео превышает лимит Telegram (50 МБ), бот автоматически подберёт оптимальное качество "
    "(например, 720p → 480p → 360p). Если ролик слишком длинный даже в минимальном качестве, "
    "бот предложит скачать <b>MP3-аудио</b> или открыть видео по прямой ссылке.\n\n"
    "<b>5. Работа в группах и настройки:</b>\n"
    "В групповых чатах бот отвечает только на сообщения со ссылками и команды, не мешая переписке.\n"
    "Персональные параметры (HD/Стандарт, подпись, кнопка MP3) настраиваются через /settings."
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
    hours, rem = divmod(seconds, 3600)
    mins, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"


def build_caption(
    media: MediaItem,
    *,
    show_caption: bool,
    is_hd: bool = False,
    used_quality_fallback: bool = False,
    quality_label: str | None = None,
    photo_count: int | None = None,
    carousel_count: int | None = None,
) -> str | None:
    if not show_caption:
        return None

    lines: list[str] = []

    author_line = f"👤 <b>{html.escape(media.author.display_name)}</b>"
    if media.media_type == MediaType.VIDEO:
        badge = quality_label or ("HD" if is_hd else "SD")
        if media.platform is Platform.TIKTOK:
            author_line += f" • <code>{html.escape(badge)}</code>"
        else:
            author_line += f" • {media.platform.label} <code>{html.escape(badge)}</code>"
    elif photo_count:
        prefix = f"{media.platform.label} • " if media.platform is not Platform.TIKTOK else ""
        author_line += f" • {prefix}🖼 {photo_count} фото"
    elif carousel_count:
        author_line += f" • {media.platform.label} • 🎞 {carousel_count} медиа"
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
        if media.platform is Platform.TIKTOK:
            lines.append(
                "<i>ℹ️ HD-версия превышала лимит Telegram (50 МБ), отправлено стандартное качество без водяного знака.</i>"
            )
        else:
            lines.append(
                "<i>ℹ️ Максимальное качество превышало лимит Telegram (50 МБ), автоматически выбрано подходящее разрешение.</i>"
            )

    header = "\n".join(lines)

    title = (media.title or "").strip()
    if not title:
        return header[:TELEGRAM_CAPTION_LIMIT]

    escaped_title = html.escape(title)
    remaining = TELEGRAM_CAPTION_LIMIT - len(header) - 2  # "\n\n"
    if remaining <= 20:
        return header[:TELEGRAM_CAPTION_LIMIT]

    if len(escaped_title) > remaining:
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
    media: MediaItem,
    settings: UserSettings,
    audio_cache: AudioCache,
    *,
    force: bool = False,
) -> str | None:
    if not force and not settings.show_audio_button:
        return None
    if not media.has_audio:
        return None
    ref = AudioTrackRef(
        music_url=media.music_url,
        title=media.music_title or media.title[:60] or f"{media.platform.label} Audio",
        performer=media.music_author or media.author.display_name,
        video_id=media.video_id,
        platform=media.platform,
        source_url=media.source_url,
    )
    return audio_cache.put(ref)


def _fetch_status_text(platform: Platform, prefix: str) -> str:
    if platform is Platform.INSTAGRAM:
        return f"⏳ {prefix}Получаю публикацию из Instagram..."
    if platform is Platform.YOUTUBE:
        return f"⏳ {prefix}Получаю данные видео с YouTube..."
    return f"⏳ {prefix}Получаю данные из TikTok..."


def _video_download_status_text(platform: Platform, prefix: str) -> str:
    if platform is Platform.TIKTOK:
        return f"⬇️ {prefix}Скачиваю видео без водяного знака..."
    if platform is Platform.INSTAGRAM:
        return f"⬇️ {prefix}Скачиваю видео из Instagram..."
    return f"⬇️ {prefix}Скачиваю видео с YouTube..."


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
    downloader: MediaDownloader,
    settings_store: UserSettingsStore,
    audio_cache: AudioCache,
    cooldown_tracker: CooldownTracker,
    max_links_per_message: int = 3,
) -> Router:
    router = Router(name="media_downloader_bot")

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
        if ref is None and key.startswith(("tt:", "id:", "yt:", "ig:")):
            # Recover seamlessly after container restart using platform-prefixed video ID / shortcode
            await callback.answer("🎵 Извлекаю аудиодорожку...")
            try:
                media = await downloader.fetch_media_by_audio_key(key)
                if media and media.has_audio:
                    ref = AudioTrackRef(
                        music_url=media.music_url,
                        title=media.music_title or media.title[:60] or f"{media.platform.label} Audio",
                        performer=media.music_author or media.author.display_name,
                        video_id=media.video_id,
                        platform=media.platform,
                        source_url=media.source_url,
                    )
                    audio_cache.put(ref)
            except Exception as exc:
                logger.warning("Failed to refresh audio metadata for key=%s: %s", key, exc)
        elif ref is not None:
            await callback.answer("🎵 Загружаю аудиодорожку...")

        if ref is None:
            await callback.answer(
                "Ссылка на аудио устарела. Отправьте ссылку на публикацию ещё раз.",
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
                downloaded = await downloader.download_audio(
                    platform=ref.platform,
                    source_url=ref.source_url,
                    dest_dir=Path(tmp_dir),
                    music_url=ref.music_url,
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
        except (MediaUnavailableError, MediaAuthRequiredError) as exc:
            await bot.send_message(chat_id=chat.id, text=f"⚠️ {exc}")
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
        parsed_urls = extract_media_urls(
            raw_text,
            entity_urls=entity_urls,
            max_links=max_links_per_message,
        )

        is_private = message.chat.type == ChatType.PRIVATE

        if not parsed_urls:
            if not is_private:
                return
            unsupported_platform = detect_unsupported_platform_url(
                raw_text, entity_urls=entity_urls
            )
            if unsupported_platform is not None:
                await message.reply(
                    f"⚠️ Похоже, это ссылка на профиль, канал или главную страницу {unsupported_platform.label}.\n"
                    "Пришлите ссылку на конкретное видео, Reel, Shorts или фото-пост."
                )
            else:
                await message.reply(
                    "📎 Отправьте ссылку на видео или пост из <b>TikTok</b>, <b>Instagram</b> или <b>YouTube</b> — "
                    "я загружу медиа прямо в чат.\nКоманды: /help • /settings"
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
        for index, parsed in enumerate(parsed_urls, start=1):
            prefix = f"({index}/{len(parsed_urls)}) " if len(parsed_urls) > 1 else ""
            await _process_single_url(
                message=message,
                parsed=parsed,
                prefix=prefix,
                settings=settings,
                downloader=downloader,
                audio_cache=audio_cache,
            )

    return router


async def _process_single_url(
    *,
    message: Message,
    parsed: ParsedMediaUrl,
    prefix: str,
    settings: UserSettings,
    downloader: MediaDownloader,
    audio_cache: AudioCache,
) -> None:
    status_msg: Message | None = None
    reply_params = ReplyParameters(
        message_id=message.message_id,
        allow_sending_without_reply=True,
    )
    try:
        status_msg = await message.answer(
            _fetch_status_text(parsed.platform, prefix),
            reply_parameters=reply_params,
        )
    except Exception:
        pass

    try:
        media = await downloader.fetch_media(parsed)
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

                downloaded_photos = await downloader.download_photos(media, tmp_path)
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

            elif media.media_type == MediaType.MIXED_CAROUSEL:
                await _safe_edit_status(
                    status_msg,
                    f"🎞 {prefix}Скачиваю карусель из {media.platform.label} ({len(media.carousel_slides)} медиа)...",
                )
                if message.bot:
                    try:
                        await message.bot.send_chat_action(message.chat.id, ChatAction.UPLOAD_VIDEO)
                    except Exception:
                        pass

                downloaded_carousel = await downloader.download_carousel(media, tmp_path)
                items = downloaded_carousel.items
                caption = build_caption(
                    media,
                    show_caption=settings.show_caption,
                    carousel_count=len(items),
                )

                if len(items) == 1:
                    single = items[0]
                    if single.is_video:
                        thumb = FSInputFile(single.thumbnail_path) if single.thumbnail_path else None
                        await message.answer_video(
                            video=FSInputFile(single.file_path),
                            thumbnail=thumb,
                            duration=single.duration,
                            width=single.width,
                            height=single.height,
                            supports_streaming=True,
                            caption=caption,
                            reply_markup=build_media_keyboard(audio_key),
                            reply_parameters=reply_params,
                        )
                    else:
                        await message.answer_photo(
                            photo=FSInputFile(single.file_path),
                            caption=caption,
                            reply_parameters=reply_params,
                        )
                else:
                    for batch_idx in range(0, len(items), MAX_MEDIA_GROUP_SIZE):
                        batch = items[batch_idx : batch_idx + MAX_MEDIA_GROUP_SIZE]
                        batch_caption = caption if batch_idx == 0 else None

                        if len(batch) == 1:
                            only = batch[0]
                            if only.is_video:
                                await message.answer_video(
                                    video=FSInputFile(only.file_path),
                                    supports_streaming=True,
                                    caption=batch_caption,
                                    reply_parameters=reply_params if batch_idx == 0 else None,
                                )
                            else:
                                await message.answer_photo(
                                    photo=FSInputFile(only.file_path),
                                    caption=batch_caption,
                                    reply_parameters=reply_params if batch_idx == 0 else None,
                                )
                        else:
                            media_group: list[InputMediaPhoto | InputMediaVideo] = []
                            for i, item in enumerate(batch):
                                item_caption = batch_caption if i == 0 else None
                                if item.is_video:
                                    media_group.append(
                                        InputMediaVideo(
                                            media=FSInputFile(item.file_path),
                                            thumbnail=(
                                                FSInputFile(item.thumbnail_path)
                                                if item.thumbnail_path
                                                else None
                                            ),
                                            duration=item.duration,
                                            width=item.width,
                                            height=item.height,
                                            supports_streaming=True,
                                            caption=item_caption,
                                        )
                                    )
                                else:
                                    media_group.append(
                                        InputMediaPhoto(
                                            media=FSInputFile(item.file_path),
                                            caption=item_caption,
                                        )
                                    )
                            await message.answer_media_group(
                                media=media_group,
                                reply_parameters=reply_params if batch_idx == 0 else None,
                            )

                        if batch_idx + MAX_MEDIA_GROUP_SIZE < len(items):
                            await asyncio.sleep(0.5)

            else:
                await _safe_edit_status(
                    status_msg,
                    _video_download_status_text(media.platform, prefix),
                )
                if message.bot:
                    try:
                        await message.bot.send_chat_action(message.chat.id, ChatAction.UPLOAD_VIDEO)
                    except Exception:
                        pass

                downloaded_video = await downloader.download_video(
                    media,
                    tmp_path,
                    prefer_hd=settings.prefer_hd,
                )
                caption = build_caption(
                    media,
                    show_caption=settings.show_caption,
                    is_hd=downloaded_video.is_hd,
                    used_quality_fallback=downloaded_video.used_quality_fallback,
                    quality_label=downloaded_video.quality_label,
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
        fallback_audio_key = (
            _register_audio_key(
                exc.media,
                settings,
                audio_cache,
                force=exc.can_fallback_audio,
            )
            if exc.media is not None
            else None
        )

        is_webpage_link = bool(
            exc.media and exc.media.platform in {Platform.YOUTUBE, Platform.INSTAGRAM}
        )
        link_text = (
            f"🔗 Открыть в {exc.media.platform.label}"
            if is_webpage_link and exc.media
            else "⬇️ Скачать видео по прямой ссылке"
        )
        audio_text = (
            "🎵 Скачать только аудио (MP3)"
            if exc.can_fallback_audio
            else "🎵 Скачать аудио (MP3)"
        )
        keyboard = build_direct_link_keyboard(
            direct_url,
            audio_key=fallback_audio_key,
            link_text=link_text,
            audio_text=audio_text,
        )

        if exc.can_fallback_audio and fallback_audio_key:
            text = (
                f"📦 {prefix}Видео{size_mb} превышает лимит Telegram (50 МБ), "
                "поэтому его нельзя отправить видеофайлом прямо в чат.\n\n"
                "Вы можете скачать аудиодорожку (MP3) или открыть ролик по кнопке ниже:"
            )
        elif direct_url:
            text = (
                f"📦 {prefix}Видео{size_mb} превышает лимит Telegram (50 МБ), "
                "поэтому его нельзя отправить файлом прямо в чат.\n\n"
                "Вы можете открыть или скачать его по кнопке ниже:"
            )
        else:
            text = f"📦 {prefix}Видео{size_mb} превышает лимит Telegram (50 МБ)."

        await message.answer(
            text,
            reply_markup=keyboard,
            reply_parameters=reply_params,
        )

    except TelegramEntityTooLarge:
        await _safe_delete_message(status_msg)
        await message.answer(
            f"📦 {prefix}Файл оказался слишком большим для отправки через Telegram (лимит 50 МБ).",
            reply_parameters=reply_params,
        )

    except YouTubeFallbackCardError as exc:
        await _safe_delete_message(status_msg)
        caption = (
            f"🎬 <b>{html.escape(exc.title)}</b>\n"
            f"👤 {html.escape(exc.author_name)} • YouTube\n\n"
            f"ℹ️ {prefix}{html.escape(str(exc))}"
        )[:TELEGRAM_CAPTION_LIMIT]
        keyboard = build_youtube_fallback_keyboard(exc.video_url)
        if exc.thumbnail_url:
            try:
                await message.answer_photo(
                    photo=exc.thumbnail_url,
                    caption=caption,
                    reply_markup=keyboard,
                    reply_parameters=reply_params,
                )
                return
            except Exception as photo_exc:
                logger.debug("Could not send YouTube fallback card photo: %s", photo_exc)
        await message.answer(
            caption,
            reply_markup=keyboard,
            reply_parameters=reply_params,
        )

    except MediaAuthRequiredError as exc:
        await _safe_delete_message(status_msg)
        await message.answer(f"🔒 {prefix}{exc}", reply_parameters=reply_params)

    except MediaUnavailableError as exc:
        await _safe_delete_message(status_msg)
        await message.answer(f"⚠️ {prefix}{exc}", reply_parameters=reply_params)

    except MediaDownloadError as exc:
        await _safe_delete_message(status_msg)
        await message.answer(f"❌ {prefix}{exc}", reply_parameters=reply_params)

    except Exception as exc:
        logger.exception("Unhandled error while processing URL %s: %s", parsed.url, exc)
        await _safe_delete_message(status_msg)
        await message.answer(
            f"❌ {prefix}Произошла непредвиденная ошибка при обработке ссылки. Попробуйте ещё раз чуть позже.",
            reply_parameters=reply_params,
        )
