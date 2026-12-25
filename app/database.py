"""Thread-safe SQLite persistence layer with WAL mode, migrations, and managed channels."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.config import AppConfig
from app.security import (
    SecretBox,
    generate_token,
    hash_password,
    hash_token,
    verify_password,
)

VALID_MEDIA_FILTERS = {
    "all",
    "video_photo",
    "video_only",
    "photo_only",
    "media_only",
    "text_only",
    "zip_media",
}


class Database:
    """Manages users, sessions, settings, managed channels, mirror pairs, and message history."""

    def __init__(self, db_path: Path | str, secret_box: SecretBox) -> None:
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._secret_box = secret_box
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.path),
            timeout=15.0,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._configure_and_migrate()

    def _configure_and_migrate(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute("PRAGMA foreign_keys=ON")

            with self._conn:
                self._conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS users (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                        password_hash TEXT NOT NULL,
                        created_at INTEGER NOT NULL,
                        updated_at INTEGER NOT NULL,
                        last_login_at INTEGER
                    );

                    CREATE TABLE IF NOT EXISTS web_sessions (
                        token_hash TEXT PRIMARY KEY,
                        user_id INTEGER NOT NULL,
                        csrf_token TEXT NOT NULL,
                        ip_address TEXT NOT NULL DEFAULT '',
                        user_agent TEXT NOT NULL DEFAULT '',
                        created_at INTEGER NOT NULL,
                        last_seen_at INTEGER NOT NULL,
                        expires_at INTEGER NOT NULL,
                        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
                    );
                    CREATE INDEX IF NOT EXISTS idx_web_sessions_user ON web_sessions(user_id);
                    CREATE INDEX IF NOT EXISTS idx_web_sessions_exp ON web_sessions(expires_at);

                    CREATE TABLE IF NOT EXISTS app_settings (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL,
                        updated_at INTEGER NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS managed_channels (
                        peer_id INTEGER PRIMARY KEY,
                        title TEXT NOT NULL,
                        about TEXT NOT NULL DEFAULT '',
                        username TEXT NOT NULL DEFAULT '',
                        invite_link TEXT NOT NULL DEFAULT '',
                        created_by_panel INTEGER NOT NULL DEFAULT 1,
                        created_at INTEGER NOT NULL,
                        updated_at INTEGER NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS mirror_pairs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name TEXT NOT NULL DEFAULT '',
                        source_ref TEXT NOT NULL,
                        destination_ref TEXT NOT NULL,
                        source_peer_id INTEGER,
                        destination_peer_id INTEGER,
                        source_title TEXT NOT NULL DEFAULT '',
                        destination_title TEXT NOT NULL DEFAULT '',
                        pair_key TEXT NOT NULL DEFAULT '',
                        enabled INTEGER NOT NULL DEFAULT 1,
                        mode TEXT NOT NULL DEFAULT 'copy',
                        sync_history INTEGER NOT NULL DEFAULT 1,
                        group_albums INTEGER NOT NULL DEFAULT 1,
                        start_from_id INTEGER NOT NULL DEFAULT 0,
                        last_message_id INTEGER NOT NULL DEFAULT 0,
                        media_filter TEXT NOT NULL DEFAULT 'video_photo',
                        include_keywords TEXT NOT NULL DEFAULT '',
                        exclude_keywords TEXT NOT NULL DEFAULT '',
                        text_prefix TEXT NOT NULL DEFAULT '',
                        text_suffix TEXT NOT NULL DEFAULT '',
                        replace_rules TEXT NOT NULL DEFAULT '[]',
                        created_at INTEGER NOT NULL,
                        updated_at INTEGER NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_mirror_pairs_enabled ON mirror_pairs(enabled);
                    CREATE INDEX IF NOT EXISTS idx_mirror_pairs_key ON mirror_pairs(pair_key);

                    CREATE TABLE IF NOT EXISTS progress (
                        pair_key TEXT PRIMARY KEY,
                        last_id INTEGER NOT NULL DEFAULT 0
                    );

                    CREATE TABLE IF NOT EXISTS copied_messages (
                        pair_key TEXT NOT NULL,
                        source_message_id INTEGER NOT NULL,
                        destination_message_id INTEGER,
                        status TEXT NOT NULL,
                        error TEXT,
                        processed_at INTEGER NOT NULL,
                        pair_id INTEGER,
                        message_type TEXT NOT NULL DEFAULT 'message',
                        preview TEXT NOT NULL DEFAULT '',
                        PRIMARY KEY (pair_key, source_message_id)
                    );
                    """
                )

                # Safe schema upgrade for pre-existing v1 copied_messages tables
                existing_cols = {
                    row["name"]
                    for row in self._conn.execute(
                        "PRAGMA table_info(copied_messages)"
                    ).fetchall()
                }
                if "pair_id" not in existing_cols:
                    self._conn.execute(
                        "ALTER TABLE copied_messages ADD COLUMN pair_id INTEGER"
                    )
                if "message_type" not in existing_cols:
                    self._conn.execute(
                        "ALTER TABLE copied_messages ADD COLUMN message_type TEXT NOT NULL DEFAULT 'message'"
                    )
                if "preview" not in existing_cols:
                    self._conn.execute(
                        "ALTER TABLE copied_messages ADD COLUMN preview TEXT NOT NULL DEFAULT ''"
                    )

                self._conn.executescript(
                    """
                    CREATE INDEX IF NOT EXISTS idx_copied_pair_status_time
                        ON copied_messages(pair_key, status, processed_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_copied_pair_id_status
                        ON copied_messages(pair_id, status, processed_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_copied_processed_at
                        ON copied_messages(processed_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_copied_type
                        ON copied_messages(status, message_type);
                    """
                )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def bootstrap_from_config(self, config: AppConfig) -> None:
        """Seed initial runtime defaults inside SQLite (no .env required)."""
        defaults = {
            "min_interval_seconds": str(config.min_interval_seconds),
            "max_messages_per_minute": str(config.max_messages_per_minute),
            "track_interval_seconds": str(config.track_interval_seconds),
            "auto_start_mirror": "1" if config.auto_start_mirror else "0",
            "log_level": config.log_level,
        }
        now = int(time.time())
        with self._lock, self._conn:
            for key, value in defaults.items():
                self._conn.execute(
                    "INSERT OR IGNORE INTO app_settings(key, value, updated_at) VALUES (?, ?, ?)",
                    (key, value, now),
                )

    # ------------------------------------------------------------------
    # Users & Auth Sessions
    # ------------------------------------------------------------------

    def has_users(self) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT 1 FROM users LIMIT 1").fetchone()
            return row is not None

    def create_user(self, username: str, password: str) -> Dict[str, Any]:
        clean_user = username.strip()
        if len(clean_user) < 3 or len(clean_user) > 64:
            raise ValueError("نام کاربری باید بین ۳ تا ۶۴ کاراکتر باشد.")
        pw_hash = hash_password(password)
        now = int(time.time())
        with self._lock, self._conn:
            cur = self._conn.execute(
                """INSERT INTO users (username, password_hash, created_at, updated_at)
                   VALUES (?, ?, ?, ?)""",
                (clean_user, pw_hash, now, now),
            )
            user_id = cur.lastrowid
        return self.get_user_by_id(int(user_id))  # type: ignore[arg-type]

    def get_user_by_id(self, user_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, username, created_at, updated_at, last_login_at FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            return dict(row) if row else None

    def authenticate_user(
        self, username: str, password: str
    ) -> Optional[Dict[str, Any]]:
        clean_user = username.strip()
        if not clean_user or not password:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT id, username, password_hash, created_at, updated_at, last_login_at "
                "FROM users WHERE username = ?",
                (clean_user,),
            ).fetchone()
            if not row or not verify_password(password, row["password_hash"]):
                return None
            now = int(time.time())
            with self._conn:
                self._conn.execute(
                    "UPDATE users SET last_login_at = ? WHERE id = ?",
                    (now, row["id"]),
                )
            return {
                "id": row["id"],
                "username": row["username"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "last_login_at": now,
            }

    def update_user_credentials(
        self,
        user_id: int,
        current_password: str,
        new_username: Optional[str] = None,
        new_password: Optional[str] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, username, password_hash FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            if not row:
                raise ValueError("کاربر یافت نشد.")
            if not verify_password(current_password, row["password_hash"]):
                raise PermissionError("رمز عبور فعلی اشتباه است.")

            target_username = row["username"]
            if new_username is not None and new_username.strip():
                candidate = new_username.strip()
                if len(candidate) < 3 or len(candidate) > 64:
                    raise ValueError("نام کاربری باید بین ۳ تا ۶۴ کاراکتر باشد.")
                target_username = candidate

            target_hash = row["password_hash"]
            if new_password is not None and new_password != "":
                target_hash = hash_password(new_password)

            now = int(time.time())
            with self._conn:
                self._conn.execute(
                    """UPDATE users
                       SET username = ?, password_hash = ?, updated_at = ?
                       WHERE id = ?""",
                    (target_username, target_hash, now, user_id),
                )
            return self.get_user_by_id(user_id)  # type: ignore[return-value]

    def create_session(
        self,
        user_id: int,
        ttl_hours: int,
        ip_address: str = "",
        user_agent: str = "",
    ) -> Tuple[str, str, int]:
        raw_token = generate_token(32)
        csrf_token = generate_token(24)
        token_digest = hash_token(raw_token)
        now = int(time.time())
        expires_at = now + ttl_hours * 3600

        with self._lock, self._conn:
            self._conn.execute("DELETE FROM web_sessions WHERE expires_at <= ?", (now,))
            self._conn.execute(
                """INSERT INTO web_sessions
                   (token_hash, user_id, csrf_token, ip_address, user_agent, created_at, last_seen_at, expires_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    token_digest,
                    user_id,
                    csrf_token,
                    ip_address[:128],
                    user_agent[:256],
                    now,
                    now,
                    expires_at,
                ),
            )
        return raw_token, csrf_token, expires_at

    def get_session(self, raw_token: str) -> Optional[Dict[str, Any]]:
        if not raw_token:
            return None
        digest = hash_token(raw_token)
        now = int(time.time())
        with self._lock:
            row = self._conn.execute(
                """SELECT s.token_hash, s.user_id, s.csrf_token, s.ip_address, s.user_agent,
                          s.created_at, s.last_seen_at, s.expires_at, u.username
                   FROM web_sessions s
                   JOIN users u ON u.id = s.user_id
                   WHERE s.token_hash = ?""",
                (digest,),
            ).fetchone()
            if not row:
                return None
            if row["expires_at"] <= now:
                with self._conn:
                    self._conn.execute(
                        "DELETE FROM web_sessions WHERE token_hash = ?", (digest,)
                    )
                return None
            if now - row["last_seen_at"] >= 60:
                with self._conn:
                    self._conn.execute(
                        "UPDATE web_sessions SET last_seen_at = ? WHERE token_hash = ?",
                        (now, digest),
                    )
            return dict(row)

    def delete_session(self, raw_token: str) -> None:
        if not raw_token:
            return
        digest = hash_token(raw_token)
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM web_sessions WHERE token_hash = ?", (digest,)
            )

    def delete_all_user_sessions(
        self, user_id: int, except_token_hash: Optional[str] = None
    ) -> int:
        with self._lock, self._conn:
            if except_token_hash:
                cur = self._conn.execute(
                    "DELETE FROM web_sessions WHERE user_id = ? AND token_hash != ?",
                    (user_id, except_token_hash),
                )
            else:
                cur = self._conn.execute(
                    "DELETE FROM web_sessions WHERE user_id = ?",
                    (user_id,),
                )
            return cur.rowcount

    def list_user_sessions(
        self, user_id: int, current_token_hash: str
    ) -> List[Dict[str, Any]]:
        now = int(time.time())
        with self._lock:
            rows = self._conn.execute(
                """SELECT token_hash, ip_address, user_agent, created_at, last_seen_at, expires_at
                   FROM web_sessions
                   WHERE user_id = ? AND expires_at > ?
                   ORDER BY last_seen_at DESC""",
                (user_id, now),
            ).fetchall()
            return [
                {
                    "id": row["token_hash"][:12],
                    "ip_address": row["ip_address"],
                    "user_agent": row["user_agent"],
                    "created_at": row["created_at"],
                    "last_seen_at": row["last_seen_at"],
                    "expires_at": row["expires_at"],
                    "is_current": row["token_hash"] == current_token_hash,
                }
                for row in rows
            ]

    def revoke_session_by_prefix(self, user_id: int, id_prefix: str) -> bool:
        if not id_prefix or len(id_prefix) < 8:
            return False
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM web_sessions WHERE user_id = ? AND token_hash LIKE ?",
                (user_id, f"{id_prefix}%"),
            )
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------

    def get_setting(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM app_settings WHERE key = ?",
                (key,),
            ).fetchone()
            return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        now = int(time.time())
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT INTO app_settings(key, value, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at""",
                (key, value, now),
            )

    def get_telegram_credentials(self) -> Dict[str, Any]:
        raw_id = self.get_setting("tg_api_id", "")
        api_id: Optional[int] = None
        if raw_id:
            try:
                api_id = int(raw_id)
            except ValueError:
                api_id = None
        encrypted_hash = self.get_setting("tg_api_hash", "")
        api_hash = self._secret_box.decrypt(encrypted_hash) if encrypted_hash else ""
        phone = self.get_setting("tg_phone", "")
        return {"api_id": api_id, "api_hash": api_hash, "phone": phone}

    def save_telegram_credentials(
        self,
        api_id: Optional[int] = None,
        api_hash: Optional[str] = None,
        phone: Optional[str] = None,
    ) -> None:
        if api_id is not None:
            self.set_setting("tg_api_id", str(api_id))
        if api_hash is not None and api_hash.strip():
            self.set_setting("tg_api_hash", self._secret_box.encrypt(api_hash.strip()))
        if phone is not None:
            self.set_setting("tg_phone", phone.strip())

    def get_runtime_settings(self) -> Dict[str, Any]:
        min_interval = float(self.get_setting("min_interval_seconds", "3.0") or "3.0")
        max_per_min = int(self.get_setting("max_messages_per_minute", "20") or "20")
        track_interval = int(self.get_setting("track_interval_seconds", "45") or "45")
        auto_start = self.get_setting("auto_start_mirror", "1") in {"1", "true", "yes"}
        log_level = self.get_setting("log_level", "INFO").upper()
        return {
            "min_interval_seconds": max(0.0, min_interval),
            "max_messages_per_minute": max(1, max_per_min),
            "track_interval_seconds": max(10, min(3600, track_interval)),
            "auto_start_mirror": auto_start,
            "log_level": log_level,
        }

    def save_runtime_settings(
        self,
        min_interval_seconds: Optional[float] = None,
        max_messages_per_minute: Optional[int] = None,
        track_interval_seconds: Optional[int] = None,
        auto_start_mirror: Optional[bool] = None,
        log_level: Optional[str] = None,
    ) -> Dict[str, Any]:
        if min_interval_seconds is not None:
            self.set_setting(
                "min_interval_seconds", str(max(0.0, float(min_interval_seconds)))
            )
        if max_messages_per_minute is not None:
            self.set_setting(
                "max_messages_per_minute", str(max(1, int(max_messages_per_minute)))
            )
        if track_interval_seconds is not None:
            self.set_setting(
                "track_interval_seconds",
                str(max(10, min(3600, int(track_interval_seconds)))),
            )
        if auto_start_mirror is not None:
            self.set_setting("auto_start_mirror", "1" if auto_start_mirror else "0")
        if log_level is not None:
            self.set_setting("log_level", log_level.upper())
        return self.get_runtime_settings()

    # ------------------------------------------------------------------
    # Managed Channels (Created / Edited inside Web Panel)
    # ------------------------------------------------------------------

    def upsert_managed_channel(
        self,
        peer_id: int,
        title: str,
        about: str = "",
        username: str = "",
        invite_link: str = "",
        created_by_panel: bool = True,
    ) -> Dict[str, Any]:
        now = int(time.time())
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT INTO managed_channels
                   (peer_id, title, about, username, invite_link, created_by_panel, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(peer_id) DO UPDATE SET
                       title = excluded.title,
                       about = CASE WHEN excluded.about != '' THEN excluded.about ELSE managed_channels.about END,
                       username = CASE WHEN excluded.username != '' THEN excluded.username ELSE managed_channels.username END,
                       invite_link = CASE WHEN excluded.invite_link != '' THEN excluded.invite_link ELSE managed_channels.invite_link END,
                       updated_at = excluded.updated_at""",
                (
                    peer_id,
                    title.strip(),
                    about.strip(),
                    username.strip(),
                    invite_link.strip(),
                    1 if created_by_panel else 0,
                    now,
                    now,
                ),
            )
            # Keep destination_title in sync for any mirror pairs pointing to this channel
            self._conn.execute(
                "UPDATE mirror_pairs SET destination_title = ?, updated_at = ? WHERE destination_peer_id = ?",
                (title.strip(), now, peer_id),
            )
        return self.get_managed_channel(peer_id)  # type: ignore[return-value]

    def get_managed_channel(self, peer_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM managed_channels WHERE peer_id = ?", (peer_id,)
            ).fetchone()
            if not row:
                return None
            data = dict(row)
            data["created_by_panel"] = bool(data["created_by_panel"])
            return data

    def list_managed_channels(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM managed_channels ORDER BY updated_at DESC"
            ).fetchall()
            out: List[Dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                d["created_by_panel"] = bool(d["created_by_panel"])
                out.append(d)
            return out

    def update_managed_channel_fields(
        self,
        peer_id: int,
        title: Optional[str] = None,
        about: Optional[str] = None,
        invite_link: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        existing = self.get_managed_channel(peer_id)
        if not existing:
            if title:
                return self.upsert_managed_channel(
                    peer_id=peer_id,
                    title=title,
                    about=about or "",
                    invite_link=invite_link or "",
                    created_by_panel=False,
                )
            return None
        now = int(time.time())
        new_title = title.strip() if title is not None else existing["title"]
        new_about = about.strip() if about is not None else existing["about"]
        new_link = (
            invite_link.strip() if invite_link is not None else existing["invite_link"]
        )
        with self._lock, self._conn:
            self._conn.execute(
                """UPDATE managed_channels
                   SET title = ?, about = ?, invite_link = ?, updated_at = ?
                   WHERE peer_id = ?""",
                (new_title, new_about, new_link, now, peer_id),
            )
            self._conn.execute(
                "UPDATE mirror_pairs SET destination_title = ?, updated_at = ? WHERE destination_peer_id = ?",
                (new_title, now, peer_id),
            )
        return self.get_managed_channel(peer_id)

    def delete_managed_channel(self, peer_id: int) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM managed_channels WHERE peer_id = ?", (peer_id,)
            )
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Mirror Pairs
    # ------------------------------------------------------------------

    @staticmethod
    def _serialize_pair(row: sqlite3.Row) -> Dict[str, Any]:
        data = dict(row)
        data["enabled"] = bool(data["enabled"])
        data["sync_history"] = bool(data["sync_history"])
        data["group_albums"] = bool(data["group_albums"])
        try:
            rules = json.loads(data.get("replace_rules") or "[]")
            data["replace_rules"] = rules if isinstance(rules, list) else []
        except json.JSONDecodeError:
            data["replace_rules"] = []
        return data

    def count_pairs(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM mirror_pairs"
            ).fetchone()
            return int(row["cnt"])

    def list_pairs(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM mirror_pairs ORDER BY id ASC"
            ).fetchall()
            pairs = [self._serialize_pair(r) for r in rows]
            stats_rows = self._conn.execute(
                """SELECT pair_key, pair_id, status, message_type, COUNT(*) AS cnt
                   FROM copied_messages
                   GROUP BY pair_key, pair_id, status, message_type"""
            ).fetchall()

            def empty_stat() -> Dict[str, int]:
                return {
                    "copied": 0,
                    "failed": 0,
                    "skipped": 0,
                    "videos": 0,
                    "photos": 0,
                    "albums": 0,
                }

            stats_by_id: Dict[int, Dict[str, int]] = {}
            stats_by_key: Dict[str, Dict[str, int]] = {}
            for sr in stats_rows:
                status = sr["status"]
                mtype = sr["message_type"]
                cnt = int(sr["cnt"])
                target: Optional[Dict[str, int]] = None
                if sr["pair_id"] is not None:
                    target = stats_by_id.setdefault(int(sr["pair_id"]), empty_stat())
                elif sr["pair_key"]:
                    target = stats_by_key.setdefault(str(sr["pair_key"]), empty_stat())
                if target is None:
                    continue
                if status in ("copied", "failed", "skipped"):
                    target[status] += cnt
                if status == "copied":
                    if mtype == "video":
                        target["videos"] += cnt
                    elif mtype == "photo":
                        target["photos"] += cnt
                    elif mtype == "album":
                        target["albums"] += cnt

            for pair in pairs:
                pid = int(pair["id"])
                pkey = str(pair["pair_key"] or "")
                s_id = stats_by_id.get(pid, empty_stat())
                s_key = stats_by_key.get(pkey, empty_stat()) if pkey else empty_stat()
                pair["stats"] = {k: s_id[k] + s_key[k] for k in s_id}
            return pairs

    def get_pair(self, pair_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM mirror_pairs WHERE id = ?",
                (pair_id,),
            ).fetchone()
            if not row:
                return None
            pair = self._serialize_pair(row)
            pair["stats"] = self.get_pair_stats(pair_id, pair.get("pair_key", ""))
            return pair

    def get_pair_stats(self, pair_id: int, pair_key: str = "") -> Dict[str, int]:
        counts = {
            "copied": 0,
            "failed": 0,
            "skipped": 0,
            "videos": 0,
            "photos": 0,
            "albums": 0,
        }
        with self._lock:
            if pair_key:
                rows = self._conn.execute(
                    """SELECT status, message_type, COUNT(*) AS cnt
                       FROM copied_messages
                       WHERE pair_id = ? OR (pair_id IS NULL AND pair_key = ?)
                       GROUP BY status, message_type""",
                    (pair_id, pair_key),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """SELECT status, message_type, COUNT(*) AS cnt
                       FROM copied_messages
                       WHERE pair_id = ?
                       GROUP BY status, message_type""",
                    (pair_id,),
                ).fetchall()
            for r in rows:
                cnt = int(r["cnt"])
                st = r["status"]
                mt = r["message_type"]
                if st in ("copied", "failed", "skipped"):
                    counts[st] += cnt
                if st == "copied":
                    if mt == "video":
                        counts["videos"] += cnt
                    elif mt == "photo":
                        counts["photos"] += cnt
                    elif mt == "album":
                        counts["albums"] += cnt
        return counts

    def create_pair(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        now = int(time.time())
        source_ref = str(payload["source_ref"]).strip()
        dest_ref = str(payload["destination_ref"]).strip()
        if not source_ref or not dest_ref:
            raise ValueError("کانال مبدا و کانال مقصد الزامی هستند.")
        name = str(payload.get("name") or f"{source_ref} → {dest_ref}").strip()
        mode = payload.get("mode", "copy")
        if mode not in {"copy", "forward"}:
            raise ValueError("حالت ارسال باید copy یا forward باشد.")
        media_filter = payload.get("media_filter", "video_photo")
        if media_filter not in VALID_MEDIA_FILTERS:
            raise ValueError("فیلتر نوع محتوا نامعتبر است.")

        replace_rules_json = json.dumps(
            payload.get("replace_rules") or [], ensure_ascii=False
        )
        start_from_id = max(0, int(payload.get("start_from_id") or 0))
        dest_peer_id = payload.get("destination_peer_id")
        dest_title = str(payload.get("destination_title") or "")

        with self._lock, self._conn:
            cur = self._conn.execute(
                """INSERT INTO mirror_pairs (
                       name, source_ref, destination_ref, destination_peer_id, destination_title,
                       enabled, mode, sync_history, group_albums, start_from_id, last_message_id,
                       media_filter, include_keywords, exclude_keywords,
                       text_prefix, text_suffix, replace_rules, created_at, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    name,
                    source_ref,
                    dest_ref,
                    dest_peer_id,
                    dest_title,
                    1 if payload.get("enabled", True) else 0,
                    mode,
                    1 if payload.get("sync_history", True) else 0,
                    1 if payload.get("group_albums", True) else 0,
                    start_from_id,
                    start_from_id,
                    media_filter,
                    str(payload.get("include_keywords") or "").strip(),
                    str(payload.get("exclude_keywords") or "").strip(),
                    str(payload.get("text_prefix") or ""),
                    str(payload.get("text_suffix") or ""),
                    replace_rules_json,
                    now,
                    now,
                ),
            )
            pair_id = int(cur.lastrowid)
        return self.get_pair(pair_id)  # type: ignore[return-value]

    def update_pair(
        self, pair_id: int, payload: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        existing = self.get_pair(pair_id)
        if not existing:
            return None

        updates: Dict[str, Any] = {}
        for field in (
            "name",
            "source_ref",
            "destination_ref",
            "include_keywords",
            "exclude_keywords",
        ):
            if field in payload and payload[field] is not None:
                updates[field] = str(payload[field]).strip()

        for raw_field in ("text_prefix", "text_suffix"):
            if raw_field in payload and payload[raw_field] is not None:
                updates[raw_field] = str(payload[raw_field])

        for bool_field in ("enabled", "sync_history", "group_albums"):
            if bool_field in payload and payload[bool_field] is not None:
                updates[bool_field] = 1 if payload[bool_field] else 0

        if "mode" in payload and payload["mode"] is not None:
            if payload["mode"] not in {"copy", "forward"}:
                raise ValueError("حالت ارسال نامعتبر است.")
            updates["mode"] = payload["mode"]

        if "media_filter" in payload and payload["media_filter"] is not None:
            if payload["media_filter"] not in VALID_MEDIA_FILTERS:
                raise ValueError("فیلتر نوع محتوا نامعتبر است.")
            updates["media_filter"] = payload["media_filter"]

        if "start_from_id" in payload and payload["start_from_id"] is not None:
            updates["start_from_id"] = max(0, int(payload["start_from_id"]))

        if "replace_rules" in payload and payload["replace_rules"] is not None:
            updates["replace_rules"] = json.dumps(
                payload["replace_rules"], ensure_ascii=False
            )

        if (
            "source_ref" in updates and updates["source_ref"] != existing["source_ref"]
        ) or (
            "destination_ref" in updates
            and updates["destination_ref"] != existing["destination_ref"]
        ):
            updates["source_peer_id"] = None
            updates["destination_peer_id"] = None
            updates["source_title"] = ""
            updates["destination_title"] = ""
            updates["pair_key"] = ""

        if not updates:
            return existing

        updates["updated_at"] = int(time.time())
        set_clause = ", ".join(f"{col} = ?" for col in updates.keys())
        values = list(updates.values()) + [pair_id]

        with self._lock, self._conn:
            self._conn.execute(
                f"UPDATE mirror_pairs SET {set_clause} WHERE id = ?", values
            )
        return self.get_pair(pair_id)

    def delete_pair(self, pair_id: int) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM mirror_pairs WHERE id = ?", (pair_id,)
            )
            return cur.rowcount > 0

    def update_pair_resolution(
        self,
        pair_id: int,
        source_peer_id: int,
        destination_peer_id: int,
        source_title: str,
        destination_title: str,
    ) -> str:
        pair_key = f"{source_peer_id}:{destination_peer_id}"
        now = int(time.time())
        with self._lock, self._conn:
            legacy_row = self._conn.execute(
                "SELECT last_id FROM progress WHERE pair_key = ?", (pair_key,)
            ).fetchone()
            legacy_last = int(legacy_row["last_id"]) if legacy_row else 0

            pair_row = self._conn.execute(
                "SELECT last_message_id, start_from_id FROM mirror_pairs WHERE id = ?",
                (pair_id,),
            ).fetchone()
            current_last = int(pair_row["last_message_id"]) if pair_row else 0
            start_from = int(pair_row["start_from_id"]) if pair_row else 0
            merged_last = max(current_last, legacy_last, start_from)

            self._conn.execute(
                """UPDATE mirror_pairs
                   SET source_peer_id = ?, destination_peer_id = ?,
                       source_title = ?, destination_title = ?,
                       pair_key = ?, last_message_id = ?, updated_at = ?
                   WHERE id = ?""",
                (
                    source_peer_id,
                    destination_peer_id,
                    source_title,
                    destination_title,
                    pair_key,
                    merged_last,
                    now,
                    pair_id,
                ),
            )
            self._conn.execute(
                "UPDATE copied_messages SET pair_id = ? WHERE pair_id IS NULL AND pair_key = ?",
                (pair_id, pair_key),
            )
        return pair_key

    def reset_pair_cursor(
        self, pair_id: int, new_last_id: int = 0, clear_history: bool = False
    ) -> Optional[Dict[str, Any]]:
        pair = self.get_pair(pair_id)
        if not pair:
            return None
        safe_id = max(0, int(new_last_id))
        now = int(time.time())
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE mirror_pairs SET last_message_id = ?, start_from_id = ?, updated_at = ? WHERE id = ?",
                (safe_id, safe_id, now, pair_id),
            )
            if pair.get("pair_key"):
                self._conn.execute(
                    """INSERT INTO progress(pair_key, last_id) VALUES (?, ?)
                       ON CONFLICT(pair_key) DO UPDATE SET last_id = excluded.last_id""",
                    (pair["pair_key"], safe_id),
                )
            if clear_history:
                if pair.get("pair_key"):
                    self._conn.execute(
                        "DELETE FROM copied_messages WHERE pair_id = ? OR pair_key = ?",
                        (pair_id, pair["pair_key"]),
                    )
                else:
                    self._conn.execute(
                        "DELETE FROM copied_messages WHERE pair_id = ?",
                        (pair_id,),
                    )
        return self.get_pair(pair_id)

    # ------------------------------------------------------------------
    # Message Progress & History
    # ------------------------------------------------------------------

    def get_pair_last_id(self, pair_id: int, pair_key: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT last_message_id FROM mirror_pairs WHERE id = ?", (pair_id,)
            ).fetchone()
            pair_last = int(row["last_message_id"]) if row else 0
            prog_row = self._conn.execute(
                "SELECT last_id FROM progress WHERE pair_key = ?", (pair_key,)
            ).fetchone()
            prog_last = int(prog_row["last_id"]) if prog_row else 0
            return max(pair_last, prog_last)

    def get_message_status(
        self, pair_key: str, source_message_id: int
    ) -> Optional[str]:
        with self._lock:
            row = self._conn.execute(
                "SELECT status FROM copied_messages WHERE pair_key = ? AND source_message_id = ?",
                (pair_key, source_message_id),
            ).fetchone()
            return str(row["status"]) if row else None

    def record_message(
        self,
        pair_id: int,
        pair_key: str,
        source_message_id: int,
        status: str,
        destination_message_id: Optional[int] = None,
        error: Optional[str] = None,
        message_type: str = "message",
        preview: str = "",
        advance_cursor: bool = True,
    ) -> None:
        now = int(time.time())
        clean_preview = (preview or "").replace("\n", " ").strip()[:180]
        clean_error = (error or "")[:1000] if error else None
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT INTO copied_messages
                   (pair_key, source_message_id, destination_message_id, status, error,
                    processed_at, pair_id, message_type, preview)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(pair_key, source_message_id) DO UPDATE SET
                       destination_message_id = excluded.destination_message_id,
                       status = excluded.status,
                       error = excluded.error,
                       processed_at = excluded.processed_at,
                       pair_id = COALESCE(excluded.pair_id, copied_messages.pair_id),
                       message_type = excluded.message_type,
                       preview = CASE
                           WHEN excluded.preview != '' THEN excluded.preview
                           ELSE copied_messages.preview
                       END""",
                (
                    pair_key,
                    source_message_id,
                    destination_message_id,
                    status,
                    clean_error,
                    now,
                    pair_id,
                    message_type,
                    clean_preview,
                ),
            )
            if advance_cursor:
                self._conn.execute(
                    """INSERT INTO progress(pair_key, last_id) VALUES (?, ?)
                       ON CONFLICT(pair_key) DO UPDATE SET last_id = MAX(last_id, excluded.last_id)""",
                    (pair_key, source_message_id),
                )
                self._conn.execute(
                    """UPDATE mirror_pairs
                       SET last_message_id = MAX(last_message_id, ?), updated_at = ?
                       WHERE id = ?""",
                    (source_message_id, now, pair_id),
                )

    def list_messages(
        self,
        pair_id: Optional[int] = None,
        status: Optional[str] = None,
        search: Optional[str] = None,
        page: int = 1,
        page_size: int = 50,
    ) -> Dict[str, Any]:
        safe_page = max(1, page)
        safe_size = min(200, max(1, page_size))
        offset = (safe_page - 1) * safe_size

        where_clauses: List[str] = []
        params: List[Any] = []

        if pair_id is not None:
            where_clauses.append("m.pair_id = ?")
            params.append(pair_id)
        if status and status != "all":
            where_clauses.append("m.status = ?")
            params.append(status)
        if search and search.strip():
            term = f"%{search.strip()}%"
            where_clauses.append(
                "(CAST(m.source_message_id AS TEXT) LIKE ? OR "
                "CAST(COALESCE(m.destination_message_id, '') AS TEXT) LIKE ? OR "
                "m.preview LIKE ? OR COALESCE(m.error, '') LIKE ?)"
            )
            params.extend([term, term, term, term])

        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

        with self._lock:
            total_row = self._conn.execute(
                f"SELECT COUNT(*) AS cnt FROM copied_messages m {where_sql}",
                params,
            ).fetchone()
            total = int(total_row["cnt"])

            rows = self._conn.execute(
                f"""SELECT m.pair_key, m.pair_id, m.source_message_id, m.destination_message_id,
                           m.status, m.error, m.processed_at, m.message_type, m.preview,
                           COALESCE(p.name, m.pair_key) AS pair_name
                    FROM copied_messages m
                    LEFT JOIN mirror_pairs p ON p.id = m.pair_id
                    {where_sql}
                    ORDER BY m.processed_at DESC, m.source_message_id DESC
                    LIMIT ? OFFSET ?""",
                params + [safe_size, offset],
            ).fetchall()

        return {
            "items": [dict(r) for r in rows],
            "total": total,
            "page": safe_page,
            "page_size": safe_size,
            "total_pages": max(1, (total + safe_size - 1) // safe_size),
        }

    def list_failed_message_ids(self, pair_id: int, limit: int = 200) -> List[int]:
        with self._lock:
            rows = self._conn.execute(
                """SELECT source_message_id
                   FROM copied_messages
                   WHERE pair_id = ? AND status = 'failed'
                   ORDER BY source_message_id ASC
                   LIMIT ?""",
                (pair_id, limit),
            ).fetchall()
            return [int(r["source_message_id"]) for r in rows]

    def take_legacy_protected_failed_ids(
        self, pair_id: int, limit: int = 200
    ) -> List[int]:
        """Drop legacy "protected content" refusals so those messages get re-cloned for real."""
        marker = "%محافظت محتوا%"
        with self._lock, self._conn:
            rows = self._conn.execute(
                """SELECT source_message_id
                   FROM copied_messages
                   WHERE pair_id = ? AND status = 'failed' AND error LIKE ?
                   ORDER BY source_message_id ASC
                   LIMIT ?""",
                (pair_id, marker, limit),
            ).fetchall()
            ids = [int(r["source_message_id"]) for r in rows]
            if ids:
                placeholders = ",".join("?" for _ in ids)
                self._conn.execute(
                    f"""DELETE FROM copied_messages
                        WHERE pair_id = ? AND source_message_id IN ({placeholders})""",
                    [pair_id, *ids],
                )
            return ids

    def get_overview_stats(self) -> Dict[str, Any]:
        with self._lock:
            status_rows = self._conn.execute(
                "SELECT status, message_type, COUNT(*) AS cnt FROM copied_messages GROUP BY status, message_type"
            ).fetchall()
            counts = {
                "copied": 0,
                "failed": 0,
                "skipped": 0,
                "videos": 0,
                "photos": 0,
                "albums": 0,
            }
            for r in status_rows:
                cnt = int(r["cnt"])
                st = r["status"]
                mt = r["message_type"]
                if st in ("copied", "failed", "skipped"):
                    counts[st] += cnt
                if st == "copied":
                    if mt == "video":
                        counts["videos"] += cnt
                    elif mt == "photo":
                        counts["photos"] += cnt
                    elif mt == "album":
                        counts["albums"] += cnt

            since_24h = int(time.time()) - 86400
            last_24h_row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM copied_messages WHERE status = 'copied' AND processed_at >= ?",
                (since_24h,),
            ).fetchone()

            pairs_row = self._conn.execute(
                "SELECT COUNT(*) AS total, COALESCE(SUM(enabled), 0) AS enabled FROM mirror_pairs"
            ).fetchone()
            managed_row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM managed_channels"
            ).fetchone()

        return {
            "copied_total": counts["copied"],
            "failed_total": counts["failed"],
            "skipped_total": counts["skipped"],
            "videos_total": counts["videos"],
            "photos_total": counts["photos"],
            "albums_total": counts["albums"],
            "copied_last_24h": int(last_24h_row["cnt"]),
            "pairs_total": int(pairs_row["total"]),
            "pairs_enabled": int(pairs_row["enabled"]),
            "managed_channels_total": int(managed_row["cnt"]),
        }
