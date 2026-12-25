"""Unit tests for the async rate limiter, video/photo classification, FileReference refresh, and 24/7 watchdog."""

from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Optional

from app.database import Database
from app.mirror_engine import (
    MirrorEngine,
    apply_text_transforms,
    classify_error,
    classify_message_media,
    evaluate_message_filters,
)
from app.rate_limiter import RateLimiter
from app.security import SecretBox
from app.telegram_auth import TelegramSessionManager, normalize_channel_ref


@dataclass
class FakeEntity:
    offset: int
    length: int


class FakeMediaPhoto:
    pass


class FakeMediaVideo:
    pass


class FakeMediaDoc:
    pass


class FakeMessage:
    def __init__(
        self,
        msg_id: int,
        message: str = "",
        media: Any = None,
        grouped_id: Optional[int] = None,
        action: Any = None,
        entities: Optional[List[Any]] = None,
        video: Any = None,
        photo: Any = None,
    ) -> None:
        self.id = msg_id
        self.message = message
        self.media = media
        self.grouped_id = grouped_id
        self.action = action
        self.entities = entities or []
        self.video = video
        self.photo = photo


class ChatForwardsRestrictedError(Exception):
    pass


class FileReferenceExpiredError(Exception):
    pass


class FakeChannel:
    def __init__(
        self, peer_id: int, title: str, username: str = "", noforwards: bool = False
    ) -> None:
        self.id = peer_id
        self.title = title
        self.username = username
        self.broadcast = True
        self.megagroup = False
        self.creator = True
        self.noforwards = noforwards


class FakeTelegramClient:
    def __init__(self, history: List[FakeMessage]) -> None:
        self._connected = False
        self._authorized = True
        self._history = history
        self.sent_messages: List[Any] = []
        self.sent_files: List[Any] = []
        self.forwarded: List[Any] = []
        self.downloaded: List[str] = []
        self.handlers: List[Any] = []
        self.restrict_id: Optional[int] = None
        self.expire_ref_once_id: Optional[int] = None
        self.source_noforwards = False
        self.forward_restricted = False
        self.forward_attempts = 0
        self._next_dest_id = 500

    def is_connected(self) -> bool:
        return self._connected

    async def connect(self) -> None:
        self._connected = True

    async def disconnect(self) -> None:
        self._connected = False

    async def is_user_authorized(self) -> bool:
        return self._authorized

    async def get_me(self) -> Any:
        return type(
            "Me",
            (),
            {
                "id": 777,
                "username": "tester",
                "first_name": "Test",
                "last_name": "",
                "phone": "989120000000",
            },
        )()

    async def get_entity(self, ref: Any) -> Any:
        if str(ref) in {"@src", "-100111", "src"}:
            return FakeChannel(
                -100111, "Source Channel", "src", noforwards=self.source_noforwards
            )
        return FakeChannel(-100222, "Dest Channel", "")

    async def get_messages(
        self, entity: Any, limit: Optional[int] = None, ids: Any = None
    ) -> Any:
        if ids is not None:
            if isinstance(ids, list):
                by_id = {m.id: m for m in self._history}
                return [by_id.get(i) for i in ids]
            for m in self._history:
                if m.id == ids:
                    return m
            return None
        if not self._history:
            return []
        return [max(self._history, key=lambda m: m.id)]

    async def iter_messages(
        self, entity: Any, min_id: int = 0, max_id: int = 999999, **kwargs: Any
    ):
        for m in sorted(self._history, key=lambda item: item.id):
            if min_id < m.id < max_id:
                yield m

    def add_event_handler(self, cb: Any, event: Any = None) -> None:
        self.handlers.append((cb, event))

    def remove_event_handler(self, cb: Any) -> None:
        self.handlers = [(c, e) for (c, e) in self.handlers if c != cb]

    async def send_message(self, dest: Any, message: Any, **kwargs: Any) -> Any:
        if isinstance(message, FakeMessage):
            if self.restrict_id == message.id:
                raise ChatForwardsRestrictedError("Protected content")
            if self.expire_ref_once_id == message.id:
                self.expire_ref_once_id = None
                raise FileReferenceExpiredError("File reference expired")
        self._next_dest_id += 1
        self.sent_messages.append((dest, message, kwargs))
        return FakeMessage(self._next_dest_id)

    async def send_file(self, dest: Any, file: Any, **kwargs: Any) -> Any:
        self.sent_files.append((dest, file, kwargs))
        if isinstance(file, list):
            out = []
            for _ in file:
                self._next_dest_id += 1
                out.append(FakeMessage(self._next_dest_id))
            return out
        self._next_dest_id += 1
        return FakeMessage(self._next_dest_id)

    async def download_media(self, message: Any, file: str) -> str:
        dest = Path(file)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"\xff\xd8\xff\xe0fake-media-bytes")
        self.downloaded.append(str(dest))
        return str(dest)

    async def forward_messages(
        self, dest: Any, messages: Any, from_peer: Any = None
    ) -> Any:
        self.forward_attempts += 1
        if self.forward_restricted:
            raise ChatForwardsRestrictedError(
                "You can't forward messages from a protected chat"
            )
        if isinstance(messages, list):
            out = []
            for msg in messages:
                self._next_dest_id += 1
                out.append(FakeMessage(self._next_dest_id))
                self.forwarded.append((dest, msg, from_peer))
            return out
        self._next_dest_id += 1
        self.forwarded.append((dest, messages, from_peer))
        return FakeMessage(self._next_dest_id)


