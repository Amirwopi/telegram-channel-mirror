"""Safe ZIP archive media extraction and native Telegram photo/video preparation."""

from __future__ import annotations

import json
import logging
import re
import shutil
import struct
import subprocess
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Optional, Tuple

log = logging.getLogger("mirror.zip")

try:
    from PIL import Image, ImageOps

    PILLOW_AVAILABLE = True
except ImportError:  # pragma: no cover
    Image = None  # type: ignore[assignment]
    ImageOps = None  # type: ignore[assignment]
    PILLOW_AVAILABLE = False

PHOTO_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"})
VIDEO_EXTENSIONS = frozenset({".mp4", ".mov", ".m4v", ".mkv", ".avi", ".webm", ".3gp", ".flv"})
ZIP_MIME_TYPES = frozenset(
    {
        "application/zip",
        "application/x-zip-compressed",
        "application/x-zip",
        "multipart/x-zip",
    }
)

# Telegram native photo limits
MAX_PHOTO_BYTES = 9_500_000  # Keep safely under 10 MB Telegram photo ceiling
MAX_PHOTO_DIM_SUM = 9500  # Telegram rejects width + height > 10000 as native photo
MAX_PHOTO_ASPECT_RATIO = 19.0  # Telegram rejects > 20:1 as native photo

# Extraction safety limits (Zip Bomb & Zip Slip protection)
DEFAULT_MAX_FILES = 200
DEFAULT_MAX_TOTAL_BYTES = 1_800_000_000  # 1.8 GB total extracted per archive
DEFAULT_MAX_SINGLE_BYTES = 1_900_000_000  # 1.9 GB per file (Telegram user cap ~2 GB)
COPY_CHUNK_BYTES = 256 * 1024

_NATURAL_SPLIT_RE = re.compile(r"(\d+)")


@dataclass(frozen=True)
class PreparedMedia:
    """A locally prepared media item ready to upload as a native Telegram photo or video."""

    kind: str  # "photo" | "video"
    path: Path
    original_name: str
    mime_type: str
    duration: int = 0
    width: int = 0
    height: int = 0
    thumb_path: Optional[Path] = None


@dataclass(frozen=True)
class ZipExtractionResult:
    items: List[PreparedMedia]
    skipped_non_media: int
    skipped_unsafe: int
    skipped_encrypted: int


def _natural_sort_key(name: str) -> List[Any]:
    return [int(part) if part.isdigit() else part.lower() for part in _NATURAL_SPLIT_RE.split(name)]


def is_zip_message(message: Any) -> bool:
    """Return True if a Telegram message carries a .zip archive document."""
    if message is None or getattr(message, "action", None) is not None:
        return False

    media = getattr(message, "media", None)
    if media is None:
        return False

    file_obj = getattr(message, "file", None)
    file_name = str(getattr(file_obj, "name", "") or "").strip().lower()
    mime_type = str(getattr(file_obj, "mime_type", "") or "").strip().lower()

    if not mime_type:
        doc = getattr(media, "document", None)
        mime_type = str(getattr(doc, "mime_type", "") or "").strip().lower()
        if not file_name and doc is not None:
            for attr in getattr(doc, "attributes", None) or []:
                attr_name = getattr(attr, "file_name", None)
                if attr_name:
                    file_name = str(attr_name).strip().lower()
                    break

    if file_name.endswith(".zip"):
        return True
    if mime_type in ZIP_MIME_TYPES:
        return True
    return False


def _is_safe_archive_member_name(name: str) -> bool:
    """Validate archive member path against Zip Slip traversal and ignore OS junk files."""
    if not name or name.endswith("/"):
        return False
    normalized = name.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        return False
    parts = [p for p in normalized.split("/") if p]
    if not parts:
        return False
    if any(p in ("..", ".") for p in parts):
        return False
    if any(p == "__MACOSX" for p in parts):
        return False
    base = parts[-1]
    if base.startswith("._") or base in {".DS_Store", "Thumbs.db", "desktop.ini"}:
        return False
    return True


