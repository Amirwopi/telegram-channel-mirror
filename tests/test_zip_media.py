"""Unit and integration tests for safe ZIP media extraction and native photo/video upload."""

from __future__ import annotations

import asyncio
import io
import shutil
import struct
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Any, List

from PIL import Image

from app.database import Database
from app.mirror_engine import MirrorEngine, classify_message_media
from app.rate_limiter import RateLimiter
from app.security import SecretBox
from app.telegram_auth import TelegramSessionManager
from app.zip_media import (
    extract_and_prepare_zip_media,
    is_zip_message,
    parse_mp4_metadata,
)


def _make_minimal_mp4_bytes(
    duration_sec: int = 12, width: int = 1280, height: int = 720
) -> bytes:
    """Construct a valid minimal MP4 binary containing moov -> mvhd & trak -> tkhd boxes."""

    def box(tag: bytes, payload: bytes) -> bytes:
        return struct.pack(">I4s", 8 + len(payload), tag) + payload

    # mvhd version 0: 4B ver/flags + 4B ctime + 4B mtime + 4B timescale + 4B duration
    timescale = 1000
    mvhd_payload = struct.pack(
        ">IIIIII", 0, 0, 0, timescale, duration_sec * timescale, 0
    )
    mvhd = box(b"mvhd", mvhd_payload)

    # tkhd version 0: 4B ver/flags + 72B header/matrix + 4B width(16.16) + 4B height(16.16)
    tkhd_payload = b"\x00" * (4 + 72) + struct.pack(">II", width << 16, height << 16)
    tkhd = box(b"tkhd", tkhd_payload)
    trak = box(b"trak", tkhd)
    moov = box(b"moov", mvhd + trak)
    ftyp = box(b"ftyp", b"isom\x00\x00\x02\x00isommp41")
    return ftyp + moov


def _make_png_bytes(width: int = 120, height: int = 80, mode: str = "RGBA") -> bytes:
    buf = io.BytesIO()
    img = Image.new(
        mode, (width, height), (20, 184, 166, 200) if mode == "RGBA" else (20, 184, 166)
    )
    img.save(buf, format="PNG")
    return buf.getvalue()


class FakeZipDocumentMedia:
    pass


class FakeZipMessage:
    def __init__(
        self,
        msg_id: int,
        file_name: str,
        mime_type: str,
        zip_source: Path,
        caption: str = "",
    ) -> None:
        self.id = msg_id
        self.message = caption
        self.media = FakeZipDocumentMedia()
        self.file = type("FileObj", (), {"name": file_name, "mime_type": mime_type})()
        self.action = None
        self.grouped_id = None
        self.entities = []
        self.video = None
        self.photo = None
        self.noforwards = False
        self._zip_source = zip_source


class FakeTextMessage:
    def __init__(self, msg_id: int, text: str) -> None:
        self.id = msg_id
        self.message = text
        self.media = None
        self.file = None
        self.action = None
        self.grouped_id = None
        self.entities = []
        self.video = None
        self.photo = None
        self.noforwards = False


class FakeZipChannel:
    def __init__(self, peer_id: int, title: str, noforwards: bool = False) -> None:
        self.id = peer_id
        self.title = title
        self.username = None
        self.broadcast = True
        self.megagroup = False
        self.creator = True
        self.noforwards = noforwards


