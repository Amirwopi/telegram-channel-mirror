"""Optimized multi-pair Telegram mirror engine tuned for video/photo cloning and 24/7 tracking."""

from __future__ import annotations

import asyncio
import copy
import logging
import mimetypes
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.database import Database
from app.rate_limiter import RateLimiter
from app.telegram_auth import TelegramSessionManager
from app.zip_media import PreparedMedia, extract_and_prepare_zip_media, is_zip_message

log = logging.getLogger("mirror.engine")

tg_events: Optional[Any] = None
tg_types: Optional[Any] = None

try:
    from telethon import events as _tg_events
    from telethon.tl import types as _tg_types

    tg_events = _tg_events
    tg_types = _tg_types
except ImportError:  # pragma: no cover
    pass


# ----------------------------------------------------------------------
# Pure helper functions (media classification, filtering, transforms)
# ----------------------------------------------------------------------


def is_real_media(media: Any) -> bool:
    """Return True if media is sendable media (excluding link previews & empty placeholders)."""
    if media is None:
        return False
    cls_name = type(media).__name__
    if cls_name in {"MessageMediaWebPage", "MessageMediaEmpty"}:
        return False
    if tg_types is not None and isinstance(
        media, (tg_types.MessageMediaWebPage, tg_types.MessageMediaEmpty)
    ):
        return False
    return True


def has_webpage_preview(media: Any) -> bool:
    if media is None:
        return False
    if type(media).__name__ == "MessageMediaWebPage":
        return True
    return bool(
        tg_types is not None and isinstance(media, tg_types.MessageMediaWebPage)
    )


def classify_message_media(message: Any) -> str:
    """
    Accurately classify a Telegram message for video/photo/zip-aware cloning & telemetry.

    Returns one of: 'service' | 'zip' | 'video' | 'photo' | 'document' | 'text' | 'empty'
    """
    if getattr(message, "action", None) is not None:
        return "service"

    text = getattr(message, "message", None) or ""
    media = getattr(message, "media", None)

    if not is_real_media(media):
        return "text" if (text or media is not None) else "empty"

    if is_zip_message(message):
        return "zip"

    # Explicit Telethon properties
    if (
        getattr(message, "video", None) is not None
        or getattr(message, "gif", None) is not None
        or getattr(message, "video_note", None) is not None
    ):
        return "video"

    if getattr(message, "photo", None) is not None:
        return "photo"

    # MIME type inspection (Telethon Message.file or raw Document)
    file_obj = getattr(message, "file", None)
    mime = str(getattr(file_obj, "mime_type", "") or "").lower()
    if not mime:
        doc = getattr(media, "document", None)
        mime = str(getattr(doc, "mime_type", "") or "").lower()

    if mime.startswith("video/"):
        return "video"
    if mime.startswith("image/"):
        return "photo"

    # Fallback on class name (covers TL MessageMediaPhoto & unit-test fakes)
    media_cls = type(media).__name__.lower()
    if "video" in media_cls:
        return "video"
    if "photo" in media_cls or "image" in media_cls:
        return "photo"

    return "document"


def parse_keywords(raw: str) -> List[str]:
    if not raw:
        return []
    tokens: List[str] = []
    for line in raw.replace("،", ",").splitlines():
        for part in line.split(","):
            cleaned = part.strip().lower()
            if cleaned:
                tokens.append(cleaned)
    return tokens


def utf16_len(text: str) -> int:
    """Return Telegram UTF-16 code unit length used for formatting entity offsets."""
    return len(text.encode("utf-16-le")) // 2


def evaluate_message_filters(
    pair: Dict[str, Any],
    text: str,
    media_kind: str,
    album_kinds: Optional[Sequence[str]] = None,
) -> Optional[str]:
    """Return a skip reason string if the message/album should be skipped, or None if allowed."""
    media_filter = pair.get("media_filter", "all")
    kinds = set(album_kinds) if album_kinds else {media_kind}
    has_any_media = bool(kinds - {"text", "empty", "service"})

    if media_filter == "text_only" and has_any_media:
        return "فیلتر: فقط پیام‌های متنی"
    if media_filter == "media_only" and not has_any_media:
        return "فیلتر: فقط پیام‌های رسانه‌ای"
    if media_filter == "video_photo" and not (kinds & {"video", "photo"}):
        return "فیلتر: فقط ویدیو و عکس"
    if media_filter == "video_only" and "video" not in kinds:
        return "فیلتر: فقط ویدیو"
    if media_filter == "photo_only" and "photo" not in kinds:
        return "فیلتر: فقط عکس"
    if media_filter == "zip_media" and "zip" not in kinds:
        return "فیلتر: فقط فایل‌های زیپ (استخراج ویدیو/عکس)"

    lowered = (text or "").lower()
    include_kw = parse_keywords(pair.get("include_keywords", ""))
    if include_kw and not any(kw in lowered for kw in include_kw):
        return "فیلتر: فاقد کلمه کلیدی مجاز"

    exclude_kw = parse_keywords(pair.get("exclude_keywords", ""))
    for kw in exclude_kw:
        if kw in lowered:
            return f"فیلتر: شامل کلمه مسدود ({kw})"

    return None


def has_text_transforms(pair: Dict[str, Any]) -> bool:
    return bool(
        pair.get("text_prefix") or pair.get("text_suffix") or pair.get("replace_rules")
    )


def apply_text_transforms(
    text: str,
    entities: Optional[List[Any]],
    pair: Dict[str, Any],
) -> Tuple[str, Optional[List[Any]], bool]:
    """Apply replace rules, prefix, and suffix while preserving UTF-16 entity offsets when safe."""
    original = text or ""
    prefix = pair.get("text_prefix") or ""
    suffix = pair.get("text_suffix") or ""
    replace_rules = pair.get("replace_rules") or []

    if not prefix and not suffix and not replace_rules:
        return original, entities, False

    transformed = original
    replaced = False
    for rule in replace_rules:
        find_str = rule.get("find", "") if isinstance(rule, dict) else ""
        replace_str = rule.get("replace", "") if isinstance(rule, dict) else ""
        if find_str and find_str in transformed:
            transformed = transformed.replace(find_str, replace_str)
            replaced = True

    final_text = f"{prefix}{transformed}{suffix}"
    if final_text == original and not replaced:
        return original, entities, False

    if replaced:
        return final_text, None, True

    if entities:
        shift = utf16_len(prefix)
        adjusted: List[Any] = []
        for ent in entities:
            cloned = copy.copy(ent)
            if hasattr(cloned, "offset") and isinstance(cloned.offset, int):
                cloned.offset += shift
            adjusted.append(cloned)
        return final_text, adjusted, True

    return final_text, None, True


def classify_error(exc: Exception) -> Tuple[Optional[int], bool, bool, str]:
    """
    Classify a Telethon/runtime exception.

    Returns (wait_seconds_or_None, is_file_ref_expired, is_protected_restricted, concise_reason).
    """
    exc_name = type(exc).__name__
    lowered = exc_name.lower()

    wait_seconds = getattr(exc, "seconds", None)
    if wait_seconds is not None and (
        "floodwait" in lowered or "slowmodewait" in lowered
    ):
        return (
            max(1, int(wait_seconds)) + 1,
            False,
            False,
            f"{exc_name}: wait {wait_seconds}s",
        )

    if (
        "filereferenceexpired" in lowered
        or "file_reference_expired" in str(exc).lower()
    ):
        return None, True, False, "FileReferenceExpiredError"

    is_restricted = "forwardsrestricted" in lowered or "protected" in str(exc).lower()
    if is_restricted:
        return (
            None,
            False,
            True,
            "کانال مبدا محدودیت فوروارد/ذخیره دارد و دانلود یا آپلود مجدد ممکن نشد.",
        )

    return None, False, False, f"{exc_name}: {exc}"[:1000]


_UNSAFE_FILENAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def is_forwards_restricted_source(source_entity: Any, message: Any) -> bool:
    """Return True when the source channel or message disables forwarding."""
    return bool(
        getattr(source_entity, "noforwards", False)
        or getattr(message, "noforwards", False)
    )


def guess_media_filename(message: Any, media_kind: str, msg_id: int) -> str:
    """Choose a safe local filename with the right extension so Telegram keeps native media types."""
    file_obj = getattr(message, "file", None)
    raw_name = str(getattr(file_obj, "name", "") or "")
    candidate = Path(raw_name.replace("\\", "/")).name
    candidate = _UNSAFE_FILENAME_RE.sub("_", candidate).strip(" .")
    if candidate and Path(candidate).suffix:
        return candidate

    suffix = ""
    mime = str(getattr(file_obj, "mime_type", "") or "").lower()
    if not mime:
        doc = getattr(getattr(message, "media", None), "document", None)
        mime = str(getattr(doc, "mime_type", "") or "").lower()
    if mime:
        suffix = (mimetypes.guess_extension(mime) or "").lower()
    if suffix == ".jpe":
        suffix = ".jpg"
    if not suffix:
        suffix = {
            "photo": ".jpg",
            "video": ".mp4",
            "audio": ".mp3",
            "voice": ".ogg",
            "sticker": ".webp",
        }.get(media_kind, ".bin")
    return f"{msg_id}{suffix}"