def _prepare_photo(src_path: Path, out_dir: Path, stem: str, original_name: str) -> Optional[PreparedMedia]:
    """
    Normalize an image so Telegram guarantees sending it as a native Photo (never as a Document).
    Converts WEBP/BMP/TIFF/RGBA PNG or oversized images into EXIF-corrected RGB JPEG <= 9.5 MB.
    """
    ext = src_path.suffix.lower()
    if not PILLOW_AVAILABLE or Image is None or ImageOps is None:
        if ext in {".jpg", ".jpeg", ".png"} and src_path.stat().st_size <= MAX_PHOTO_BYTES:
            mime = "image/png" if ext == ".png" else "image/jpeg"
            return PreparedMedia(kind="photo", path=src_path, original_name=original_name, mime_type=mime)
        return None

    try:
        with Image.open(src_path) as raw_img:
            img = ImageOps.exif_transpose(raw_img)
            width, height = img.size
            if width <= 0 or height <= 0:
                return None

            ratio = max(width / height, height / width)
            if ratio > MAX_PHOTO_ASPECT_RATIO:
                log.warning("Skipping extreme aspect-ratio image (%dx%d) from ZIP: %s", width, height, original_name)
                return None

            # Resize proportionally if width + height exceeds Telegram's native photo limit
            if width + height > MAX_PHOTO_DIM_SUM:
                scale = MAX_PHOTO_DIM_SUM / float(width + height)
                new_w = max(1, int(width * scale))
                new_h = max(1, int(height * scale))
                img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
                width, height = img.size

            # Keep clean RGB JPEG if already small JPEG with valid dimensions and no EXIF rotation needed
            if ext in {".jpg", ".jpeg"} and img.mode == "RGB" and src_path.stat().st_size <= MAX_PHOTO_BYTES and width + height <= MAX_PHOTO_DIM_SUM:
                out_path = out_dir / f"{stem}.jpg"
                img.save(out_path, format="JPEG", quality=92, optimize=True)
                return PreparedMedia(
                    kind="photo",
                    path=out_path,
                    original_name=original_name,
                    mime_type="image/jpeg",
                    width=width,
                    height=height,
                )

            # Flatten alpha onto dark/white neutral background for RGBA/P/LA images before saving JPEG
            if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                rgba = img.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[-1])
                rgb_img = bg
            elif img.mode != "RGB":
                rgb_img = img.convert("RGB")
            else:
                rgb_img = img

            out_path = out_dir / f"{stem}.jpg"
            for quality in (92, 85, 76, 65):
                rgb_img.save(out_path, format="JPEG", quality=quality, optimize=True)
                if out_path.stat().st_size <= MAX_PHOTO_BYTES:
                    return PreparedMedia(
                        kind="photo",
                        path=out_path,
                        original_name=original_name,
                        mime_type="image/jpeg",
                        width=rgb_img.size[0],
                        height=rgb_img.size[1],
                    )

            # Final downscale pass if still above 9.5 MB
            rgb_img.thumbnail((3200, 3200), Image.Resampling.LANCZOS)
            rgb_img.save(out_path, format="JPEG", quality=80, optimize=True)
            if out_path.stat().st_size <= MAX_PHOTO_BYTES:
                return PreparedMedia(
                    kind="photo",
                    path=out_path,
                    original_name=original_name,
                    mime_type="image/jpeg",
                    width=rgb_img.size[0],
                    height=rgb_img.size[1],
                )
            return None
    except Exception as exc:
        log.warning("Failed to prepare photo '%s' from ZIP: %s", original_name, exc)
        return None