class FakeZipTelegramClient:
    def __init__(self, history: List[Any], source_noforwards: bool = False) -> None:
        self._connected = False
        self._authorized = True
        self._history = history
        self._source_noforwards = source_noforwards
        self.uploaded_calls: List[dict[str, Any]] = []
        self.handlers: List[Any] = []
        self._next_id = 700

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
                "id": 99,
                "username": "zipper",
                "first_name": "Z",
                "last_name": "",
                "phone": "989120000000",
            },
        )()

    async def get_entity(self, ref: Any) -> Any:
        if str(ref) in {"@zip_src", "-100300"}:
            return FakeZipChannel(
                -100300, "ZIP Source", noforwards=self._source_noforwards
            )
        return FakeZipChannel(-100400, "ZIP Clone")

    async def get_messages(self, entity: Any, limit: int = 1, ids: Any = None) -> Any:
        if ids is not None:
            for m in self._history:
                if m.id == ids:
                    return m
            return None
        return [max(self._history, key=lambda m: m.id)] if self._history else []

    async def iter_messages(
        self, entity: Any, min_id: int = 0, max_id: int = 999999, **kwargs: Any
    ):
        for m in sorted(self._history, key=lambda item: item.id):
            if min_id < m.id < max_id:
                yield m

    async def download_media(self, message: Any, file: str) -> str:
        shutil.copy2(message._zip_source, file)
        return file

    async def send_file(self, dest: Any, file: Any, **kwargs: Any) -> Any:
        self._next_id += 1
        self.uploaded_calls.append({"dest": dest, "file": file, "kwargs": dict(kwargs)})
        return type("Sent", (), {"id": self._next_id})()

    def add_event_handler(self, cb: Any, event: Any = None) -> None:
        self.handlers.append((cb, event))

    def remove_event_handler(self, cb: Any) -> None:
        self.handlers = [(c, e) for (c, e) in self.handlers if c != cb]


