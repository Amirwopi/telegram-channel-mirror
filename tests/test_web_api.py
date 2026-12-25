"""End-to-end integration tests for zero-.env auth, 2FA hint, channel CRUD, one-click clone, and API."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict

from fastapi.testclient import TestClient

from app.config import AppConfig
from app.web import build_container, create_app


class SessionPasswordNeededError(Exception):
    pass


class FakeAuthAndChannelClient:
    def __init__(self, _session: str, _api_id: int, _api_hash: str) -> None:
        self._connected = False
        self._authorized = False
        self._needs_2fa = True
        self._created_seq = 100
        self.channels: Dict[int, Any] = {
            -10010: type("Ch", (), {"id": -10010, "title": "Source Videos", "username": "src_videos", "broadcast": True, "megagroup": False, "creator": False, "admin_rights": None})(),
        }

    def is_connected(self) -> bool:
        return self._connected

    async def connect(self) -> None:
        self._connected = True

    async def disconnect(self) -> None:
        self._connected = False

    async def is_user_authorized(self) -> bool:
        return self._authorized

    async def send_code_request(self, phone: str) -> Any:
        return type("SentCode", (), {"phone_code_hash": "hash_abc_123"})()

    async def get_password_hint(self) -> str:
        return "my-secret-hint"

    async def sign_in(self, phone: Any = None, code: Any = None, *, password: Any = None, phone_code_hash: Any = None) -> Any:
        if password is not None:
            if password != "my-2fa-pass":
                raise ValueError("Invalid 2FA password")
            self._authorized = True
            return await self.get_me()
        if code != "12345":
            raise ValueError("Invalid OTP code")
        if self._needs_2fa:
            raise SessionPasswordNeededError("2FA required")
        self._authorized = True
        return await self.get_me()

    async def get_me(self) -> Any:
        return type("Me", (), {"id": 4242, "username": "amir_mirror", "first_name": "Amir", "last_name": "", "phone": "989123456789"})()

    async def get_entity(self, ref: Any) -> Any:
        if isinstance(ref, int) and ref in self.channels:
            return self.channels[ref]
        ref_str = str(ref).lstrip("@")
        for ch in self.channels.values():
            if getattr(ch, "username", None) == ref_str or str(ch.id) == ref_str:
                return ch
        raise ValueError("Channel not found")

    async def get_messages(self, entity: Any, limit: int = 1, ids: Any = None) -> Any:
        return [type("Msg", (), {"id": 75})()]

    async def iter_messages(self, entity: Any, **kwargs: Any):
        if False:
            yield None

    async def get_dialogs(self, limit: int = 100) -> list[Any]:
        return [
            type("Dlg", (), {"entity": ch, "is_channel": True, "is_group": False})()
            for ch in self.channels.values()
        ]

    async def create_channel(self, title: str, about: str = "") -> Any:
        self._created_seq += 1
        pid = -100000 - self._created_seq
        ch = type("Ch", (), {"id": pid, "title": title, "username": None, "broadcast": True, "megagroup": False, "creator": True, "admin_rights": None})()
        self.channels[pid] = ch
        return ch

    async def edit_channel_title(self, entity: Any, new_title: str) -> None:
        entity.title = new_title

    async def edit_channel_about(self, entity: Any, new_about: str) -> None:
        entity.about = new_about

    async def export_chat_invite(self, entity: Any) -> str:
        return f"https://t.me/+invite_{abs(entity.id)}"

    async def delete_channel(self, entity: Any) -> None:
        self.channels.pop(entity.id, None)

    async def log_out(self) -> None:
        self._authorized = False

    def add_event_handler(self, cb: Any, event: Any = None) -> None:
        pass

    def remove_event_handler(self, cb: Any) -> None:
        pass


class WebApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        data_dir = Path(self.tmp.name)
        cfg = AppConfig(
            data_dir=data_dir,
            db_path=data_dir / "mirror.sqlite3",
            session_path=str(data_dir / "telegram_user"),
            secret_key="test-web-secret-key-for-integration-tests-999999",
            web_host="127.0.0.1",
            web_port=8080,
            web_cookie_secure=False,
            web_session_ttl_hours=24,
            web_trust_proxy=False,
            min_interval_seconds=2.5,
            max_messages_per_minute=25,
            track_interval_seconds=45,
            auto_start_mirror=False,
            log_level="INFO",
        )
        self.container = build_container(
            config=cfg,
            client_factory=lambda s, aid, ah: FakeAuthAndChannelClient(s, aid, ah),
        )
        self.app = create_app(container=self.container)
        self.client_ctx = TestClient(self.app)
        self.client = self.client_ctx.__enter__()

    def tearDown(self) -> None:
        self.client_ctx.__exit__(None, None, None)
        self.container.db.close()
        self.tmp.cleanup()

    def test_zero_env_setup_2fa_hint_channel_crud_and_one_click_clone(self) -> None:
        # 1. Setup admin via web panel
        setup_res = self.client.post(
            "/api/auth/setup",
            json={"username": "admin", "password": "SuperPassword#2026"},
        )
        self.assertEqual(setup_res.status_code, 201)
        csrf = setup_res.json()["csrf_token"]
        headers = {"X-CSRF-Token": csrf}

        # 2. One-step Telegram send-code (with inline api_id/api_hash/phone) -> OTP -> 2FA with Hint!
        send_res = self.client.post(
            "/api/telegram/send-code",
            headers=headers,
            json={"api_id": 987654, "api_hash": "abcdef1234567890fedcba", "phone": "+989123456789"},
        )
        self.assertEqual(send_res.status_code, 200)
        self.assertEqual(send_res.json()["telegram"]["state"], "awaiting_code")
        self.assertNotIn("abcdef1234567890fedcba", send_res.text)

        otp_res = self.client.post("/api/telegram/verify-code", headers=headers, json={"code": "12345"})
        self.assertEqual(otp_res.status_code, 200)
        tg_2fa = otp_res.json()["telegram"]
        self.assertEqual(tg_2fa["state"], "awaiting_password")
        self.assertEqual(tg_2fa["password_hint"], "my-secret-hint")

        tfa_res = self.client.post(
            "/api/telegram/verify-password",
            headers=headers,
            json={"password": "my-2fa-pass"},
        )
        self.assertEqual(tfa_res.status_code, 200)
        self.assertTrue(tfa_res.json()["telegram"]["authorized"])

        # 3. Inspect source channel
        insp = self.client.post("/api/channels/inspect", headers=headers, json={"ref": "@src_videos"})
        self.assertEqual(insp.status_code, 200)
        self.assertEqual(insp.json()["channel"]["title"], "Source Videos")
        self.assertEqual(insp.json()["channel"]["latest_message_id"], 75)

        # 4. Create standalone channel with custom name + edit title + export invite + delete
        ch_res = self.client.post(
            "/api/channels/create",
            headers=headers,
            json={"title": "آرشیو ویدیوهای من", "about": "توضیحات تست"},
        )
        self.assertEqual(ch_res.status_code, 201)
        ch = ch_res.json()["channel"]
        self.assertEqual(ch["title"], "آرشیو ویدیوهای من")
        self.assertTrue(ch["invite_link"].startswith("https://t.me/+"))

        edit_res = self.client.put(
            f"/api/channels/{ch['peer_id']}",
            headers=headers,
            json={"title": "آرشیو جدید ویدیوها", "about": "آپدیت‌شده"},
        )
        self.assertEqual(edit_res.status_code, 200)
        self.assertEqual(edit_res.json()["channel"]["title"], "آرشیو جدید ویدیوها")

        del_res = self.client.delete(f"/api/channels/{ch['peer_id']}", headers=headers)
        self.assertEqual(del_res.status_code, 200)

        # 5. One-click Clone: auto-create destination channel with custom name + bind to source!
        clone_res = self.client.post(
            "/api/pairs",
            headers=headers,
            json={
                "source_ref": "@src_videos",
                "create_destination_channel": True,
                "new_channel_title": "کلون ویدیوهای سورس",
                "new_channel_about": "آپدیت ۲۴ ساعته",
                "media_filter": "video_photo",
                "group_albums": True,
            },
        )
        self.assertEqual(clone_res.status_code, 201)
        body = clone_res.json()
        self.assertIsNotNone(body["created_channel"])
        self.assertEqual(body["created_channel"]["title"], "کلون ویدیوهای سورس")
        self.assertEqual(body["pair"]["media_filter"], "video_photo")
        self.assertEqual(body["pair"]["destination_ref"], str(body["created_channel"]["peer_id"]))

        # 6. Runtime settings including 24/7 track_interval_seconds
        set_res = self.client.put(
            "/api/settings",
            headers=headers,
            json={"min_interval_seconds": 4.0, "max_messages_per_minute": 15, "track_interval_seconds": 30},
        )
        self.assertEqual(set_res.status_code, 200)
        self.assertEqual(set_res.json()["settings"]["track_interval_seconds"], 30)

        # 7. Watchdog manual check-now endpoint
        chk = self.client.post("/api/engine/check-now", headers=headers)
        self.assertEqual(chk.status_code, 200)

        # 8. Static & favicon & CSRF enforcement
        self.assertEqual(self.client.get("/favicon.ico").status_code, 204)
        self.assertEqual(self.client.post("/api/channels/create", json={"title": "No CSRF"}).status_code, 403)

    def test_login_bruteforce_rate_limit(self) -> None:
        setup_res = self.client.post(
            "/api/auth/setup",
            json={"username": "admin", "password": "StrongPassword#1"},
        )
        csrf = setup_res.json()["csrf_token"]
        self.client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf})

        for _ in range(5):
            r = self.client.post("/api/auth/login", json={"username": "admin", "password": "wrong"})
            self.assertEqual(r.status_code, 401)
        locked = self.client.post("/api/auth/login", json={"username": "admin", "password": "wrong"})
        self.assertEqual(locked.status_code, 429)
        self.assertIn("Retry-After", locked.headers)


if __name__ == "__main__":
    unittest.main()