def _probe_video_with_ffprobe(path: Path) -> Tuple[int, int, int]:
    """Return (duration_sec, width, height) using ffprobe when installed."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return 0, 0, 0
    try:
        res = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height,duration:format=duration",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return 0, 0, 0
        payload = json.loads(res.stdout)
        streams = payload.get("streams") or []
        fmt = payload.get("format") or {}
        width = int(streams[0].get("width") or 0) if streams else 0
        height = int(streams[0].get("height") or 0) if streams else 0
        raw_dur = (streams[0].get("duration") if streams else None) or fmt.get("duration") or 0
        duration = max(0, int(round(float(raw_dur))))
        return duration, width, height
    except Exception:
        return 0, 0, 0


def parse_mp4_metadata(path: Path) -> Tuple[int, int, int]:
    """
    Lightweight pure-Python MP4/MOV box parser fallback returning (duration_sec, width, height).
    Reads 'moov' -> 'mvhd' and 'trak'/'tkhd' without external dependencies.
    """
    try:
        file_size = path.stat().st_size
        duration = 0
        width = 0
        height = 0

        def walk_boxes(fp: Any, start: int, end: int) -> None:
            nonlocal duration, width, height
            pos = start
            while pos + 8 <= end:
                fp.seek(pos)
                header = fp.read(8)
                if len(header) < 8:
                    break
                size, box_type = struct.unpack(">I4s", header)
                header_len = 8
                if size == 1:
                    ext = fp.read(8)
                    if len(ext) < 8:
                        break
                    size = struct.unpack(">Q", ext)[0]
                    header_len = 16
                elif size == 0:
                    size = end - pos
                if size < header_len or pos + size > end:
                    break

                content_start = pos + header_len
                content_end = pos + size

                if box_type in (b"moov", b"trak"):
                    walk_boxes(fp, content_start, content_end)
                elif box_type == b"mvhd":
                    fp.seek(content_start)
                    ver = fp.read(4)
                    if len(ver) == 4:
                        version = ver[0]
                        if version == 0:
                            data = fp.read(16)
                            if len(data) == 16:
                                _, _, timescale, dur = struct.unpack(">IIII", data)
                                if timescale > 0:
                                    duration = max(duration, int(round(dur / timescale)))
                        elif version == 1:
                            data = fp.read(28)
                            if len(data) == 28:
                                _, _, timescale, dur = struct.unpack(">QQIQ", data)
                                if timescale > 0:
                                    duration = max(duration, int(round(dur / timescale)))
                elif box_type == b"tkhd":
                    fp.seek(content_start)
                    ver = fp.read(4)
                    if len(ver) == 4:
                        version = ver[0]
                        offset_to_wh = 72 if version == 0 else 84
                        if content_start + 4 + offset_to_wh + 8 <= content_end:
                            fp.seek(content_start + 4 + offset_to_wh)
                            wh = fp.read(8)
                            if len(wh) == 8:
                                raw_w, raw_h = struct.unpack(">II", wh)
                                w = raw_w >> 16
                                h = raw_h >> 16
                                if w > 0 and h > 0:
                                    width, height = w, h
                pos += size

        with open(path, "rb") as fp:
            walk_boxes(fp, 0, file_size)
        return duration, width, height
    except Exception:
        return 0, 0, 0


def _generate_video_thumbnail(video_path: Path, thumb_path: Path) -> Optional[Path]:
    """Generate a compact JPEG preview thumbnail (<= 320px) using ffmpeg when available."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    for seek in ("00:00:01", "00:00:00"):
        try:
            res = subprocess.run(
                [
                    ffmpeg,
                    "-y",
                    "-ss",
                    seek,
                    "-i",
                    str(video_path),
                    "-vframes",
                    "1",
                    "-vf",
                    "scale='min(320,iw)':-2",
                    "-q:v",
                    "4",
                    str(thumb_path),
                ],
                capture_output=True,
                timeout=25,
                check=False,
            )
            if res.returncode == 0 and thumb_path.exists() and thumb_path.stat().st_size > 0:
                return thumb_path
        except Exception:
            continue
    return None


def _ensure_streamable_mp4(src_path: Path, out_dir: Path, stem: str) -> Path:
    """
    Ensure video is in Telegram-native MP4 format so it never falls back to a Document.
    Uses fast ffmpeg remux (or H.264/AAC fallback) when ffmpeg is available.
    """
    ext = src_path.suffix.lower()
    ffmpeg = shutil.which("ffmpeg")
    if ext == ".mp4":
        return src_path

    if not ffmpeg:
        # Without ffmpeg, rename .m4v/.mov container or keep original path
        if ext in {".m4v", ".mov"}:
            mp4_copy = out_dir / f"{stem}.mp4"
            shutil.copy2(src_path, mp4_copy)
            return mp4_copy
        return src_path

    out_mp4 = out_dir / f"{stem}.mp4"
    # 1. Fast stream-copy remux (takes milliseconds)
    remux = subprocess.run(
        [
            ffmpeg,
            "-y",
            "-i",
            str(src_path),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(out_mp4),
        ],
        capture_output=True,
        timeout=120,
        check=False,
    )
    if remux.returncode == 0 and out_mp4.exists() and out_mp4.stat().st_size > 0:
        return out_mp4

    # 2. Fallback transcode for exotic codecs (AVI/WMV/VP9 MKV) so Telegram plays natively
    transcode = subprocess.run(
        [
            ffmpeg,
            "-y",
            "-i",
            str(src_path),
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            str(out_mp4),
        ],
        capture_output=True,
        timeout=600,
        check=False,
    )
    if transcode.returncode == 0 and out_mp4.exists() and out_mp4.stat().st_size > 0:
        return out_mp4

    return src_path