def _extract_reupload_attributes(message: Any, media_kind: str) -> List[Any]:
    """Preserve video/audio document attributes when re-uploading downloaded media."""
    if tg_types is None:
        return []
    doc = getattr(getattr(message, "media", None), "document", None)
    attrs: List[Any] = []
    has_video_attr = False
    for attr in getattr(doc, "attributes", None) or []:
        if isinstance(attr, tg_types.DocumentAttributeVideo):
            cloned = copy.copy(attr)
            cloned.supports_streaming = True
            attrs.append(cloned)
            has_video_attr = True
        elif isinstance(attr, tg_types.DocumentAttributeAudio):
            attrs.append(copy.copy(attr))
        elif isinstance(attr, tg_types.DocumentAttributeAnimated):
            attrs.append(copy.copy(attr))

    if media_kind == "video" and not has_video_attr:
        vid = getattr(message, "video", None)
        duration = int(getattr(vid, "duration", 0) or 0)
        width = int(getattr(vid, "w", 0) or getattr(vid, "width", 0) or 0)
        height = int(getattr(vid, "h", 0) or getattr(vid, "height", 0) or 0)
        attrs.insert(
            0,
            tg_types.DocumentAttributeVideo(
                duration=duration,
                w=width,
                h=height,
                supports_streaming=True,
            ),
        )
    return attrs


def build_reupload_send_kwargs(
    message: Any,
    media_kind: str,
    caption: str,
    entities: Optional[List[Any]],
) -> Dict[str, Any]:
    """Build send_file() kwargs so downloaded media uploads natively (photo/video/audio/doc)."""
    kwargs: Dict[str, Any] = {
        "caption": caption or None,
        "parse_mode": None,
        "force_document": media_kind not in {"photo", "video"},
    }
    if caption and entities:
        kwargs["formatting_entities"] = entities

    doc = getattr(getattr(message, "media", None), "document", None)
    mime = str(getattr(doc, "mime_type", "") or "") or str(
        getattr(getattr(message, "file", None), "mime_type", "") or ""
    )
    if media_kind == "video":
        kwargs["supports_streaming"] = True
        kwargs["mime_type"] = mime or "video/mp4"
    elif media_kind == "document" and mime:
        kwargs["mime_type"] = mime

    attrs = _extract_reupload_attributes(message, media_kind)
    if attrs and media_kind != "photo":
        kwargs["attributes"] = attrs
    return kwargs


# ----------------------------------------------------------------------
# Per-pair Runtime State & 24/7 Tracking Engine
# ----------------------------------------------------------------------


@dataclass
class PairRuntime:
    pair_id: int
    status: str = (
        "stopped"  # stopped | starting | syncing | live | waiting_flood | error
    )
    source_peer_id: Optional[int] = None
    destination_peer_id: Optional[int] = None
    source_entity: Any = None
    destination_entity: Any = None
    pair_key: str = ""
    last_error: str = ""
    sync_current_id: int = 0
    sync_target_id: int = 0
    sync_processed: int = 0
    flood_wait_until: float = 0.0
    last_activity_at: float = 0.0
    last_checked_at: float = 0.0
    restart_attempts: int = 0
    next_retry_at: float = 0.0
    queue: asyncio.Queue[List[Any]] = field(
        default_factory=lambda: asyncio.Queue(maxsize=2000)
    )
    task: Optional[asyncio.Task[None]] = None
    sync_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def to_dict(self) -> Dict[str, Any]:
        remaining_flood = (
            max(0, int(self.flood_wait_until - time.time()))
            if self.flood_wait_until
            else 0
        )
        return {
            "pair_id": self.pair_id,
            "status": self.status,
            "pair_key": self.pair_key,
            "last_error": self.last_error,
            "queue_size": self.queue.qsize(),
            "sync_current_id": self.sync_current_id,
            "sync_target_id": self.sync_target_id,
            "sync_processed": self.sync_processed,
            "flood_wait_remaining": remaining_flood,
            "last_activity_at": int(self.last_activity_at)
            if self.last_activity_at
            else None,
            "last_checked_at": int(self.last_checked_at)
            if self.last_checked_at
            else None,
            "tracking_24_7": self.status in {"live", "syncing", "waiting_flood"},
        }