class MirrorEngineTests(unittest.IsolatedAsyncioTestCase):
    async def test_rate_limiter_cooldown_and_live_update(self) -> None:
        limiter = RateLimiter(cooldown_seconds=0.05, max_per_minute=10)
        t0 = time.monotonic()
        await limiter.acquire()
        await limiter.acquire()
        self.assertGreaterEqual(time.monotonic() - t0, 0.04)

        limiter.update(cooldown_seconds=0.0, max_per_minute=50)
        snap = limiter.snapshot()
        self.assertEqual(snap.max_per_minute, 50)
        self.assertEqual(snap.sent_last_minute, 2)

    def test_video_photo_classification_filters_and_transforms(self) -> None:
        self.assertEqual(normalize_channel_ref("-100123456"), -100123456)
        self.assertEqual(normalize_channel_ref("https://t.me/my_chan/42"), "my_chan")

        vid_msg = FakeMessage(
            1, message="Video clip", media=FakeMediaVideo(), video=object()
        )
        pho_msg = FakeMessage(
            2, message="Nice pic", media=FakeMediaPhoto(), photo=object()
        )
        txt_msg = FakeMessage(3, message="Announcement only")
        doc_msg = FakeMessage(4, message="PDF", media=FakeMediaDoc())

        self.assertEqual(classify_message_media(vid_msg), "video")
        self.assertEqual(classify_message_media(pho_msg), "photo")
        self.assertEqual(classify_message_media(txt_msg), "text")
        self.assertEqual(classify_message_media(doc_msg), "document")

        pair_vp = {"media_filter": "video_photo", "exclude_keywords": "spam"}
        self.assertIsNone(evaluate_message_filters(pair_vp, "Video clip", "video"))
        self.assertIsNone(evaluate_message_filters(pair_vp, "Nice pic", "photo"))
        self.assertIsNotNone(evaluate_message_filters(pair_vp, "Announcement", "text"))
        self.assertIsNotNone(evaluate_message_filters(pair_vp, "PDF", "document"))

        pair_v = {"media_filter": "video_only"}
        self.assertIsNone(evaluate_message_filters(pair_v, "Video", "video"))
        self.assertIsNotNone(evaluate_message_filters(pair_v, "Photo", "photo"))

        pair_tx = {"text_prefix": "🎬 ", "text_suffix": "\n@dest", "replace_rules": []}
        ents = [FakeEntity(offset=0, length=4)]
        new_text, new_ents, modified = apply_text_transforms("ویدیو", ents, pair_tx)
        self.assertTrue(modified)
        self.assertEqual(new_text, "🎬 ویدیو\n@dest")
        assert new_ents is not None
        self.assertEqual(new_ents[0].offset, 3)

        wait_s, ref_exp, restricted, _ = classify_error(
            FileReferenceExpiredError("expired")
        )
        self.assertIsNone(wait_s)
        self.assertTrue(ref_exp)
        self.assertFalse(restricted)

    async def test_video_photo_sync_file_ref_refresh_and_watchdog_catchup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "m.sqlite3", SecretBox("secret-key-xyz-123"))
            db.save_telegram_credentials(
                api_id=12345, api_hash="hash1234567890", phone="+989121111111"
            )

            history = [
                FakeMessage(
                    1, message="Video 1", media=FakeMediaVideo(), video=object()
                ),
                FakeMessage(
                    2, message="Text only announcement"
                ),  # skipped by video_photo filter
                FakeMessage(
                    3,
                    message="Album cap",
                    media=FakeMediaPhoto(),
                    photo=object(),
                    grouped_id=9001,
                ),
                FakeMessage(
                    4,
                    message="",
                    media=FakeMediaVideo(),
                    video=object(),
                    grouped_id=9001,
                ),
                FakeMessage(
                    5, message="Protected video", media=FakeMediaVideo(), video=object()
                ),
            ]
            fake_client = FakeTelegramClient(history)
            fake_client.expire_ref_once_id = (
                1  # Verify automatic file_reference refresh on msg 1!
            )
            fake_client.restrict_id = 5

            tg = TelegramSessionManager(
                db=db,
                session_path=str(Path(tmp) / "sess"),
                client_factory=lambda s, aid, ah: fake_client,
            )
            await tg.connect()

            pair = db.create_pair(
                {
                    "name": "Video Clone",
                    "source_ref": "@src",
                    "destination_ref": "-100222",
                    "media_filter": "video_photo",
                    "group_albums": True,
                    "sync_history": True,
                }
            )
            limiter = RateLimiter(cooldown_seconds=0.0, max_per_minute=100)
            engine = MirrorEngine(db=db, tg_manager=tg, rate_limiter=limiter)
            await engine.start()

            for _ in range(40):
                if engine.get_pair_runtime(pair["id"])["status"] == "live":
                    break
                await asyncio.sleep(0.05)

            # Msg 1 succeeded after FileReferenceExpiredError refresh; msg 3+4 copied as album;
            # msg 2 skipped; msg 5 (forwards-restricted) fell back to download + re-upload.
            stats = db.get_pair_stats(pair["id"], "-100111:-100222")
            self.assertEqual(stats["copied"], 4)
            self.assertEqual(stats["videos"], 2)
            self.assertEqual(stats["albums"], 2)
            self.assertEqual(stats["skipped"], 1)
            self.assertEqual(stats["failed"], 0)

            restricted_uploads = [
                call
                for call in fake_client.sent_files
                if call[2].get("caption") == "Protected video"
            ]
            self.assertEqual(len(restricted_uploads), 1)
            self.assertIs(restricted_uploads[0][2]["force_document"], False)
            self.assertIs(restricted_uploads[0][2]["supports_streaming"], True)
            self.assertTrue(any("5" in Path(p).name for p in fake_client.downloaded))

            # Simulate a new video arriving on source while push event was missed -> Watchdog catches it!
            history.append(
                FakeMessage(
                    6,
                    message="Brand new video!",
                    media=FakeMediaVideo(),
                    video=object(),
                )
            )
            sweep = await engine.check_now_all()
            self.assertEqual(sweep["checked"], 1)
            self.assertEqual(sweep["caught_up"], 1)

            stats_after = db.get_pair_stats(pair["id"], "-100111:-100222")
            self.assertEqual(stats_after["videos"], 3)
            self.assertEqual(stats_after["copied"], 5)

            await engine.stop()
            db.close()

    async def test_forwards_restricted_channel_forward_mode_downloads_and_reuploads(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "m.sqlite3", SecretBox("secret-key-xyz-123"))
            db.save_telegram_credentials(
                api_id=12345, api_hash="hash1234567890", phone="+989121111111"
            )

            history = [
                FakeMessage(1, message="Pic", media=FakeMediaPhoto(), photo=object()),
                FakeMessage(2, message="Text announcement"),
                FakeMessage(
                    3,
                    message="Album cap",
                    media=FakeMediaPhoto(),
                    photo=object(),
                    grouped_id=777,
                ),
                FakeMessage(
                    4,
                    message="",
                    media=FakeMediaVideo(),
                    video=object(),
                    grouped_id=777,
                ),
            ]
            fake_client = FakeTelegramClient(history)
            fake_client.source_noforwards = True

            tg = TelegramSessionManager(
                db=db,
                session_path=str(Path(tmp) / "sess"),
                client_factory=lambda s, aid, ah: fake_client,
            )
            await tg.connect()

            pair = db.create_pair(
                {
                    "name": "Forward Restricted",
                    "source_ref": "@src",
                    "destination_ref": "-100222",
                    "mode": "forward",
                    "media_filter": "all",
                    "group_albums": True,
                    "sync_history": True,
                }
            )
            engine = MirrorEngine(
                db=db, tg_manager=tg, rate_limiter=RateLimiter(0.0, 100)
            )
            await engine.start()

            for _ in range(40):
                if engine.get_pair_runtime(pair["id"])["status"] == "live":
                    break
                await asyncio.sleep(0.05)

            await engine.stop()

            # Never attempts forward on a noforwards channel; downloads & re-uploads everything instead.
            self.assertEqual(fake_client.forward_attempts, 0)
            self.assertEqual(len(fake_client.downloaded), 3)
            self.assertEqual(len(fake_client.sent_files), 2)

            single_photo = fake_client.sent_files[0][2]
            self.assertIs(single_photo["force_document"], False)
            self.assertEqual(single_photo["caption"], "Pic")

            album_call = fake_client.sent_files[1][1]
            self.assertIsInstance(album_call, list)
            self.assertEqual(len(album_call), 2)
            self.assertEqual(fake_client.sent_files[1][2]["caption"], ["Album cap", ""])

            text_sends = [
                m for m in fake_client.sent_messages if m[1] == "Text announcement"
            ]
            self.assertEqual(len(text_sends), 1)

            stats = db.get_pair_stats(pair["id"], "-100111:-100222")
            self.assertEqual(stats["copied"], 4)
            self.assertEqual(stats["failed"], 0)
            self.assertEqual(stats["skipped"], 0)
            db.close()

    async def test_reactive_forward_restricted_error_falls_back_to_reupload(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "m.sqlite3", SecretBox("secret-key-xyz-123"))
            db.save_telegram_credentials(
                api_id=12345, api_hash="hash1234567890", phone="+989121111111"
            )

            history = [
                FakeMessage(
                    1,
                    message="Forward me",
                    media=FakeMediaPhoto(),
                    photo=object(),
                ),
            ]
            fake_client = FakeTelegramClient(history)
            fake_client.forward_restricted = True

            tg = TelegramSessionManager(
                db=db,
                session_path=str(Path(tmp) / "sess"),
                client_factory=lambda s, aid, ah: fake_client,
            )
            await tg.connect()

            pair = db.create_pair(
                {
                    "name": "Reactive Restricted",
                    "source_ref": "@src",
                    "destination_ref": "-100222",
                    "mode": "forward",
                    "media_filter": "all",
                    "sync_history": True,
                }
            )
            engine = MirrorEngine(
                db=db, tg_manager=tg, rate_limiter=RateLimiter(0.0, 100)
            )
            await engine.start()

            for _ in range(40):
                if engine.get_pair_runtime(pair["id"])["status"] == "live":
                    break
                await asyncio.sleep(0.05)

            await engine.stop()

            self.assertEqual(fake_client.forward_attempts, 1)
            self.assertEqual(len(fake_client.forwarded), 0)
            self.assertEqual(len(fake_client.downloaded), 1)
            self.assertEqual(len(fake_client.sent_files), 1)
            self.assertEqual(fake_client.sent_files[0][2]["caption"], "Forward me")

            stats = db.get_pair_stats(pair["id"], "-100111:-100222")
            self.assertEqual(stats["copied"], 1)
            self.assertEqual(stats["failed"], 0)
            db.close()


if __name__ == "__main__":
    unittest.main()