class ZipMediaTests(unittest.IsolatedAsyncioTestCase):
    def test_safe_zip_extraction_normalization_sorting_and_security(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            archive_path = tmp_path / "pack.zip"
            mp4_bytes = _make_minimal_mp4_bytes(
                duration_sec=15, width=1920, height=1080
            )
            png_bytes = _make_png_bytes(160, 90, mode="RGBA")

            with zipfile.ZipFile(archive_path, "w") as zf:
                zf.writestr("10_clip.mp4", mp4_bytes)
                zf.writestr("2_photo.png", png_bytes)
                zf.writestr("1_photo.png", png_bytes)
                zf.writestr("notes.txt", "ignore non-media text")
                zf.writestr(
                    "../../evil.jpg", png_bytes
                )  # Zip Slip traversal -> must be rejected
                zf.writestr(
                    "__MACOSX/._1_photo.png", png_bytes
                )  # macOS metadata junk -> rejected

            result = extract_and_prepare_zip_media(archive_path, tmp_path / "work")
            self.assertEqual(len(result.items), 3)
            self.assertEqual(result.skipped_non_media, 1)
            self.assertEqual(result.skipped_unsafe, 2)

            # Natural order: 1_photo -> 2_photo -> 10_clip
            self.assertEqual(
                [i.original_name for i in result.items],
                ["1_photo.png", "2_photo.png", "10_clip.mp4"],
            )

            # RGBA PNG normalized cleanly to RGB JPEG for guaranteed native Telegram Photo upload
            p1 = result.items[0]
            self.assertEqual(p1.kind, "photo")
            self.assertEqual(p1.path.suffix.lower(), ".jpg")
            self.assertEqual(p1.mime_type, "image/jpeg")
            with Image.open(p1.path) as checked_img:
                self.assertEqual(checked_img.mode, "RGB")
                self.assertEqual(checked_img.size, (160, 90))

            # Video metadata parsed cleanly (duration, width, height)
            v1 = result.items[2]
            self.assertEqual(v1.kind, "video")
            self.assertEqual(v1.mime_type, "video/mp4")
            self.assertEqual(v1.duration, 15)
            self.assertEqual((v1.width, v1.height), (1920, 1080))
            self.assertEqual(parse_mp4_metadata(v1.path), (15, 1920, 1080))

    def test_zip_bomb_size_limit_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            archive_path = tmp_path / "big.zip"
            with zipfile.ZipFile(
                archive_path, "w", compression=zipfile.ZIP_DEFLATED
            ) as zf:
                zf.writestr("huge.mp4", b"\x00" * 50_000)

            res = extract_and_prepare_zip_media(
                archive_path,
                tmp_path / "work",
                max_single_bytes=10_000,
                max_total_bytes=10_000,
            )
            self.assertEqual(len(res.items), 0)
            self.assertGreaterEqual(res.skipped_unsafe, 1)

    async def test_engine_zip_media_uploads_native_photo_and_video_not_document(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            zip_file = tmp_path / "bundle.zip"
            with zipfile.ZipFile(zip_file, "w") as zf:
                zf.writestr("01.png", _make_png_bytes(100, 100, mode="RGBA"))
                zf.writestr(
                    "02.mp4",
                    _make_minimal_mp4_bytes(duration_sec=8, width=640, height=360),
                )

            zip_msg = FakeZipMessage(
                1, "bundle.zip", "application/zip", zip_file, caption="پک مدیا"
            )
            txt_msg = FakeTextMessage(2, "این پیام متنی است و نباید کلون شود")

            self.assertTrue(is_zip_message(zip_msg))
            self.assertEqual(classify_message_media(zip_msg), "zip")
            self.assertEqual(classify_message_media(txt_msg), "text")

            db = Database(
                tmp_path / "m.sqlite3", SecretBox("zip-test-secret-key-123456")
            )
            db.save_telegram_credentials(
                api_id=12345, api_hash="hash1234567890", phone="+989121111111"
            )
            fake_client = FakeZipTelegramClient(
                [zip_msg, txt_msg], source_noforwards=False
            )

            tg = TelegramSessionManager(
                db=db,
                session_path=str(tmp_path / "sess"),
                client_factory=lambda s, aid, ah: fake_client,
            )
            await tg.connect()

            pair = db.create_pair(
                {
                    "name": "ZIP Extractor Channel",
                    "source_ref": "@zip_src",
                    "destination_ref": "-100400",
                    "media_filter": "zip_media",
                    "group_albums": False,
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

            # Exactly 2 native uploads: 1 photo (.jpg, force_document=False) + 1 video (.mp4, force_document=False, supports_streaming=True)
            self.assertEqual(len(fake_client.uploaded_calls), 2)
            photo_call = fake_client.uploaded_calls[0]
            video_call = fake_client.uploaded_calls[1]

            self.assertIs(photo_call["kwargs"]["force_document"], False)
            self.assertTrue(str(photo_call["file"]).endswith(".jpg"))
            self.assertEqual(photo_call["kwargs"]["caption"], "پک مدیا")

            self.assertIs(video_call["kwargs"]["force_document"], False)
            self.assertIs(video_call["kwargs"]["supports_streaming"], True)
            self.assertEqual(video_call["kwargs"]["mime_type"], "video/mp4")
            self.assertTrue(str(video_call["file"]).endswith(".mp4"))

            stats = db.get_pair_stats(pair["id"], "-100300:-100400")
            self.assertEqual(stats["copied"], 1)  # ZIP message processed & uploaded
            self.assertEqual(
                stats["skipped"], 1
            )  # Text message skipped by zip_media filter
            db.close()

    async def test_engine_zip_media_downloads_and_uploads_from_noforwards_channel(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            zip_file = tmp_path / "protected.zip"
            with zipfile.ZipFile(zip_file, "w") as zf:
                zf.writestr("01.png", _make_png_bytes(80, 80))

            zip_msg = FakeZipMessage(1, "protected.zip", "application/zip", zip_file)
            db = Database(
                tmp_path / "m.sqlite3", SecretBox("zip-test-secret-key-999999")
            )
            db.save_telegram_credentials(
                api_id=12345, api_hash="hash1234567890", phone="+989121111111"
            )
            fake_client = FakeZipTelegramClient([zip_msg], source_noforwards=True)

            tg = TelegramSessionManager(
                db=db,
                session_path=str(tmp_path / "sess"),
                client_factory=lambda s, aid, ah: fake_client,
            )
            await tg.connect()

            pair = db.create_pair(
                {
                    "name": "Protected ZIP Source",
                    "source_ref": "@zip_src",
                    "destination_ref": "-100400",
                    "media_filter": "zip_media",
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

            # Forwards-restricted (noforwards) channels now download the archive and upload extracted media.
            self.assertEqual(len(fake_client.uploaded_calls), 1)
            stats = db.get_pair_stats(pair["id"], "-100300:-100400")
            self.assertEqual(stats["copied"], 1)
            self.assertEqual(stats["failed"], 0)
            db.close()


if __name__ == "__main__":
    unittest.main()