class MirrorEngine:
    """
    Coordinates multi-channel cloning with:
    - Instant live push updates (events.NewMessage + events.Album)
    - 24/7 self-healing watchdog (periodic gap catch-up + auto-reconnect + worker recovery)
    - Zero-bandwidth server-side video/photo cloning with automatic FileReferenceExpired refresh
    """

    def __init__(
        self,
        db: Database,
        tg_manager: TelegramSessionManager,
        rate_limiter: RateLimiter,
    ) -> None:
        self._db = db
        self._tg = tg_manager
        self._limiter = rate_limiter
        self._lock = asyncio.Lock()
        self._running = False
        self._started_at: Optional[float] = None
        self._runtimes: Dict[int, PairRuntime] = {}
        self._handlers_attached = False
        self._client_bound: Optional[Any] = None
        self._watchdog_task: Optional[asyncio.Task[None]] = None
        self._last_watchdog_sweep_at: Optional[float] = None

    @property
    def is_running(self) -> bool:
        return self._running

    def get_status(self) -> Dict[str, Any]:
        rate_snap = self._limiter.snapshot()
        runtime_cfg = self._db.get_runtime_settings()
        return {
            "running": self._running,
            "started_at": int(self._started_at) if self._started_at else None,
            "uptime_seconds": int(time.time() - self._started_at)
            if (self._running and self._started_at)
            else 0,
            "active_workers": sum(
                1
                for rt in self._runtimes.values()
                if rt.task is not None and not rt.task.done()
            ),
            "watchdog_active": bool(
                self._watchdog_task is not None and not self._watchdog_task.done()
            ),
            "track_interval_seconds": runtime_cfg["track_interval_seconds"],
            "last_watchdog_sweep_at": int(self._last_watchdog_sweep_at)
            if self._last_watchdog_sweep_at
            else None,
            "rate_limit": {
                "cooldown_seconds": rate_snap.cooldown_seconds,
                "max_per_minute": rate_snap.max_per_minute,
                "sent_last_minute": rate_snap.sent_last_minute,
                "next_available_in": rate_snap.next_available_in,
            },
            "pairs": {pid: rt.to_dict() for pid, rt in self._runtimes.items()},
        }

    def get_pair_runtime(self, pair_id: int) -> Dict[str, Any]:
        rt = self._runtimes.get(pair_id)
        if rt:
            return rt.to_dict()
        return PairRuntime(pair_id=pair_id).to_dict()

    async def start(self) -> Dict[str, Any]:
        async with self._lock:
            if not self._tg.is_authorized:
                await self._tg.connect()
            if not self._tg.is_authorized or self._tg.client is None:
                raise RuntimeError("حساب تلگرام هنوز متصل و احراز هویت نشده است.")

            self._attach_handlers_locked(self._tg.client)
            self._running = True
            if self._started_at is None:
                self._started_at = time.time()

            pairs = self._db.list_pairs()
            for pair in pairs:
                if pair["enabled"] and pair["id"] not in self._runtimes:
                    self._spawn_pair_worker_locked(pair["id"])

            if self._watchdog_task is None or self._watchdog_task.done():
                self._watchdog_task = asyncio.create_task(
                    self._watchdog_loop(),
                    name="mirror-24x7-watchdog",
                )

            log.info(
                "Mirror engine started (24/7 tracking active) with %d enabled pair(s).",
                sum(1 for p in pairs if p["enabled"]),
            )
            return self.get_status()

    async def stop(self) -> Dict[str, Any]:
        async with self._lock:
            self._running = False
            tasks: List[asyncio.Task[None]] = []
            if self._watchdog_task is not None and not self._watchdog_task.done():
                self._watchdog_task.cancel()
                tasks.append(self._watchdog_task)
            self._watchdog_task = None

            for rt in self._runtimes.values():
                if rt.task is not None and not rt.task.done():
                    rt.task.cancel()
                    tasks.append(rt.task)
                rt.status = "stopped"
                rt.flood_wait_until = 0.0

            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

            self._detach_handlers_locked()
            self._runtimes.clear()
            self._started_at = None
            log.info("Mirror engine stopped cleanly.")
            return self.get_status()

    async def reload_pair(self, pair_id: int) -> None:
        async with self._lock:
            await self._stop_pair_locked(pair_id)
            if not self._running or not self._tg.is_authorized:
                return
            pair = self._db.get_pair(pair_id)
            if pair and pair["enabled"]:
                self._spawn_pair_worker_locked(pair_id)

    async def trigger_sync(self, pair_id: int) -> Dict[str, Any]:
        pair = self._db.get_pair(pair_id)
        if not pair:
            raise ValueError("قانون آینه‌سازی پیدا نشد.")
        if not self._tg.is_authorized:
            raise RuntimeError("حساب تلگرام متصل نیست.")

        async with self._lock:
            if not self._running:
                self._attach_handlers_locked(self._tg.client)
                self._running = True
                self._started_at = time.time()
                if self._watchdog_task is None or self._watchdog_task.done():
                    self._watchdog_task = asyncio.create_task(
                        self._watchdog_loop(),
                        name="mirror-24x7-watchdog",
                    )

            await self._stop_pair_locked(pair_id)
            self._spawn_pair_worker_locked(pair_id, force_sync=True)
        return self.get_pair_runtime(pair_id)

    async def check_now_all(self) -> Dict[str, Any]:
        """Immediately sweep all active tracked pairs for missed or newly arrived posts."""
        if not self._tg.is_authorized:
            raise RuntimeError("حساب تلگرام متصل نیست.")
        if not self._running:
            await self.start()
            return {"checked": len(self._runtimes), "caught_up": 0}
        return await self._run_watchdog_sweep()

    async def retry_single_message(
        self, pair_id: int, source_message_id: int
    ) -> Dict[str, Any]:
        pair = self._db.get_pair(pair_id)
        if not pair:
            raise ValueError("قانون آینه‌سازی پیدا نشد.")
        if not self._tg.is_authorized or self._tg.client is None:
            raise RuntimeError("حساب تلگرام متصل نیست.")

        source_entity, source_peer_id, source_title = await self._tg.resolve_entity(
            pair["source_ref"]
        )
        dest_entity, dest_peer_id, dest_title = await self._tg.resolve_entity(
            pair["destination_ref"]
        )
        pair_key = self._db.update_pair_resolution(
            pair_id, source_peer_id, dest_peer_id, source_title, dest_title
        )

        msg = await self._tg.client.get_messages(source_entity, ids=source_message_id)
        if msg is None:
            raise ValueError(f"پیام شماره {source_message_id} در کانال مبدا پیدا نشد.")

        rt = self._runtimes.get(pair_id) or PairRuntime(
            pair_id=pair_id, pair_key=pair_key
        )
        status = await self._process_batch(
            pair=pair,
            runtime=rt,
            source_entity=source_entity,
            dest_entity=dest_entity,
            pair_key=pair_key,
            messages=[msg],
            force_retry=True,
        )
        return {
            "pair_id": pair_id,
            "source_message_id": source_message_id,
            "status": status,
        }

    async def retry_failed_for_pair(
        self, pair_id: int, limit: int = 100
    ) -> Dict[str, Any]:
        pair = self._db.get_pair(pair_id)
        if not pair:
            raise ValueError("قانون آینه‌سازی پیدا نشد.")
        if not self._tg.is_authorized or self._tg.client is None:
            raise RuntimeError("حساب تلگرام متصل نیست.")

        failed_ids = self._db.list_failed_message_ids(pair_id, limit=limit)
        if not failed_ids:
            return {
                "pair_id": pair_id,
                "attempted": 0,
                "succeeded": 0,
                "still_failed": 0,
            }

        source_entity, source_peer_id, source_title = await self._tg.resolve_entity(
            pair["source_ref"]
        )
        dest_entity, dest_peer_id, dest_title = await self._tg.resolve_entity(
            pair["destination_ref"]
        )
        pair_key = self._db.update_pair_resolution(
            pair_id, source_peer_id, dest_peer_id, source_title, dest_title
        )
        rt = self._runtimes.get(pair_id) or PairRuntime(
            pair_id=pair_id, pair_key=pair_key
        )

        messages = await self._tg.client.get_messages(source_entity, ids=failed_ids)
        if not isinstance(messages, list):
            messages = [messages]

        attempted = 0
        succeeded = 0
        still_failed = 0
        for msg in messages:
            if msg is None:
                continue
            attempted += 1
            result = await self._process_batch(
                pair=pair,
                runtime=rt,
                source_entity=source_entity,
                dest_entity=dest_entity,
                pair_key=pair_key,
                messages=[msg],
                force_retry=True,
            )
            if result == "copied":
                succeeded += 1
            elif result == "failed":
                still_failed += 1

        return {
            "pair_id": pair_id,
            "attempted": attempted,
            "succeeded": succeeded,
            "still_failed": still_failed,
        }

    # ------------------------------------------------------------------
    # 24/7 Self-Healing Watchdog (Catch-Up + Reconnect + Auto-Recovery)
    # ------------------------------------------------------------------

    async def _watchdog_loop(self) -> None:
        """Periodically ensures connection health, recovers errored workers, and catches any missed posts."""
        while self._running:
            try:
                interval = self._db.get_runtime_settings()["track_interval_seconds"]
                # Sleep in short slices so stop() or interval reductions react promptly
                slept = 0.0
                while self._running and slept < interval:
                    step = min(2.0, interval - slept)
                    await asyncio.sleep(step)
                    slept += step
                    interval = self._db.get_runtime_settings()["track_interval_seconds"]

                if not self._running:
                    break
                await self._run_watchdog_sweep()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("24/7 watchdog sweep error: %s", exc)

    async def _run_watchdog_sweep(self) -> Dict[str, Any]:
        self._last_watchdog_sweep_at = time.time()
        if not await self._tg.ensure_connected():
            return {"checked": 0, "caught_up": 0}

        client = self._tg.client
        if client is None:
            return {"checked": 0, "caught_up": 0}

        checked = 0
        caught_up = 0
        now = time.time()

        # Re-check all enabled pairs in DB
        for pair in self._db.list_pairs():
            if not self._running:
                break
            if not pair["enabled"]:
                continue

            pair_id = int(pair["id"])
            rt = self._runtimes.get(pair_id)

            # Recover missing or errored workers with capped exponential backoff
            if rt is None or rt.task is None or rt.task.done():
                if rt is not None and rt.next_retry_at > now:
                    continue
                async with self._lock:
                    if self._running:
                        attempts = (rt.restart_attempts + 1) if rt else 0
                        self._spawn_pair_worker_locked(
                            pair_id, restart_attempts=attempts
                        )
                        log.info(
                            "Watchdog recovered worker for pair #%d (%s).",
                            pair_id,
                            pair["name"],
                        )
                continue

            if (
                rt.status != "live"
                or rt.source_entity is None
                or rt.destination_entity is None
                or not rt.pair_key
            ):
                continue

            # Lightweight 1-RPC catch-up check to guarantee zero missed videos/photos
            checked += 1
            try:
                latest = await client.get_messages(rt.source_entity, limit=1)
                rt.last_checked_at = time.time()
                if not latest:
                    continue
                high_water = int(latest[0].id)
                last_done = self._db.get_pair_last_id(pair_id, rt.pair_key)
                if high_water > last_done:
                    log.info(
                        "Watchdog detected %d new post(s) in pair #%d (%d -> %d); syncing now.",
                        high_water - last_done,
                        pair_id,
                        last_done,
                        high_water,
                    )
                    async with rt.sync_lock:
                        await self._sync_pair_history(
                            pair_id,
                            rt,
                            client,
                            rt.source_entity,
                            rt.destination_entity,
                            rt.pair_key,
                        )
                        rt.status = "live"
                    caught_up += 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("Watchdog check skipped for pair #%d: %s", pair_id, exc)

        return {"checked": checked, "caught_up": caught_up}

    # ------------------------------------------------------------------
    # Internal Event Routing & Workers
    # ------------------------------------------------------------------

    def _attach_handlers_locked(self, client: Any) -> None:
        if self._handlers_attached and self._client_bound is client:
            return
        self._detach_handlers_locked()
        if tg_events is None:
            return
        client.add_event_handler(self._on_new_message, tg_events.NewMessage())
        client.add_event_handler(self._on_album, tg_events.Album())
        self._client_bound = client
        self._handlers_attached = True

    def _detach_handlers_locked(self) -> None:
        if self._handlers_attached and self._client_bound is not None:
            try:
                self._client_bound.remove_event_handler(self._on_new_message)
                self._client_bound.remove_event_handler(self._on_album)
            except Exception:
                pass
        self._handlers_attached = False
        self._client_bound = None

    async def _on_new_message(self, event: Any) -> None:
        msg = getattr(event, "message", None)
        if msg is None:
            return
        chat_id = getattr(event, "chat_id", None)
        if chat_id is None:
            return
        self._enqueue_for_source(
            int(chat_id), [msg], is_album=bool(getattr(msg, "grouped_id", None))
        )

    async def _on_album(self, event: Any) -> None:
        msgs = list(getattr(event, "messages", None) or [])
        if not msgs:
            return
        chat_id = getattr(event, "chat_id", None)
        if chat_id is None:
            return
        msgs.sort(key=lambda m: getattr(m, "id", 0))
        self._enqueue_for_source(
            int(chat_id), msgs, is_album=True, from_album_event=True
        )

    def _enqueue_for_source(
        self,
        source_peer_id: int,
        messages: List[Any],
        is_album: bool = False,
        from_album_event: bool = False,
    ) -> None:
        for pair_id, rt in list(self._runtimes.items()):
            if rt.source_peer_id != source_peer_id:
                continue
            pair = self._db.get_pair(pair_id)
            if not pair or not pair["enabled"]:
                continue

            if is_album:
                if pair["group_albums"] and not from_album_event:
                    continue
                if not pair["group_albums"] and from_album_event:
                    continue

            if rt.queue.full():
                log.warning(
                    "Live queue full for pair #%d (%s); dropping oldest item to bound memory.",
                    pair_id,
                    pair["name"],
                )
                try:
                    rt.queue.get_nowait()
                    rt.queue.task_done()
                except asyncio.QueueEmpty:
                    pass
            try:
                rt.queue.put_nowait(messages)
            except asyncio.QueueFull:
                pass

    def _spawn_pair_worker_locked(
        self,
        pair_id: int,
        force_sync: bool = False,
        restart_attempts: int = 0,
    ) -> None:
        rt = PairRuntime(
            pair_id=pair_id, status="starting", restart_attempts=restart_attempts
        )
        self._runtimes[pair_id] = rt
        rt.task = asyncio.create_task(
            self._run_pair_worker(pair_id, rt, force_sync=force_sync),
            name=f"mirror-pair-{pair_id}",
        )

    async def _stop_pair_locked(self, pair_id: int) -> None:
        rt = self._runtimes.pop(pair_id, None)
        if rt is not None and rt.task is not None and not rt.task.done():
            rt.task.cancel()
            try:
                await rt.task
            except asyncio.CancelledError:
                pass

    async def _run_pair_worker(
        self,
        pair_id: int,
        rt: PairRuntime,
        force_sync: bool = False,
    ) -> None:
        try:
            pair = self._db.get_pair(pair_id)
            if not pair or not pair["enabled"]:
                rt.status = "stopped"
                return

            if not self._tg.is_authorized or self._tg.client is None:
                rt.status = "error"
                rt.last_error = "تلگرام متصل نیست."
                return

            client = self._tg.client
            rt.status = "starting"
            rt.last_error = ""

            source_entity, source_peer_id, source_title = await self._tg.resolve_entity(
                pair["source_ref"]
            )
            dest_entity, dest_peer_id, dest_title = await self._tg.resolve_entity(
                pair["destination_ref"]
            )
            pair_key = self._db.update_pair_resolution(
                pair_id, source_peer_id, dest_peer_id, source_title, dest_title
            )

            rt.source_entity = source_entity
            rt.destination_entity = dest_entity
            rt.source_peer_id = source_peer_id
            rt.destination_peer_id = dest_peer_id
            rt.pair_key = pair_key
            rt.restart_attempts = 0
            rt.next_retry_at = 0.0

            log.info(
                "Pair #%d ready: %s (%s) -> %s (%s)",
                pair_id,
                source_title,
                source_peer_id,
                dest_title,
                dest_peer_id,
            )

            if pair["sync_history"] or force_sync:
                async with rt.sync_lock:
                    await self._sync_pair_history(
                        pair_id, rt, client, source_entity, dest_entity, pair_key
                    )
            else:
                last_done = self._db.get_pair_last_id(pair_id, pair_key)
                if last_done == 0:
                    latest = await client.get_messages(source_entity, limit=1)
                    if latest:
                        self._db.reset_pair_cursor(
                            pair_id, latest[0].id, clear_history=False
                        )

            # Older builds saved protected-content messages as permanently failed.
            # Pull them out of that refusal state and clone them for real now.
            legacy_ids = self._db.take_legacy_protected_failed_ids(pair_id)
            if legacy_ids:
                try:
                    legacy_messages = await client.get_messages(
                        source_entity, ids=legacy_ids
                    )
                    if not isinstance(legacy_messages, list):
                        legacy_messages = [legacy_messages]
                    legacy_messages = [m for m in legacy_messages if m is not None]
                    if legacy_messages:
                        async with rt.sync_lock:
                            await self._process_batch(
                                pair=pair,
                                runtime=rt,
                                source_entity=source_entity,
                                dest_entity=dest_entity,
                                pair_key=pair_key,
                                messages=legacy_messages,
                                force_retry=True,
                            )
                except Exception as exc:  # noqa: BLE001
                    log.warning(
                        "Pair #%d legacy protected-content retry failed: %s",
                        pair_id,
                        exc,
                    )

            rt.status = "live"
            rt.last_checked_at = time.time()
            log.info("Pair #%d 24/7 live tracking active (%s).", pair_id, pair["name"])

            while self._running:
                batch = await rt.queue.get()
                try:
                    fresh_pair = self._db.get_pair(pair_id)
                    if not fresh_pair or not fresh_pair["enabled"]:
                        rt.status = "stopped"
                        return
                    async with rt.sync_lock:
                        await self._process_batch(
                            pair=fresh_pair,
                            runtime=rt,
                            source_entity=source_entity,
                            dest_entity=dest_entity,
                            pair_key=pair_key,
                            messages=batch,
                        )
                        rt.last_checked_at = time.time()
                finally:
                    rt.queue.task_done()

        except asyncio.CancelledError:
            rt.status = "stopped"
            raise
        except Exception as exc:
            rt.status = "error"
            rt.last_error = f"{type(exc).__name__}: {exc}"[:500]
            backoff = min(300, 10 * (2 ** min(rt.restart_attempts, 5)))
            rt.next_retry_at = time.time() + backoff
            log.error(
                "Pair #%d worker error (retry in %ds): %s",
                pair_id,
                backoff,
                rt.last_error,
            )

    async def _sync_pair_history(
        self,
        pair_id: int,
        rt: PairRuntime,
        client: Any,
        source_entity: Any,
        dest_entity: Any,
        pair_key: str,
    ) -> None:
        last_done = self._db.get_pair_last_id(pair_id, pair_key)
        latest = await client.get_messages(source_entity, limit=1)
        high_water = latest[0].id if latest else last_done

        rt.sync_current_id = last_done
        rt.sync_target_id = high_water
        rt.sync_processed = 0
        rt.last_checked_at = time.time()

        if high_water <= last_done:
            return

        rt.status = "syncing"
        log.info(
            "Pair #%d syncing messages %d through %d.",
            pair_id,
            last_done + 1,
            high_water,
        )

        album_buffer: List[Any] = []
        current_group_id: Optional[int] = None

        async def flush_album() -> None:
            nonlocal album_buffer, current_group_id
            if not album_buffer:
                return
            fresh_pair = self._db.get_pair(pair_id)
            if not fresh_pair or not fresh_pair["enabled"]:
                album_buffer = []
                current_group_id = None
                return
            await self._process_batch(
                pair=fresh_pair,
                runtime=rt,
                source_entity=source_entity,
                dest_entity=dest_entity,
                pair_key=pair_key,
                messages=album_buffer,
            )
            rt.sync_processed += len(album_buffer)
            rt.sync_current_id = album_buffer[-1].id
            album_buffer = []
            current_group_id = None

        async for message in client.iter_messages(
            source_entity,
            limit=None,
            reverse=True,
            min_id=last_done,
            max_id=high_water + 1,
            wait_time=1,
        ):
            fresh_pair = self._db.get_pair(pair_id)
            if not fresh_pair or not fresh_pair["enabled"]:
                break

            group_id = getattr(message, "grouped_id", None)
            if fresh_pair["group_albums"] and group_id is not None:
                if current_group_id is None or current_group_id == group_id:
                    current_group_id = group_id
                    album_buffer.append(message)
                    continue
                await flush_album()
                current_group_id = group_id
                album_buffer.append(message)
                continue

            if album_buffer:
                await flush_album()

            await self._process_batch(
                pair=fresh_pair,
                runtime=rt,
                source_entity=source_entity,
                dest_entity=dest_entity,
                pair_key=pair_key,
                messages=[message],
            )
            rt.sync_processed += 1
            rt.sync_current_id = message.id

        await flush_album()
        rt.last_checked_at = time.time()
        log.info(
            "Pair #%d sync finished (%d messages processed).",
            pair_id,
            rt.sync_processed,
        )

    async def _process_batch(
        self,
        pair: Dict[str, Any],
        runtime: PairRuntime,
        source_entity: Any,
        dest_entity: Any,
        pair_key: str,
        messages: Sequence[Any],
        force_retry: bool = False,
    ) -> str:
        valid_msgs = [m for m in messages if m is not None]
        if not valid_msgs:
            return "skipped"

        valid_msgs.sort(key=lambda m: getattr(m, "id", 0))

        pending_msgs: List[Any] = []
        for msg in valid_msgs:
            existing_status = self._db.get_message_status(pair_key, msg.id)
            if existing_status == "copied":
                continue
            if not force_retry and existing_status == "skipped":
                continue
            pending_msgs.append(msg)

        if not pending_msgs:
            return "skipped"

        if len(pending_msgs) == 1:
            return await self._copy_single_message(
                pair=pair,
                runtime=runtime,
                source_entity=source_entity,
                dest_entity=dest_entity,
                pair_key=pair_key,
                message=pending_msgs[0],
                advance_cursor=not force_retry,
            )

        return await self._copy_album(
            pair=pair,
            runtime=runtime,
            source_entity=source_entity,
            dest_entity=dest_entity,
            pair_key=pair_key,
            messages=pending_msgs,
            advance_cursor=not force_retry,
        )

    async def _copy_single_message(
        self,
        pair: Dict[str, Any],
        runtime: PairRuntime,
        source_entity: Any,
        dest_entity: Any,
        pair_key: str,
        message: Any,
        advance_cursor: bool = True,
    ) -> str:
        pair_id = int(pair["id"])
        msg_id = int(message.id)
        media_kind = classify_message_media(message)
        text = getattr(message, "message", None) or ""

        if media_kind == "service":
            self._db.record_message(
                pair_id,
                pair_key,
                msg_id,
                "skipped",
                error="پیام سیستمی کانال",
                message_type="service",
                advance_cursor=advance_cursor,
            )
            return "skipped"

        if media_kind == "empty":
            self._db.record_message(
                pair_id,
                pair_key,
                msg_id,
                "skipped",
                error="پیام خالی یا پشتیبانی‌نشده",
                message_type="message",
                advance_cursor=advance_cursor,
            )
            return "skipped"

        skip_reason = evaluate_message_filters(pair, text, media_kind)
        if skip_reason:
            self._db.record_message(
                pair_id,
                pair_key,
                msg_id,
                "skipped",
                error=skip_reason,
                message_type=media_kind,
                preview=text or f"[{media_kind}]",
                advance_cursor=advance_cursor,
            )
            return "skipped"

        # Dedicated ZIP media extraction mode: extract & upload as native video/photo (never as document)
        if pair.get("media_filter") == "zip_media" and media_kind == "zip":
            return await self._extract_and_upload_zip(
                pair=pair,
                runtime=runtime,
                source_entity=source_entity,
                dest_entity=dest_entity,
                pair_key=pair_key,
                message=message,
                advance_cursor=advance_cursor,
            )

        client = self._tg.client
        if client is None:
            raise RuntimeError("Telegram client unavailable")

        if is_forwards_restricted_source(source_entity, message):
            log.info(
                "Pair #%d message #%d is in a forwards-restricted channel; downloading & re-uploading.",
                pair_id,
                msg_id,
            )
            return await self._reupload_single_message(
                pair=pair,
                runtime=runtime,
                source_entity=source_entity,
                dest_entity=dest_entity,
                pair_key=pair_key,
                message=message,
                advance_cursor=advance_cursor,
            )

        prev_status = runtime.status
        ref_refreshes = 0
        current_msg = message

        while True:
            await self._limiter.acquire()
            try:
                cur_text = getattr(current_msg, "message", None) or ""
                cur_media = getattr(current_msg, "media", None)
                real_media = is_real_media(cur_media)

                if pair["mode"] == "forward":
                    sent = await client.forward_messages(
                        dest_entity, current_msg, from_peer=source_entity
                    )
                else:
                    entities = getattr(current_msg, "entities", None)
                    new_text, new_entities, modified = apply_text_transforms(
                        cur_text, entities, pair
                    )
                    if not modified:
                        sent = await client.send_message(dest_entity, current_msg)
                    elif real_media:
                        send_kwargs: Dict[str, Any] = {
                            "caption": new_text,
                            "formatting_entities": new_entities,
                            "parse_mode": None,
                        }
                        if media_kind == "video":
                            send_kwargs["supports_streaming"] = True
                        try:
                            sent = await client.send_file(
                                dest_entity, cur_media, **send_kwargs
                            )
                        except Exception as send_exc:
                            if (
                                "videocontenttype" in type(send_exc).__name__.lower()
                                and "supports_streaming" in send_kwargs
                            ):
                                send_kwargs.pop("supports_streaming", None)
                                sent = await client.send_file(
                                    dest_entity, cur_media, **send_kwargs
                                )
                            else:
                                raise
                    else:
                        sent = await client.send_message(
                            dest_entity,
                            new_text,
                            formatting_entities=new_entities,
                            parse_mode=None,
                            link_preview=has_webpage_preview(cur_media),
                        )

                sent_id = getattr(sent, "id", None)
                runtime.last_activity_at = time.time()
                runtime.flood_wait_until = 0.0
                if runtime.status == "waiting_flood":
                    runtime.status = prev_status
                self._db.record_message(
                    pair_id,
                    pair_key,
                    msg_id,
                    "copied",
                    destination_message_id=sent_id,
                    message_type=media_kind,
                    preview=cur_text or f"[{media_kind}]",
                    advance_cursor=advance_cursor,
                )
                log.info(
                    "Pair #%d copied %s #%d -> #%s",
                    pair_id,
                    media_kind,
                    msg_id,
                    sent_id,
                )
                return "copied"
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                wait_seconds, is_ref_expired, is_restricted, reason = classify_error(
                    exc
                )
                if wait_seconds is not None:
                    log.warning(
                        "Pair #%d Telegram wait %ds; pausing before retry.",
                        pair_id,
                        wait_seconds,
                    )
                    runtime.status = "waiting_flood"
                    runtime.flood_wait_until = time.time() + wait_seconds
                    await asyncio.sleep(wait_seconds)
                    runtime.flood_wait_until = 0.0
                    runtime.status = prev_status
                    continue

                if is_ref_expired and ref_refreshes < 2:
                    ref_refreshes += 1
                    log.info(
                        "Pair #%d refreshing expired file_reference for message #%d.",
                        pair_id,
                        msg_id,
                    )
                    fresh = await client.get_messages(source_entity, ids=msg_id)
                    if fresh is not None:
                        current_msg = fresh
                        continue

                if is_restricted:
                    log.info(
                        "Pair #%d message #%d hit ForwardRestricted; downloading & re-uploading.",
                        pair_id,
                        msg_id,
                    )
                    return await self._reupload_single_message(
                        pair=pair,
                        runtime=runtime,
                        source_entity=source_entity,
                        dest_entity=dest_entity,
                        pair_key=pair_key,
                        message=message,
                        advance_cursor=advance_cursor,
                    )

                self._db.record_message(
                    pair_id,
                    pair_key,
                    msg_id,
                    "failed",
                    error=reason,
                    message_type=media_kind,
                    preview=text or f"[{media_kind}]",
                    advance_cursor=advance_cursor,
                )
                level_fn = log.warning if is_restricted else log.error
                level_fn(
                    "Pair #%d could not copy message %d: %s", pair_id, msg_id, reason
                )
                return "failed"

    async def _copy_album(
        self,
        pair: Dict[str, Any],
        runtime: PairRuntime,
        source_entity: Any,
        dest_entity: Any,
        pair_key: str,
        messages: List[Any],
        advance_cursor: bool = True,
    ) -> str:
        pair_id = int(pair["id"])
        combined_text = "\n".join(
            (getattr(m, "message", None) or "") for m in messages
        ).strip()
        album_kinds = [classify_message_media(m) for m in messages]
        skip_reason = evaluate_message_filters(
            pair, combined_text, "album", album_kinds=album_kinds
        )
        if skip_reason:
            for msg in messages:
                self._db.record_message(
                    pair_id,
                    pair_key,
                    int(msg.id),
                    "skipped",
                    error=skip_reason,
                    message_type="album",
                    preview=getattr(msg, "message", None) or combined_text,
                    advance_cursor=advance_cursor,
                )
            return "skipped"

        # If an album contains .zip documents in zip_media mode, process each ZIP individually
        if pair.get("media_filter") == "zip_media":
            any_copied = False
            for msg in messages:
                if classify_message_media(msg) == "zip":
                    res = await self._extract_and_upload_zip(
                        pair=pair,
                        runtime=runtime,
                        source_entity=source_entity,
                        dest_entity=dest_entity,
                        pair_key=pair_key,
                        message=msg,
                        advance_cursor=advance_cursor,
                    )
                    if res == "copied":
                        any_copied = True
                else:
                    self._db.record_message(
                        pair_id,
                        pair_key,
                        int(msg.id),
                        "skipped",
                        error="فیلتر: فقط فایل‌های زیپ (استخراج ویدیو/عکس)",
                        message_type=classify_message_media(msg),
                        advance_cursor=advance_cursor,
                    )
            return "copied" if any_copied else "skipped"

        client = self._tg.client
        if client is None:
            raise RuntimeError("Telegram client unavailable")

        if any(is_forwards_restricted_source(source_entity, msg) for msg in messages):
            log.info(
                "Pair #%d album comes from a forwards-restricted channel; downloading & re-uploading.",
                pair_id,
            )
            return await self._reupload_album(
                pair=pair,
                runtime=runtime,
                source_entity=source_entity,
                dest_entity=dest_entity,
                pair_key=pair_key,
                messages=list(messages),
                advance_cursor=advance_cursor,
            )

        prev_status = runtime.status
        ref_refreshes = 0
        current_messages = list(messages)

        while True:
            await self._limiter.acquire()
            try:
                if pair["mode"] == "forward":
                    sent_list = await client.forward_messages(
                        dest_entity, current_messages, from_peer=source_entity
                    )
                    target_messages = current_messages
                else:
                    media_messages = [
                        m
                        for m in current_messages
                        if is_real_media(getattr(m, "media", None))
                    ]
                    if not media_messages:
                        for msg in current_messages:
                            await self._copy_single_message(
                                pair,
                                runtime,
                                source_entity,
                                dest_entity,
                                pair_key,
                                msg,
                                advance_cursor,
                            )
                        return "copied"

                    files = [m.media for m in media_messages]
                    captions: List[str] = []
                    entities_list: List[List[Any]] = []
                    caption_anchor_idx = next(
                        (
                            i
                            for i, m in enumerate(media_messages)
                            if getattr(m, "message", None)
                        ),
                        0,
                    )
                    for idx, msg in enumerate(media_messages):
                        raw_cap = getattr(msg, "message", None) or ""
                        raw_ents = getattr(msg, "entities", None)
                        if idx == caption_anchor_idx and has_text_transforms(pair):
                            new_cap, new_ents, _ = apply_text_transforms(
                                raw_cap, raw_ents, pair
                            )
                            captions.append(new_cap)
                            entities_list.append(new_ents or [])
                        else:
                            captions.append(raw_cap)
                            entities_list.append(list(raw_ents) if raw_ents else [])

                    kwargs: Dict[str, Any] = {
                        "caption": captions,
                        "parse_mode": None,
                        "supports_streaming": True,
                    }
                    if any(entities_list):
                        kwargs["formatting_entities"] = entities_list
                    try:
                        sent_list = await client.send_file(dest_entity, files, **kwargs)
                    except Exception as send_exc:
                        if "videocontenttype" in type(send_exc).__name__.lower():
                            kwargs.pop("supports_streaming", None)
                            sent_list = await client.send_file(
                                dest_entity, files, **kwargs
                            )
                        else:
                            raise
                    target_messages = media_messages

                if not isinstance(sent_list, list):
                    sent_list = [sent_list]

                runtime.last_activity_at = time.time()
                runtime.flood_wait_until = 0.0
                if runtime.status == "waiting_flood":
                    runtime.status = prev_status

                for idx, msg in enumerate(target_messages):
                    dest_id = (
                        getattr(sent_list[idx], "id", None)
                        if idx < len(sent_list)
                        else None
                    )
                    self._db.record_message(
                        pair_id,
                        pair_key,
                        int(msg.id),
                        "copied",
                        destination_message_id=dest_id,
                        message_type="album",
                        preview=getattr(msg, "message", None)
                        or combined_text
                        or "[album]",
                        advance_cursor=advance_cursor,
                    )
                log.info(
                    "Pair #%d copied album (%d items, first=#%d)",
                    pair_id,
                    len(target_messages),
                    target_messages[0].id,
                )
                return "copied"
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                wait_seconds, is_ref_expired, is_restricted, reason = classify_error(
                    exc
                )
                if wait_seconds is not None:
                    log.warning(
                        "Pair #%d Telegram album wait %ds; retrying.",
                        pair_id,
                        wait_seconds,
                    )
                    runtime.status = "waiting_flood"
                    runtime.flood_wait_until = time.time() + wait_seconds
                    await asyncio.sleep(wait_seconds)
                    runtime.flood_wait_until = 0.0
                    runtime.status = prev_status
                    continue

                if is_ref_expired and ref_refreshes < 2:
                    ref_refreshes += 1
                    ids = [int(m.id) for m in current_messages]
                    log.info(
                        "Pair #%d refreshing expired file_reference for album %s.",
                        pair_id,
                        ids,
                    )
                    refreshed = await client.get_messages(source_entity, ids=ids)
                    if isinstance(refreshed, list):
                        fresh_valid = [m for m in refreshed if m is not None]
                        if fresh_valid:
                            fresh_valid.sort(key=lambda m: getattr(m, "id", 0))
                            current_messages = fresh_valid
                            continue

                if is_restricted:
                    log.info(
                        "Pair #%d album hit ForwardRestricted; downloading & re-uploading (%d items).",
                        pair_id,
                        len(current_messages),
                    )
                    return await self._reupload_album(
                        pair=pair,
                        runtime=runtime,
                        source_entity=source_entity,
                        dest_entity=dest_entity,
                        pair_key=pair_key,
                        messages=list(current_messages),
                        advance_cursor=advance_cursor,
                    )

                log.warning(
                    "Pair #%d album send failed (%s); falling back to per-item copy.",
                    pair_id,
                    reason,
                )
                any_copied = False
                for msg in current_messages:
                    res = await self._copy_single_message(
                        pair,
                        runtime,
                        source_entity,
                        dest_entity,
                        pair_key,
                        msg,
                        advance_cursor,
                    )
                    if res == "copied":
                        any_copied = True
                return "copied" if any_copied else "failed"

    async def _download_with_retries(
        self,
        client: Any,
        source_entity: Any,
        message: Any,
        dest_path: Path,
        runtime: PairRuntime,
        prev_status: str,
        pair_id: int,
        msg_id: int,
    ) -> Tuple[Optional[str], Any]:
        """Download a message's media with FloodWait sleep and FileReferenceExpired refresh."""
        current = message
        ref_refreshes = 0
        while True:
            try:
                downloaded = await client.download_media(current, file=str(dest_path))
                return (str(downloaded) if downloaded else None), current
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                wait_s, is_ref_exp, _, _ = classify_error(exc)
                if wait_s is not None:
                    log.warning(
                        "Pair #%d Telegram wait %ds during media download.",
                        pair_id,
                        wait_s,
                    )
                    runtime.status = "waiting_flood"
                    runtime.flood_wait_until = time.time() + wait_s
                    await asyncio.sleep(wait_s)
                    runtime.flood_wait_until = 0.0
                    runtime.status = prev_status
                    continue
                if is_ref_exp and ref_refreshes < 2:
                    ref_refreshes += 1
                    log.info(
                        "Pair #%d refreshing expired file_reference for download #%d.",
                        pair_id,
                        msg_id,
                    )
                    fresh = await client.get_messages(source_entity, ids=msg_id)
                    if fresh is not None:
                        current = fresh
                        continue
                raise

    async def _send_downloaded_media(
        self,
        client: Any,
        runtime: PairRuntime,
        prev_status: str,
        dest_entity: Any,
        media_path: Path,
        message: Any,
        media_kind: str,
        caption: str,
        entities: Optional[List[Any]],
    ) -> Any:
        """Upload one downloaded media file natively to the clone channel."""
        kwargs = build_reupload_send_kwargs(message, media_kind, caption, entities)
        while True:
            await self._limiter.acquire()
            try:
                return await client.send_file(dest_entity, str(media_path), **kwargs)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                wait_s, _, _, _ = classify_error(exc)
                if wait_s is not None:
                    runtime.status = "waiting_flood"
                    runtime.flood_wait_until = time.time() + wait_s
                    await asyncio.sleep(wait_s)
                    runtime.flood_wait_until = 0.0
                    runtime.status = prev_status
                    continue
                if (
                    "videocontenttype" in type(exc).__name__.lower()
                    and "supports_streaming" in kwargs
                ):
                    kwargs.pop("supports_streaming", None)
                    continue
                raise

    async def _reupload_single_message(
        self,
        pair: Dict[str, Any],
        runtime: PairRuntime,
        source_entity: Any,
        dest_entity: Any,
        pair_key: str,
        message: Any,
        advance_cursor: bool = True,
    ) -> str:
        """Fallback for forwards-restricted channels: download media, then upload to clone."""
        pair_id = int(pair["id"])
        msg_id = int(message.id)
        media_kind = classify_message_media(message)
        text = getattr(message, "message", None) or ""
        client = self._tg.client
        if client is None:
            raise RuntimeError("Telegram client unavailable")

        prev_status = runtime.status
        current = message

        def _caption_and_entities(msg: Any) -> Tuple[str, Optional[List[Any]]]:
            raw_text = getattr(msg, "message", None) or ""
            raw_entities = getattr(msg, "entities", None)
            if pair.get("mode") == "forward":
                return raw_text, raw_entities
            new_text, new_entities, _ = apply_text_transforms(
                raw_text, raw_entities, pair
            )
            return new_text, new_entities

        try:
            if not is_real_media(getattr(current, "media", None)):
                cap, ents = _caption_and_entities(current)
                while True:
                    await self._limiter.acquire()
                    try:
                        sent = await client.send_message(
                            dest_entity,
                            cap,
                            formatting_entities=ents if cap and ents else None,
                            parse_mode=None,
                            link_preview=has_webpage_preview(
                                getattr(current, "media", None)
                            ),
                        )
                        break
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        wait_s, _, _, _ = classify_error(exc)
                        if wait_s is not None:
                            runtime.status = "waiting_flood"
                            runtime.flood_wait_until = time.time() + wait_s
                            await asyncio.sleep(wait_s)
                            runtime.flood_wait_until = 0.0
                            runtime.status = prev_status
                            continue
                        raise

                sent_id = getattr(sent, "id", None)
                runtime.last_activity_at = time.time()
                runtime.flood_wait_until = 0.0
                if runtime.status == "waiting_flood":
                    runtime.status = prev_status
                self._db.record_message(
                    pair_id,
                    pair_key,
                    msg_id,
                    "copied",
                    destination_message_id=sent_id,
                    message_type=media_kind,
                    preview=cap or f"[{media_kind}]",
                    advance_cursor=advance_cursor,
                )
                log.info(
                    "Pair #%d re-uploaded text #%d -> #%s", pair_id, msg_id, sent_id
                )
                return "copied"

            with tempfile.TemporaryDirectory(prefix="tg_mirror_reupload_") as tmp_dir:
                filename = guess_media_filename(current, media_kind, msg_id)
                dest_path = Path(tmp_dir) / filename
                downloaded, current = await self._download_with_retries(
                    client,
                    source_entity,
                    current,
                    dest_path,
                    runtime,
                    prev_status,
                    pair_id,
                    msg_id,
                )
                if not downloaded or not Path(downloaded).exists():
                    self._db.record_message(
                        pair_id,
                        pair_key,
                        msg_id,
                        "failed",
                        error="دانلود رسانه از کانال مبدا ناموفق بود.",
                        message_type=media_kind,
                        preview=text or f"[{media_kind}]",
                        advance_cursor=advance_cursor,
                    )
                    return "failed"

                media_kind = classify_message_media(current)
                cap, ents = _caption_and_entities(current)
                sent = await self._send_downloaded_media(
                    client,
                    runtime,
                    prev_status,
                    dest_entity,
                    Path(downloaded),
                    current,
                    media_kind,
                    cap,
                    ents,
                )
                sent_id = getattr(sent, "id", None)
                runtime.last_activity_at = time.time()
                runtime.flood_wait_until = 0.0
                if runtime.status == "waiting_flood":
                    runtime.status = prev_status
                self._db.record_message(
                    pair_id,
                    pair_key,
                    msg_id,
                    "copied",
                    destination_message_id=sent_id,
                    message_type=media_kind,
                    preview=cap or f"[{media_kind}]",
                    advance_cursor=advance_cursor,
                )
                log.info(
                    "Pair #%d re-uploaded (download+send) %s #%d -> #%s",
                    pair_id,
                    media_kind,
                    msg_id,
                    sent_id,
                )
                return "copied"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _, _, is_restricted, reason = classify_error(exc)
            self._db.record_message(
                pair_id,
                pair_key,
                msg_id,
                "failed",
                error=reason,
                message_type=media_kind,
                preview=text or f"[{media_kind}]",
                advance_cursor=advance_cursor,
            )
            level_fn = log.warning if is_restricted else log.error
            level_fn(
                "Pair #%d could not re-upload message %d: %s", pair_id, msg_id, reason
            )
            return "failed"

    async def _send_reupload_album_files(
        self,
        client: Any,
        runtime: PairRuntime,
        prev_status: str,
        dest_entity: Any,
        entries: List[Dict[str, Any]],
        captions: List[str],
        entities_list: List[List[Any]],
    ) -> List[Any]:
        """Send downloaded album items as a single native Telegram album when possible."""
        media_items: Optional[List[Any]] = None
        if (
            tg_types is not None
            and hasattr(client, "upload_file")
            and all(e["kind"] in {"photo", "video", "document"} for e in entries)
        ):
            media_items = []
            for entry in entries:
                uploaded = await client.upload_file(str(entry["path"]))
                kind = entry["kind"]
                if kind == "photo":
                    media_items.append(tg_types.InputMediaUploadedPhoto(file=uploaded))
                    continue
                attrs = _extract_reupload_attributes(entry["message"], kind)
                attrs = [
                    a
                    for a in attrs
                    if not isinstance(a, tg_types.DocumentAttributeFilename)
                ]
                attrs.append(
                    tg_types.DocumentAttributeFilename(file_name=entry["path"].name)
                )
                doc = getattr(
                    getattr(entry["message"], "media", None), "document", None
                )
                mime = str(getattr(doc, "mime_type", "") or "")
                if kind == "video":
                    mime = mime or "video/mp4"
                else:
                    mime = mime or "application/octet-stream"
                media_items.append(
                    tg_types.InputMediaUploadedDocument(
                        file=uploaded,
                        mime_type=mime,
                        attributes=attrs,
                        force_file=(kind != "video"),
                    )
                )

        send_target: Any = (
            media_items
            if media_items is not None
            else [str(entry["path"]) for entry in entries]
        )
        kwargs: Dict[str, Any] = {
            "caption": captions,
            "parse_mode": None,
            "supports_streaming": True,
        }
        if any(entities_list):
            kwargs["formatting_entities"] = entities_list

        while True:
            await self._limiter.acquire()
            try:
                sent = await client.send_file(dest_entity, send_target, **kwargs)
                sent_list = sent if isinstance(sent, list) else [sent]
                return list(sent_list)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                wait_s, _, _, _ = classify_error(exc)
                if wait_s is not None:
                    runtime.status = "waiting_flood"
                    runtime.flood_wait_until = time.time() + wait_s
                    await asyncio.sleep(wait_s)
                    runtime.flood_wait_until = 0.0
                    runtime.status = prev_status
                    continue
                if (
                    "videocontenttype" in type(exc).__name__.lower()
                    and "supports_streaming" in kwargs
                ):
                    kwargs.pop("supports_streaming", None)
                    continue
                raise

    async def _reupload_album(
        self,
        pair: Dict[str, Any],
        runtime: PairRuntime,
        source_entity: Any,
        dest_entity: Any,
        pair_key: str,
        messages: List[Any],
        advance_cursor: bool = True,
    ) -> str:
        """Fallback for forwards-restricted albums: download each item, upload as album."""
        pair_id = int(pair["id"])
        client = self._tg.client
        if client is None:
            raise RuntimeError("Telegram client unavailable")

        ordered = sorted(
            [m for m in messages if m is not None],
            key=lambda m: getattr(m, "id", 0),
        )
        if not ordered:
            return "skipped"

        media_msgs = [m for m in ordered if is_real_media(getattr(m, "media", None))]
        if not media_msgs:
            any_copied = False
            for msg in ordered:
                res = await self._reupload_single_message(
                    pair,
                    runtime,
                    source_entity,
                    dest_entity,
                    pair_key,
                    msg,
                    advance_cursor=advance_cursor,
                )
                if res == "copied":
                    any_copied = True
            return "copied" if any_copied else "failed"

        combined_text = "\n".join(
            (getattr(m, "message", None) or "") for m in ordered
        ).strip()
        prev_status = runtime.status

        try:
            with tempfile.TemporaryDirectory(
                prefix="tg_mirror_reupload_album_"
            ) as tmp_dir:
                entries: List[Dict[str, Any]] = []
                download_failures: List[Tuple[Any, str, bool]] = []
                for idx, msg in enumerate(media_msgs):
                    kind = classify_message_media(msg)
                    filename = guess_media_filename(msg, kind, int(msg.id))
                    dest_path = Path(tmp_dir) / f"{idx:02d}" / filename
                    dest_path.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        downloaded, current = await self._download_with_retries(
                            client,
                            source_entity,
                            msg,
                            dest_path,
                            runtime,
                            prev_status,
                            pair_id,
                            int(msg.id),
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        _, _, is_restricted, reason = classify_error(exc)
                        download_failures.append((msg, reason, is_restricted))
                        continue
                    if not downloaded or not Path(downloaded).exists():
                        download_failures.append(
                            (msg, "دانلود رسانه از کانال مبدا ناموفق بود.", False)
                        )
                        continue
                    entries.append(
                        {
                            "source": msg,
                            "message": current,
                            "path": Path(downloaded),
                            "kind": classify_message_media(current),
                        }
                    )

                for msg, reason, is_restricted in download_failures:
                    self._db.record_message(
                        pair_id,
                        pair_key,
                        int(msg.id),
                        "failed",
                        error=reason,
                        message_type="album",
                        preview=getattr(msg, "message", None)
                        or combined_text
                        or "[album]",
                        advance_cursor=advance_cursor,
                    )
                    level_fn = log.warning if is_restricted else log.error
                    level_fn(
                        "Pair #%d album item #%d download failed during fallback: %s",
                        pair_id,
                        int(msg.id),
                        reason,
                    )

                if not entries:
                    return "failed"

                caption_anchor_idx = next(
                    (
                        i
                        for i, entry in enumerate(entries)
                        if getattr(entry["source"], "message", None)
                    ),
                    0,
                )
                captions: List[str] = []
                entities_list: List[List[Any]] = []
                for idx, entry in enumerate(entries):
                    src = entry["source"]
                    raw_cap = getattr(src, "message", None) or ""
                    raw_ents = getattr(src, "entities", None)
                    if (
                        idx == caption_anchor_idx
                        and pair.get("mode") != "forward"
                        and has_text_transforms(pair)
                    ):
                        new_cap, new_ents, _ = apply_text_transforms(
                            raw_cap, raw_ents, pair
                        )
                        captions.append(new_cap)
                        entities_list.append(list(new_ents) if new_ents else [])
                    else:
                        captions.append(raw_cap)
                        entities_list.append(list(raw_ents) if raw_ents else [])

                sent_list: Optional[List[Any]] = None
                if len(entries) == 1:
                    entry = entries[0]
                    sent = await self._send_downloaded_media(
                        client,
                        runtime,
                        prev_status,
                        dest_entity,
                        entry["path"],
                        entry["message"],
                        entry["kind"],
                        captions[0],
                        entities_list[0],
                    )
                    sent_list = [sent]
                else:
                    try:
                        sent_list = await self._send_reupload_album_files(
                            client,
                            runtime,
                            prev_status,
                            dest_entity,
                            entries,
                            captions,
                            entities_list,
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as album_exc:
                        _, _, _, reason = classify_error(album_exc)
                        log.warning(
                            "Pair #%d re-upload album failed (%s); falling back to per-item re-upload.",
                            pair_id,
                            reason,
                        )
                        sent_list = None

                runtime.last_activity_at = time.time()
                runtime.flood_wait_until = 0.0
                if runtime.status == "waiting_flood":
                    runtime.status = prev_status

                if sent_list is None:
                    any_copied = False
                    for entry in entries:
                        res = await self._reupload_single_message(
                            pair,
                            runtime,
                            source_entity,
                            dest_entity,
                            pair_key,
                            entry["source"],
                            advance_cursor=advance_cursor,
                        )
                        if res == "copied":
                            any_copied = True
                    return "copied" if any_copied else "failed"

                for idx, entry in enumerate(entries):
                    dest_id = (
                        getattr(sent_list[idx], "id", None)
                        if idx < len(sent_list)
                        else None
                    )
                    src = entry["source"]
                    self._db.record_message(
                        pair_id,
                        pair_key,
                        int(src.id),
                        "copied",
                        destination_message_id=dest_id,
                        message_type="album",
                        preview=getattr(src, "message", None)
                        or combined_text
                        or "[album]",
                        advance_cursor=advance_cursor,
                    )
                log.info(
                    "Pair #%d re-uploaded album via download+send (%d items, first=#%d)",
                    pair_id,
                    len(entries),
                    int(entries[0]["source"].id),
                )
                return "copied"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _, _, is_restricted, reason = classify_error(exc)
            for msg in media_msgs:
                if self._db.get_message_status(pair_key, int(msg.id)) == "copied":
                    continue
                self._db.record_message(
                    pair_id,
                    pair_key,
                    int(msg.id),
                    "failed",
                    error=reason,
                    message_type="album",
                    preview=getattr(msg, "message", None) or combined_text or "[album]",
                    advance_cursor=advance_cursor,
                )
            level_fn = log.warning if is_restricted else log.error
            level_fn(
                "Pair #%d could not re-upload album (first=#%d): %s",
                pair_id,
                int(media_msgs[0].id),
                reason,
            )
            return "failed"

    async def _extract_and_upload_zip(
        self,
        pair: Dict[str, Any],
        runtime: PairRuntime,
        source_entity: Any,
        dest_entity: Any,
        pair_key: str,
        message: Any,
        advance_cursor: bool = True,
    ) -> str:
        """
        Download a .zip archive from the source channel, safely extract
        photos/videos, and upload them as native Telegram photos & streamable videos (never as documents).
        """
        pair_id = int(pair["id"])
        msg_id = int(message.id)
        text = getattr(message, "message", None) or ""
        entities = getattr(message, "entities", None)

        client = self._tg.client
        if client is None:
            raise RuntimeError("Telegram client unavailable")

        prev_status = runtime.status
        current_msg = message

        try:
            with tempfile.TemporaryDirectory(prefix="tg_mirror_zip_") as tmp_dir:
                work_dir = Path(tmp_dir)
                zip_path = work_dir / f"archive_{msg_id}.zip"

                # Download the archive with FileReferenceExpired refresh & FloodWait handling
                ref_refreshes = 0
                while True:
                    try:
                        downloaded = await client.download_media(
                            current_msg, file=str(zip_path)
                        )
                        if not downloaded or not Path(downloaded).exists():
                            raise RuntimeError("دانلود فایل زیپ ناموفق بود.")
                        zip_path = Path(downloaded)
                        break
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        wait_s, is_ref_exp, is_restricted, reason = classify_error(exc)
                        if wait_s is not None:
                            runtime.status = "waiting_flood"
                            runtime.flood_wait_until = time.time() + wait_s
                            await asyncio.sleep(wait_s)
                            runtime.flood_wait_until = 0.0
                            runtime.status = prev_status
                            continue
                        if is_ref_exp and ref_refreshes < 2:
                            ref_refreshes += 1
                            fresh = await client.get_messages(source_entity, ids=msg_id)
                            if fresh is not None:
                                current_msg = fresh
                                continue
                        self._db.record_message(
                            pair_id,
                            pair_key,
                            msg_id,
                            "failed",
                            error=reason,
                            message_type="zip",
                            preview=text or "[zip]",
                            advance_cursor=advance_cursor,
                        )
                        level_fn = log.warning if is_restricted else log.error
                        level_fn(
                            "Pair #%d failed downloading ZIP #%d: %s",
                            pair_id,
                            msg_id,
                            reason,
                        )
                        return "failed"

                # Extract & normalize photos/videos off the asyncio event loop
                extraction = await asyncio.to_thread(
                    extract_and_prepare_zip_media, zip_path, work_dir
                )
                items = extraction.items
                if not items:
                    skip_msg = (
                        "فایل زیپ رمزدار است و مدیایی استخراج نشد."
                        if extraction.skipped_encrypted > 0
                        else "فایل زیپ فاقد ویدیو یا عکس قابل استخراج بود."
                    )
                    self._db.record_message(
                        pair_id,
                        pair_key,
                        msg_id,
                        "skipped",
                        error=skip_msg,
                        message_type="zip",
                        preview=text or "[zip]",
                        advance_cursor=advance_cursor,
                    )
                    log.info("Pair #%d ZIP #%d skipped: %s", pair_id, msg_id, skip_msg)
                    return "skipped"

                base_caption, base_entities, _ = apply_text_transforms(
                    text, entities, pair
                )
                first_sent_id: Optional[int] = None
                uploaded_videos = 0
                uploaded_photos = 0

                if pair.get("group_albums", True) and len(items) > 1:
                    # Send in Telegram-native album chunks of up to 10 items
                    for chunk_start in range(0, len(items), 10):
                        chunk = items[chunk_start : chunk_start + 10]
                        chunk_cap = base_caption if chunk_start == 0 else ""
                        chunk_ents = base_entities if chunk_start == 0 else None
                        sent_ids = await self._send_prepared_media_chunk(
                            pair_id=pair_id,
                            runtime=runtime,
                            prev_status=prev_status,
                            client=client,
                            dest_entity=dest_entity,
                            chunk=chunk,
                            caption=chunk_cap,
                            formatting_entities=chunk_ents,
                        )
                        if first_sent_id is None and sent_ids:
                            first_sent_id = sent_ids[0]
                        for item in chunk:
                            if item.kind == "video":
                                uploaded_videos += 1
                            else:
                                uploaded_photos += 1
                else:
                    for idx, item in enumerate(items):
                        item_cap = base_caption if idx == 0 else ""
                        item_ents = base_entities if idx == 0 else None
                        sent_id = await self._send_single_prepared_item(
                            pair_id=pair_id,
                            runtime=runtime,
                            prev_status=prev_status,
                            client=client,
                            dest_entity=dest_entity,
                            item=item,
                            caption=item_cap,
                            formatting_entities=item_ents,
                        )
                        if first_sent_id is None and sent_id is not None:
                            first_sent_id = sent_id
                        if item.kind == "video":
                            uploaded_videos += 1
                        else:
                            uploaded_photos += 1

                runtime.last_activity_at = time.time()
                runtime.flood_wait_until = 0.0
                if runtime.status == "waiting_flood":
                    runtime.status = prev_status

                summary = f"ZIP ({uploaded_videos} ویدیو، {uploaded_photos} عکس)"
                if text:
                    summary = f"{summary} — {text}"
                self._db.record_message(
                    pair_id,
                    pair_key,
                    msg_id,
                    "copied",
                    destination_message_id=first_sent_id,
                    message_type="zip_media",
                    preview=summary,
                    advance_cursor=advance_cursor,
                )
                log.info(
                    "Pair #%d extracted ZIP #%d -> uploaded %d video(s), %d photo(s) natively.",
                    pair_id,
                    msg_id,
                    uploaded_videos,
                    uploaded_photos,
                )
                return "copied"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            reason = f"{type(exc).__name__}: {exc}"[:1000]
            self._db.record_message(
                pair_id,
                pair_key,
                msg_id,
                "failed",
                error=reason,
                message_type="zip",
                preview=text or "[zip]",
                advance_cursor=advance_cursor,
            )
            log.error("Pair #%d failed processing ZIP #%d: %s", pair_id, msg_id, reason)
            return "failed"

    async def _send_prepared_media_chunk(
        self,
        pair_id: int,
        runtime: PairRuntime,
        prev_status: str,
        client: Any,
        dest_entity: Any,
        chunk: List[PreparedMedia],
        caption: str,
        formatting_entities: Optional[List[Any]],
    ) -> List[int]:
        """Upload up to 10 prepared photos/videos as a native Telegram album (never as documents)."""
        if len(chunk) == 1:
            sid = await self._send_single_prepared_item(
                pair_id,
                runtime,
                prev_status,
                client,
                dest_entity,
                chunk[0],
                caption,
                formatting_entities,
            )
            return [sid] if sid is not None else []

        # Build explicit InputMedia per item when Telethon types & upload_file are available
        # so mixed video+photo albums preserve each video's duration, dimensions, streaming & thumb!
        if tg_types is not None and hasattr(client, "upload_file"):
            try:
                media_list: List[Any] = []
                for item in chunk:
                    uploaded = await client.upload_file(str(item.path))
                    if item.kind == "photo":
                        media_list.append(
                            tg_types.InputMediaUploadedPhoto(file=uploaded)
                        )
                    else:
                        uploaded_thumb = (
                            await client.upload_file(str(item.thumb_path))
                            if item.thumb_path and item.thumb_path.exists()
                            else None
                        )
                        attrs: List[Any] = [
                            tg_types.DocumentAttributeVideo(
                                duration=item.duration,
                                w=item.width,
                                h=item.height,
                                supports_streaming=True,
                            ),
                            tg_types.DocumentAttributeFilename(
                                file_name=item.path.name
                            ),
                        ]
                        media_list.append(
                            tg_types.InputMediaUploadedDocument(
                                file=uploaded,
                                thumb=uploaded_thumb,
                                mime_type=item.mime_type or "video/mp4",
                                attributes=attrs,
                                force_file=False,
                            )
                        )

                captions = [caption] + [""] * (len(chunk) - 1)
                kwargs: Dict[str, Any] = {
                    "caption": captions,
                    "parse_mode": None,
                    "force_document": False,
                    "supports_streaming": True,
                }
                if formatting_entities:
                    kwargs["formatting_entities"] = [formatting_entities] + [
                        [] for _ in range(len(chunk) - 1)
                    ]

                while True:
                    await self._limiter.acquire()
                    try:
                        sent = await client.send_file(dest_entity, media_list, **kwargs)
                        sent_list = sent if isinstance(sent, list) else [sent]
                        return [
                            int(m.id)
                            for m in sent_list
                            if getattr(m, "id", None) is not None
                        ]
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        wait_s, _, _, _ = classify_error(exc)
                        if wait_s is not None:
                            runtime.status = "waiting_flood"
                            runtime.flood_wait_until = time.time() + wait_s
                            await asyncio.sleep(wait_s)
                            runtime.flood_wait_until = 0.0
                            runtime.status = prev_status
                            continue
                        raise
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning(
                    "Pair #%d native album upload from ZIP fell back to individual items: %s",
                    pair_id,
                    exc,
                )

        # Reliable per-item native upload fallback (guarantees force_document=False on every item)
        ids: List[int] = []
        for idx, item in enumerate(chunk):
            sid = await self._send_single_prepared_item(
                pair_id=pair_id,
                runtime=runtime,
                prev_status=prev_status,
                client=client,
                dest_entity=dest_entity,
                item=item,
                caption=caption if idx == 0 else "",
                formatting_entities=formatting_entities if idx == 0 else None,
            )
            if sid is not None:
                ids.append(sid)
        return ids

    async def _send_single_prepared_item(
        self,
        pair_id: int,
        runtime: PairRuntime,
        prev_status: str,
        client: Any,
        dest_entity: Any,
        item: PreparedMedia,
        caption: str,
        formatting_entities: Optional[List[Any]],
    ) -> Optional[int]:
        """Upload one prepared photo or video strictly as native Telegram media (force_document=False)."""
        kwargs: Dict[str, Any] = {
            "caption": caption or None,
            "formatting_entities": formatting_entities if caption else None,
            "parse_mode": None,
            "force_document": False,
        }
        if item.kind == "video":
            kwargs["supports_streaming"] = True
            kwargs["mime_type"] = item.mime_type or "video/mp4"
            if item.thumb_path and item.thumb_path.exists():
                kwargs["thumb"] = str(item.thumb_path)
            if tg_types is not None:
                kwargs["attributes"] = [
                    tg_types.DocumentAttributeVideo(
                        duration=item.duration,
                        w=item.width,
                        h=item.height,
                        supports_streaming=True,
                    ),
                    tg_types.DocumentAttributeFilename(file_name=item.path.name),
                ]

        while True:
            await self._limiter.acquire()
            try:
                sent = await client.send_file(dest_entity, str(item.path), **kwargs)
                return int(sent.id) if getattr(sent, "id", None) is not None else None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                wait_s, _, _, _ = classify_error(exc)
                if wait_s is not None:
                    log.warning(
                        "Pair #%d Telegram wait %ds during ZIP media upload.",
                        pair_id,
                        wait_s,
                    )
                    runtime.status = "waiting_flood"
                    runtime.flood_wait_until = time.time() + wait_s
                    await asyncio.sleep(wait_s)
                    runtime.flood_wait_until = 0.0
                    runtime.status = prev_status
                    continue
                if (
                    "videocontenttype" in type(exc).__name__.lower()
                    and "supports_streaming" in kwargs
                ):
                    kwargs.pop("supports_streaming", None)
                    continue
                raise
