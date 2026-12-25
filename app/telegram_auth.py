"""Telegram client lifecycle, web-driven login (OTP + 2FA with hint), and channel creation/management."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.database import Database
from app.security import mask_secret

log = logging.getLogger("mirror.telegram")

_TelegramClientCls: Optional[Any] = None
tg_errors: Optional[Any] = None
tg_functions: Optional[Any] = None
tg_utils: Optional[Any] = None
tg_types: Optional[Any] = None
TELETHON_AVAILABLE = False

try:
    from telethon import (
        TelegramClient as _ImportedTelegramClient,
    )
    from telethon import (
        errors as _tg_errors,
    )
    from telethon import (
        functions as _tg_functions,
    )
    from telethon import (
        utils as _tg_utils,
    )
    from telethon.tl import types as _tg_types

    _TelegramClientCls = _ImportedTelegramClient
    tg_errors = _tg_errors
    tg_functions = _tg_functions
    tg_utils = _tg_utils
    tg_types = _tg_types
    TELETHON_AVAILABLE = True
except ImportError:  # pragma: no cover - handled gracefully when testing without Telethon
    pass


_TME_LINK_RE = re.compile(
    r"^(?:https?://)?(?:t\.me|telegram\.me)/([A-Za-z0-9_]{4,})(?:/.*)?$",
    re.IGNORECASE,
)


def normalize_channel_ref(ref: str) -> str | int:
    """Normalize a channel reference (@user, https://t.me/user, or numeric ID) for Telethon."""
    cleaned = ref.strip()
    if not cleaned:
        raise ValueError("شناسه کانال خالی است.")

    if cleaned.lstrip("-").isdigit():
        return int(cleaned)

    match = _TME_LINK_RE.match(cleaned)
    if match:
        return match.group(1)

    return cleaned


def extract_entity_title(entity: Any, fallback: str = "") -> str:
    title = getattr(entity, "title", None)
    if title:
        return str(title)
    first = getattr(entity, "first_name", None) or ""
    last = getattr(entity, "last_name", None) or ""
    full = f"{first} {last}".strip()
    if full:
        return full
    username = getattr(entity, "username", None)
    if username:
        return f"@{username}"
    return fallback or str(getattr(entity, "id", ""))


def get_peer_id_safe(entity: Any) -> int:
    if tg_utils is not None:
        try:
            return int(tg_utils.get_peer_id(entity))
        except TypeError:
            pass
    return int(getattr(entity, "id", 0))


def humanize_telegram_error(exc: Exception) -> str:
    """Translate common Telethon auth & channel RPC errors into clear Persian messages."""
    name = type(exc).__name__
    wait_sec = getattr(exc, "seconds", None)
    if "FloodWait" in name and wait_sec is not None:
        return f"محدودیت موقت تلگرام (FloodWait): لطفاً {wait_sec} ثانیه صبر کرده و دوباره تلاش کنید."
    mapping = {
        "ApiIdInvalidError": "مقادیر API ID یا API Hash نامعتبر هستند. آن‌ها را از my.telegram.org بررسی کنید.",
        "PhoneNumberInvalidError": "شماره تلفن نامعتبر است. لطفاً همراه با کد کشور وارد کنید (مثلاً +989123456789).",
        "PhoneNumberBannedError": "این شماره توسط تلگرام مسدود شده است.",
        "PhoneNumberFloodError": "تعداد درخواست کد برای این شماره زیاد بوده است؛ مدتی بعد تلاش کنید.",
        "PhoneCodeInvalidError": "کد تایید واردشده اشتباه است. لطفاً دوباره بررسی کنید.",
        "PhoneCodeExpiredError": "کد تایید منقضی شده است. روی «ارسال مجدد کد» کلیک کنید.",
        "PasswordHashInvalidError": "رمز عبور دومرحله‌ای (2FA) اشتباه است. لطفاً دقیق‌تر وارد کنید.",
        "ChatTitleEmptyError": "عنوان کانال نمی‌تواند خالی باشد.",
        "ChannelsTooMuchError": "سقف تعداد کانال‌های مجاز در این اکانت تلگرام پر شده است.",
        "UserRestrictedError": "اکانت شما محدودیت ساخت کانال در تلگرام دارد.",
        "ChannelPrivateError": "کانال خصوصی است یا اکانت شما عضو آن نیست.",
        "ChatAdminRequiredError": "اکانت شما دسترسی ادمین برای تغییر یا مدیریت این کانال ندارد.",
    }
    if name in mapping:
        return mapping[name]
    return f"{name}: {exc}"


@dataclass
class _CachedEntity:
    entity: Any
    peer_id: int
    title: str
    cached_at: float


class TelegramSessionManager:
    """Manages Telethon TelegramClient, web OTP/2FA login, dialogs, and channel CRUD."""

    ENTITY_TTL_SECONDS = 600.0

    def __init__(
        self,
        db: Database,
        session_path: str,
        client_factory: Optional[Callable[..., Any]] = None,
    ) -> None:
        self._db = db
        self._session_path = session_path
        self._client_factory = client_factory
        self._lock = asyncio.Lock()
        self._client: Optional[Any] = None
        self._state: str = "disconnected"  # disconnected | awaiting_code | awaiting_password | authorized | error
        self._last_error: str = ""
        self._pending_phone: str = ""
        self._pending_code_hash: str = ""
        self._password_hint: str = ""
        self._me_info: Optional[Dict[str, Any]] = None
        self._entity_cache: Dict[str, _CachedEntity] = {}
        self._dialogs_loaded = False

    @property
    def client(self) -> Optional[Any]:
        return self._client

    @property
    def state(self) -> str:
        return self._state

    @property
    def is_authorized(self) -> bool:
        return self._state == "authorized" and self._client is not None

    def get_status(self) -> Dict[str, Any]:
        creds = self._db.get_telegram_credentials()
        connected = bool(self._client is not None and self._client.is_connected())
        return {
            "telethon_installed": TELETHON_AVAILABLE or self._client_factory is not None,
            "state": self._state,
            "connected": connected,
            "authorized": self.is_authorized,
            "configured": bool(creds["api_id"] and creds["api_hash"]),
            "api_id": creds["api_id"],
            "has_api_hash": bool(creds["api_hash"]),
            "api_hash_masked": mask_secret(creds["api_hash"]),
            "phone": creds["phone"],
            "pending_phone": self._pending_phone,
            "password_hint": self._password_hint,
            "account": self._me_info,
            "last_error": self._last_error,
        }

    def _build_client(self, api_id: int, api_hash: str) -> Any:
        if self._client_factory is not None:
            return self._client_factory(self._session_path, api_id, api_hash)
        if not TELETHON_AVAILABLE or _TelegramClientCls is None:
            raise RuntimeError("بسته Telethon نصب نیست. دستور pip install -r requirements.txt را اجرا کنید.")
        return _TelegramClientCls(
            self._session_path,
            api_id,
            api_hash,
            flood_sleep_threshold=24 * 60 * 60,
            request_retries=5,
            connection_retries=5,
            retry_delay=2,
            auto_reconnect=True,
        )

    async def save_credentials(
        self,
        api_id: int,
        api_hash: Optional[str],
        phone: str,
    ) -> Dict[str, Any]:
        current = self._db.get_telegram_credentials()
        effective_hash = (api_hash or "").strip() or current["api_hash"]
        if not effective_hash:
            raise ValueError("وارد کردن API Hash در تنظیم اولیه الزامی است.")

        creds_changed = (current["api_id"] != api_id) or (current["api_hash"] != effective_hash)
        self._db.save_telegram_credentials(api_id=api_id, api_hash=effective_hash, phone=phone)

        if creds_changed and self._client is not None:
            await self.disconnect()

        return self.get_status()

    async def connect(self) -> Dict[str, Any]:
        async with self._lock:
            creds = self._db.get_telegram_credentials()
            if not creds["api_id"] or not creds["api_hash"]:
                self._state = "disconnected"
                self._last_error = ""
                return self.get_status()

            try:
                if self._client is None:
                    self._client = self._build_client(int(creds["api_id"]), creds["api_hash"])

                if not self._client.is_connected():
                    await self._client.connect()

                if await self._client.is_user_authorized():
                    await self._load_me_locked()
                    self._state = "authorized"
                    self._last_error = ""
                    self._pending_phone = ""
                    self._pending_code_hash = ""
                    self._password_hint = ""
                    log.info(
                        "Telegram authorized as %s (id=%s)",
                        self._me_info.get("username") or self._me_info.get("display_name")
                        if self._me_info
                        else "unknown",
                        self._me_info.get("id") if self._me_info else "?",
                    )
                else:
                    if self._state not in {"awaiting_code", "awaiting_password"}:
                        self._state = "disconnected"
                    self._me_info = None
                    self._last_error = ""
            except Exception as exc:
                self._state = "error"
                self._last_error = humanize_telegram_error(exc)
                log.error("Telegram connection failed: %s", self._last_error)

            return self.get_status()

    async def ensure_connected(self) -> bool:
        """Reconnect transparently if the underlying MTProto socket dropped."""
        if not self.is_authorized or self._client is None:
            return False
        if self._client.is_connected():
            return True
        async with self._lock:
            if self._client is None:
                return False
            try:
                await self._client.connect()
                if await self._client.is_user_authorized():
                    if hasattr(self._client, "catch_up"):
                        await self._client.catch_up()
                    log.info("Telegram client reconnected cleanly.")
                    return True
            except Exception as exc:
                log.warning("Telegram reconnect attempt failed: %s", exc)
        return False

    async def send_login_code(
        self,
        phone: Optional[str] = None,
        api_id: Optional[int] = None,
        api_hash: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Save optional credentials, connect, and request OTP login code from Telegram."""
        if api_id is not None:
            current = self._db.get_telegram_credentials()
            effective_hash = (api_hash or "").strip() or current["api_hash"]
            if not effective_hash:
                raise ValueError("وارد کردن API Hash الزامی است.")
            creds_changed = (current["api_id"] != api_id) or (current["api_hash"] != effective_hash)
            self._db.save_telegram_credentials(
                api_id=api_id,
                api_hash=effective_hash,
                phone=phone if phone is not None else current["phone"],
            )
            if creds_changed and self._client is not None:
                await self.disconnect()

        async with self._lock:
            creds = self._db.get_telegram_credentials()
            if not creds["api_id"] or not creds["api_hash"]:
                raise ValueError("ابتدا API ID و API Hash را وارد کنید.")

            target_phone = (phone or creds["phone"] or "").strip()
            if not target_phone:
                raise ValueError("شماره تلفن تلگرام را وارد کنید (مثلاً +989123456789).")

            if target_phone != creds["phone"]:
                self._db.save_telegram_credentials(phone=target_phone)

            if self._client is None:
                self._client = self._build_client(int(creds["api_id"]), creds["api_hash"])
            if not self._client.is_connected():
                await self._client.connect()

            if await self._client.is_user_authorized():
                await self._load_me_locked()
                self._state = "authorized"
                self._last_error = ""
                self._password_hint = ""
                return self.get_status()

            try:
                sent = await self._client.send_code_request(target_phone)
                self._pending_phone = target_phone
                self._pending_code_hash = getattr(sent, "phone_code_hash", "")
                self._password_hint = ""
                self._state = "awaiting_code"
                self._last_error = ""
                log.info("Telegram verification code sent to %s", mask_secret(target_phone, 3))
            except Exception as exc:
                self._last_error = humanize_telegram_error(exc)
                log.error("Failed to send Telegram login code: %s", self._last_error)
                raise ValueError(self._last_error) from exc

            return self.get_status()

    async def verify_login_code(self, code: str) -> Dict[str, Any]:
        """Submit OTP code. If 2FA is active, transitions to awaiting_password and fetches password hint."""
        async with self._lock:
            if self._client is None or not self._pending_phone:
                raise ValueError("ابتدا درخواست ارسال کد ورود را ثبت کنید.")

            clean_code = re.sub(r"[\s-]+", "", code.strip())
            if not clean_code:
                raise ValueError("کد تایید نامعتبر است.")

            if not self._client.is_connected():
                await self._client.connect()

            try:
                await self._client.sign_in(
                    phone=self._pending_phone,
                    code=clean_code,
                    phone_code_hash=self._pending_code_hash or None,
                )
                await self._load_me_locked()
                self._state = "authorized"
                self._pending_code_hash = ""
                self._pending_phone = ""
                self._password_hint = ""
                self._last_error = ""
                log.info("Telegram login succeeded via OTP code.")
            except Exception as exc:
                exc_name = type(exc).__name__
                is_2fa = (
                    (tg_errors is not None and isinstance(exc, tg_errors.SessionPasswordNeededError))
                    or exc_name == "SessionPasswordNeededError"
                )
                if is_2fa:
                    self._state = "awaiting_password"
                    self._last_error = ""
                    self._password_hint = await self._fetch_2fa_hint_locked()
                    log.info("Telegram account requires 2FA cloud password.")
                    return self.get_status()

                self._last_error = humanize_telegram_error(exc)
                log.warning("Telegram OTP verification failed: %s", self._last_error)
                raise ValueError(self._last_error) from exc

            return self.get_status()

    async def _fetch_2fa_hint_locked(self) -> str:
        if self._client is None:
            return ""
        try:
            if tg_functions is not None and callable(self._client):
                pwd_info = await self._client(tg_functions.account.GetPasswordRequest())
                return str(getattr(pwd_info, "hint", "") or "")
            if hasattr(self._client, "get_password_hint"):
                return str(await self._client.get_password_hint() or "")
        except Exception:
            pass
        return ""

    async def verify_2fa_password(self, password: str) -> Dict[str, Any]:
        """Complete Telegram login using the account's 2FA cloud password."""
        async with self._lock:
            if self._client is None or self._state != "awaiting_password":
                raise ValueError("درخواست رمز دومرحله‌ای فعال نیست.")

            if not self._client.is_connected():
                await self._client.connect()

            try:
                await self._client.sign_in(password=password)
                await self._load_me_locked()
                self._state = "authorized"
                self._pending_code_hash = ""
                self._pending_phone = ""
                self._password_hint = ""
                self._last_error = ""
                log.info("Telegram login succeeded with 2FA password.")
            except Exception as exc:
                self._last_error = humanize_telegram_error(exc)
                log.warning("Telegram 2FA verification failed: %s", self._last_error)
                raise ValueError(self._last_error) from exc

            return self.get_status()

    async def reset_login_flow(self) -> Dict[str, Any]:
        """Cancel pending OTP/2FA login flow so user can enter a different phone or retry cleanly."""
        async with self._lock:
            if not self.is_authorized:
                self._state = "disconnected"
                self._pending_phone = ""
                self._pending_code_hash = ""
                self._password_hint = ""
                self._last_error = ""
            return self.get_status()

    async def disconnect(self) -> Dict[str, Any]:
        async with self._lock:
            self._entity_cache.clear()
            self._dialogs_loaded = False
            if self._client is not None:
                try:
                    await self._client.disconnect()
                except Exception as exc:
                    log.debug("Disconnect cleanup error: %s", exc)
                self._client = None
            self._state = "disconnected"
            self._me_info = None
            self._pending_code_hash = ""
            self._pending_phone = ""
            self._password_hint = ""
            log.info("Telegram client disconnected.")
            return self.get_status()

    async def logout(self) -> Dict[str, Any]:
        async with self._lock:
            self._entity_cache.clear()
            self._dialogs_loaded = False
            if self._client is not None:
                try:
                    if self._client.is_connected() and await self._client.is_user_authorized():
                        await self._client.log_out()
                except Exception as exc:
                    log.warning("Telegram log_out returned error: %s", exc)
                finally:
                    try:
                        await self._client.disconnect()
                    except Exception:
                        pass
                    self._client = None
            self._state = "disconnected"
            self._me_info = None
            self._pending_code_hash = ""
            self._pending_phone = ""
            self._password_hint = ""
            self._last_error = ""
            log.info("Logged out of Telegram session.")
            return self.get_status()

    async def _load_me_locked(self) -> None:
        if self._client is None:
            self._me_info = None
            return
        me = await self._client.get_me()
        if me is None:
            self._me_info = None
            return
        first = getattr(me, "first_name", None) or ""
        last = getattr(me, "last_name", None) or ""
        self._me_info = {
            "id": getattr(me, "id", None),
            "username": getattr(me, "username", None),
            "display_name": f"{first} {last}".strip() or getattr(me, "username", None) or str(getattr(me, "id", "")),
            "phone": mask_secret(str(getattr(me, "phone", "") or ""), 3),
        }

    # ------------------------------------------------------------------
    # Entity Resolution, Inspection, Dialogs, and Channel Management
    # ------------------------------------------------------------------

    async def resolve_entity(self, ref: str) -> Tuple[Any, int, str]:
        if not self.is_authorized or self._client is None:
            raise RuntimeError("حساب تلگرام متصل نیست.")

        cache_key = ref.strip().lower()
        now = time.monotonic()
        cached = self._entity_cache.get(cache_key)
        if cached and (now - cached.cached_at) < self.ENTITY_TTL_SECONDS:
            return cached.entity, cached.peer_id, cached.title

        normalized = normalize_channel_ref(ref)
        try:
            entity = await self._client.get_entity(normalized)
        except ValueError:
            if isinstance(normalized, int) and not self._dialogs_loaded:
                await self._client.get_dialogs(limit=200)
                self._dialogs_loaded = True
                entity = await self._client.get_entity(normalized)
            else:
                raise

        peer_id = get_peer_id_safe(entity)
        title = extract_entity_title(entity, fallback=ref)
        self._entity_cache[cache_key] = _CachedEntity(
            entity=entity,
            peer_id=peer_id,
            title=title,
            cached_at=now,
        )
        self._entity_cache[str(peer_id)] = self._entity_cache[cache_key]
        return entity, peer_id, title

    async def inspect_channel(self, ref: str) -> Dict[str, Any]:
        """Verify accessibility of any source or destination channel and return its metadata."""
        if not self.is_authorized or self._client is None:
            raise RuntimeError("ابتدا به اکانت تلگرام متصل شوید.")
        try:
            entity, peer_id, title = await self.resolve_entity(ref)
            latest = await self._client.get_messages(entity, limit=1)
            latest_id = int(latest[0].id) if latest else 0
        except Exception as exc:
            raise ValueError(humanize_telegram_error(exc)) from exc

        username = getattr(entity, "username", None)
        broadcast = bool(getattr(entity, "broadcast", False))
        megagroup = bool(getattr(entity, "megagroup", False))
        creator = bool(getattr(entity, "creator", False))
        admin_rights = getattr(entity, "admin_rights", None)
        can_post = creator or bool(getattr(admin_rights, "post_messages", False)) or (not broadcast)
        return {
            "peer_id": peer_id,
            "ref": f"@{username}" if username else str(peer_id),
            "title": title,
            "username": f"@{username}" if username else "",
            "type": "channel" if broadcast else ("supergroup" if megagroup else "group"),
            "can_post": can_post,
            "latest_message_id": latest_id,
        }

    async def list_dialogs(self, limit: int = 150) -> List[Dict[str, Any]]:
        if not self.is_authorized or self._client is None:
            raise RuntimeError("برای دریافت لیست کانال‌ها ابتدا به تلگرام متصل شوید.")

        dialogs = await self._client.get_dialogs(limit=max(1, min(limit, 300)))
        self._dialogs_loaded = True
        results: List[Dict[str, Any]] = []
        for dialog in dialogs:
            entity = getattr(dialog, "entity", None)
            if entity is None:
                continue
            is_channel = bool(getattr(dialog, "is_channel", False))
            is_group = bool(getattr(dialog, "is_group", False))
            if not (is_channel or is_group):
                continue

            peer_id = get_peer_id_safe(entity)
            username = getattr(entity, "username", None)
            broadcast = bool(getattr(entity, "broadcast", False))
            megagroup = bool(getattr(entity, "megagroup", False))
            chat_type = "channel" if broadcast else ("supergroup" if megagroup else "group")
            creator = bool(getattr(entity, "creator", False))
            admin_rights = getattr(entity, "admin_rights", None)
            can_post = creator or bool(getattr(admin_rights, "post_messages", False)) or (not broadcast)

            results.append(
                {
                    "peer_id": peer_id,
                    "ref": f"@{username}" if username else str(peer_id),
                    "title": extract_entity_title(entity),
                    "username": f"@{username}" if username else "",
                    "type": chat_type,
                    "can_post": can_post,
                    "creator": creator,
                }
            )
        return results

    async def create_channel(self, title: str, about: str = "") -> Dict[str, Any]:
        """Create a new private Telegram broadcast channel directly from the web panel."""
        if not self.is_authorized or self._client is None:
            raise RuntimeError("برای ساخت کانال جدید ابتدا باید به اکانت تلگرام متصل شوید.")
        clean_title = title.strip()
        clean_about = about.strip()
        if not clean_title:
            raise ValueError("عنوان کانال نمی‌تواند خالی باشد.")

        try:
            if tg_functions is not None and callable(self._client):
                updates = await self._client(
                    tg_functions.channels.CreateChannelRequest(
                        title=clean_title,
                        about=clean_about,
                        broadcast=True,
                        megagroup=False,
                    )
                )
                chats = getattr(updates, "chats", None) or []
                if not chats:
                    raise RuntimeError("کانال ساخته شد اما اطلاعات آن از تلگرام دریافت نشد.")
                channel = chats[0]
            elif hasattr(self._client, "create_channel"):
                channel = await self._client.create_channel(title=clean_title, about=clean_about)
            else:
                raise RuntimeError("کلاینت تلگرام از ساخت کانال پشتیبانی نمی‌کند.")
        except Exception as exc:
            raise ValueError(humanize_telegram_error(exc)) from exc

        peer_id = get_peer_id_safe(channel)
        resolved_title = extract_entity_title(channel, fallback=clean_title)
        self._entity_cache[str(peer_id)] = _CachedEntity(
            entity=channel,
            peer_id=peer_id,
            title=resolved_title,
            cached_at=time.monotonic(),
        )

        # Generate private invite link so user can open/share the cloned channel immediately
        invite_link = ""
        try:
            invite_link = await self._export_invite_for_entity(channel)
        except Exception as exc:
            log.debug("Could not auto-export invite link for new channel %s: %s", peer_id, exc)

        saved = self._db.upsert_managed_channel(
            peer_id=peer_id,
            title=resolved_title,
            about=clean_about,
            invite_link=invite_link,
            created_by_panel=True,
        )
        log.info("Created Telegram channel '%s' (peer_id=%s)", resolved_title, peer_id)
        return saved

    async def edit_channel(
        self,
        peer_id: int,
        title: Optional[str] = None,
        about: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Rename or update description of a channel managed by the user's account."""
        if not self.is_authorized or self._client is None:
            raise RuntimeError("حساب تلگرام متصل نیست.")
        if title is None and about is None:
            raise ValueError("عنوان جدید یا توضیحات جدید را وارد کنید.")

        try:
            entity, resolved_peer_id, current_title = await self.resolve_entity(str(peer_id))
            if title is not None and title.strip():
                new_title = title.strip()
                if tg_functions is not None and callable(self._client):
                    await self._client(
                        tg_functions.channels.EditTitleRequest(channel=entity, title=new_title)
                    )
                elif hasattr(self._client, "edit_channel_title"):
                    await self._client.edit_channel_title(entity, new_title)
                current_title = new_title

            if about is not None:
                new_about = about.strip()
                if tg_functions is not None and callable(self._client):
                    await self._client(
                        tg_functions.messages.EditChatAboutRequest(peer=entity, about=new_about)
                    )
                elif hasattr(self._client, "edit_channel_about"):
                    await self._client.edit_channel_about(entity, new_about)
        except Exception as exc:
            raise ValueError(humanize_telegram_error(exc)) from exc

        # Refresh entity cache title
        self._entity_cache[str(resolved_peer_id)] = _CachedEntity(
            entity=entity,
            peer_id=resolved_peer_id,
            title=current_title,
            cached_at=time.monotonic(),
        )
        saved = self._db.update_managed_channel_fields(
            peer_id=resolved_peer_id,
            title=current_title,
            about=about,
        )
        log.info("Updated Telegram channel %s (title='%s')", resolved_peer_id, current_title)
        return saved or {"peer_id": resolved_peer_id, "title": current_title, "about": about or ""}

    async def export_channel_invite(self, peer_id: int) -> Dict[str, Any]:
        """Export/create an invite link for a channel and store it in DB."""
        if not self.is_authorized or self._client is None:
            raise RuntimeError("حساب تلگرام متصل نیست.")
        try:
            entity, resolved_peer_id, title = await self.resolve_entity(str(peer_id))
            link = await self._export_invite_for_entity(entity)
        except Exception as exc:
            raise ValueError(humanize_telegram_error(exc)) from exc

        saved = self._db.update_managed_channel_fields(
            peer_id=resolved_peer_id,
            title=title,
            invite_link=link,
        )
        return {"peer_id": resolved_peer_id, "invite_link": link, "channel": saved}

    async def _export_invite_for_entity(self, entity: Any) -> str:
        if self._client is None:
            return ""
        if tg_functions is not None and callable(self._client):
            res = await self._client(tg_functions.messages.ExportChatInviteRequest(peer=entity))
            return str(getattr(res, "link", "") or "")
        if hasattr(self._client, "export_chat_invite"):
            return str(await self._client.export_chat_invite(entity) or "")
        return ""

    async def delete_channel(self, peer_id: int) -> None:
        """Delete a Telegram channel created/owned by the user."""
        if not self.is_authorized or self._client is None:
            raise RuntimeError("حساب تلگرام متصل نیست.")
        try:
            entity, resolved_peer_id, title = await self.resolve_entity(str(peer_id))
            if tg_functions is not None and callable(self._client):
                await self._client(tg_functions.channels.DeleteChannelRequest(channel=entity))
            elif hasattr(self._client, "delete_channel"):
                await self._client.delete_channel(entity)
        except Exception as exc:
            raise ValueError(humanize_telegram_error(exc)) from exc

        self._entity_cache.pop(str(resolved_peer_id), None)
        self._db.delete_managed_channel(resolved_peer_id)
        log.info("Deleted Telegram channel '%s' (peer_id=%s)", title, resolved_peer_id)