def _prepare_video(src_path: Path, out_dir: Path, stem: str, original_name: str) -> Optional[PreparedMedia]:
    try:
        video_path = _ensure_streamable_mp4(src_path, out_dir, stem)
        duration, width, height = _probe_video_with_ffprobe(video_path)
        if width == 0 or height == 0 or duration == 0:
            mp4_dur, mp4_w, mp4_h = parse_mp4_metadata(video_path)
            duration = duration or mp4_dur
            width = width or mp4_w
            height = height or mp4_h

        thumb = _generate_video_thumbnail(video_path, out_dir / f"{stem}_thumb.jpg")
        return PreparedMedia(
            kind="video",
            path=video_path,
            original_name=original_name,
            mime_type="video/mp4",
            duration=duration,
            width=width,
            height=height,
            thumb_path=thumb,
        )
    except Exception as exc:
        log.warning("Failed to prepare video '%s' from ZIP: %s", original_name, exc)
        return None


def extract_and_prepare_zip_media(
    zip_path: Path,
    work_dir: Path,
    max_files: int = DEFAULT_MAX_FILES,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
    max_single_bytes: int = DEFAULT_MAX_SINGLE_BYTES,
) -> ZipExtractionResult:
    """
    Safely extract photos and videos from a ZIP archive and normalize them for native Telegram upload.

    Guards against Zip Slip (path traversal) and decompression bombs.
    """
    raw_dir = work_dir / "raw"
    ready_dir = work_dir / "ready"
    raw_dir.mkdir(parents=True, exist_ok=True)
    ready_dir.mkdir(parents=True, exist_ok=True)

    prepared: List[PreparedMedia] = []
    skipped_non_media = 0
    skipped_unsafe = 0
    skipped_encrypted = 0
    total_extracted_bytes = 0

    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = sorted(zf.infolist(), key=lambda info: _natural_sort_key(info.filename))

        for idx, info in enumerate(infos, start=1):
            if info.is_dir():
                continue

            if not _is_safe_archive_member_name(info.filename):
                skipped_unsafe += 1
                continue

            ext = Path(info.filename).suffix.lower()
            is_photo = ext in PHOTO_EXTENSIONS
            is_video = ext in VIDEO_EXTENSIONS
            if not (is_photo or is_video):
                skipped_non_media += 1
                continue

            # Encrypted entry check (bit 0 of flag_bits)
            if info.flag_bits & 0x1:
                skipped_encrypted += 1
                continue

            if len(prepared) >= max_files:
                log.warning("ZIP archive exceeded max_files=%d; stopping extraction.", max_files)
                break

            if info.file_size > max_single_bytes:
                skipped_unsafe += 1
                continue

            # Stream-extract to a flat sanitized filename with real byte-count enforcement
            safe_raw_path = raw_dir / f"item_{idx:04d}{ext}"
            written = 0
            aborted_entry = False
            try:
                with zf.open(info, "r") as src_fp, open(safe_raw_path, "wb") as dst_fp:
                    while True:
                        chunk = src_fp.read(COPY_CHUNK_BYTES)
                        if not chunk:
                            break
                        written += len(chunk)
                        total_extracted_bytes += len(chunk)
                        if written > max_single_bytes or total_extracted_bytes > max_total_bytes:
                            aborted_entry = True
                            break
                        dst_fp.write(chunk)
            except RuntimeError:
                # Encrypted or corrupted zip member
                skipped_encrypted += 1
                safe_raw_path.unlink(missing_ok=True)
                continue

            if aborted_entry:
                safe_raw_path.unlink(missing_ok=True)
                skipped_unsafe += 1
                log.warning("Aborted ZIP member '%s': exceeded extraction size safety limit.", info.filename)
                if total_extracted_bytes > max_total_bytes:
                    break
                continue

            if written == 0:
                safe_raw_path.unlink(missing_ok=True)
                skipped_non_media += 1
                continue

            original_base = Path(info.filename.replace("\\", "/")).name
            stem = f"media_{idx:04d}"
            item = (
                _prepare_photo(safe_raw_path, ready_dir, stem, original_base)
                if is_photo
                else _prepare_video(safe_raw_path, ready_dir, stem, original_base)
            )
            if item is not None:
                prepared.append(item)
            else:
                skipped_non_media += 1

    return ZipExtractionResult(
        items=prepared,
        skipped_non_media=skipped_non_media,
        skipped_unsafe=skipped_unsafe,
        skipped_encrypted=skipped_encrypted,
    )
