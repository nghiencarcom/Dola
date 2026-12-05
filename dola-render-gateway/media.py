"""Public reference media download and security validation (SSRF protected)."""
import asyncio
import base64
import binascii
import hashlib
import ipaddress
import json
import math
import os
import random
import re
import socket
import sqlite3
import shutil
import tempfile
import time
import unicodedata
import uuid
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlparse, urlunparse

import aiohttp
from PIL import Image, ImageOps

import config

_ALLOWED_IMAGE_FORMATS = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}
_PRESERVED_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
_MEDIA_PROXY_PATH = "/api/media/files"
_MEDIA_SOURCES = {"uploads", "downloads", "exports"}
_SESSION_ID_PATTERN = r"^(?:user|public|sess)_[A-Za-z0-9_-]{1,96}$"
_LOCAL_HOSTNAMES = {"localhost", "127.0.0.1", "::1"}
_REFERENCE_DOWNLOAD_MAX_ATTEMPTS = 6
_REFERENCE_DOWNLOAD_RETRYABLE_STATUSES = {408, 425, 429, 500, 502, 503, 504}
_REFERENCE_DOWNLOAD_MAX_RETRY_AFTER_SEC = 30.0
_INLINE_REFERENCE_TOKEN_RE = re.compile(r"^dola-ref://([a-f0-9]{64})$", re.I)
_INLINE_REFERENCE_DATA_RE = re.compile(
    r"^data:(?P<mime>image/(?:jpeg|jpg|png|webp));base64,(?P<data>.*)$",
    re.I | re.S,
)
_INLINE_REFERENCE_GC_INTERVAL_SEC = 30 * 60
_INLINE_REFERENCE_GC_GRACE_SEC = 60 * 60
_last_inline_reference_gc = 0.0
_inline_reference_gc_lock = asyncio.Lock()
MUSE_REFERENCE_UPLOAD_MAX_BYTES = 1_500_000
MUSE_REFERENCE_UPLOAD_MAX_EDGE = 1920
FLOW_REFERENCE_UPLOAD_MAX_BYTES = 350_000
FLOW_REFERENCE_UPLOAD_MAX_EDGE = 1280
FLOW_REFERENCE_RECOMPRESS_MIN_BYTES = 80_000


def _global_reference_download_semaphore() -> asyncio.Semaphore:
    """Share a download cap across all jobs on the Gateway event loop."""
    loop = asyncio.get_running_loop()
    semaphore = getattr(loop, "_dola_reference_download_semaphore", None)
    if semaphore is None:
        semaphore = asyncio.Semaphore(config.REFERENCE_DOWNLOAD_GLOBAL_CONCURRENCY)
        setattr(loop, "_dola_reference_download_semaphore", semaphore)
    return semaphore


def _reference_download_retry_delay(retry_after: str | None, attempt: int) -> float:
    value = str(retry_after or "").strip()
    if value:
        delay = None
        try:
            delay = float(value)
        except ValueError:
            try:
                retry_at = parsedate_to_datetime(value)
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=timezone.utc)
                delay = (retry_at - datetime.now(timezone.utc)).total_seconds()
            except (TypeError, ValueError, OverflowError):
                pass
        if delay is not None and math.isfinite(delay):
            bounded = min(max(0.0, delay), _REFERENCE_DOWNLOAD_MAX_RETRY_AFTER_SEC)
            # Spread a busy origin's Retry-After wakeups across workers.
            return min(
                bounded + random.uniform(0.0, 1.0),
                _REFERENCE_DOWNLOAD_MAX_RETRY_AFTER_SEC,
            )
    exponential = min(2.0 ** max(0, attempt), 16.0)
    # Jitter prevents simultaneous batch jobs from re-hitting a failing media
    # origin in lockstep after each 5xx response.
    return min(
        exponential * random.uniform(0.8, 1.2),
        _REFERENCE_DOWNLOAD_MAX_RETRY_AFTER_SEC,
    )


class ReferenceImageSizeError(ValueError):
    """A reference image is larger than the Gateway's configured limit."""


def optimize_muse_reference_images(
    paths: list[str],
    *,
    max_bytes: int = MUSE_REFERENCE_UPLOAD_MAX_BYTES,
    max_edge: int = MUSE_REFERENCE_UPLOAD_MAX_EDGE,
) -> tuple[Path | None, list[str]]:
    """Make oversized Muse references smaller while leaving source files intact.

    Muse uploads use temporary JPEG copies capped near 1.5 MB and 1920 px on
    the longest edge. References already within both bounds pass through as-is.
    """
    source_paths = [Path(path) for path in paths if str(path or "").strip()]
    if not source_paths:
        return None, []

    needs_optimization = []
    for path in source_paths:
        try:
            with Image.open(path) as image:
                transposed = ImageOps.exif_transpose(image)
                width, height = transposed.size
            needs_optimization.append(
                path.stat().st_size > max_bytes or max(width, height) > max_edge
            )
        except Exception as exc:
            raise ValueError(f"Cannot prepare Muse reference image {path.name}: {exc}") from exc

    if not any(needs_optimization):
        return None, [str(path) for path in source_paths]

    upload_root = Path(tempfile.mkdtemp(prefix="dola_muse_refs_"))
    upload_paths: list[str] = []
    try:
        for index, (source_path, optimize) in enumerate(
            zip(source_paths, needs_optimization), start=1
        ):
            if not optimize:
                upload_paths.append(str(source_path))
                continue

            with Image.open(source_path) as opened:
                image = ImageOps.exif_transpose(opened)
                has_alpha = (
                    image.mode in {"RGBA", "LA"}
                    or "transparency" in image.info
                )
                if has_alpha:
                    rgba = image.convert("RGBA")
                    background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                    image = Image.alpha_composite(background, rgba).convert("RGB")
                else:
                    image = image.convert("RGB")

                edge = min(max(1, int(max_edge)), max(image.size))
                smallest_candidate = b""
                while True:
                    resized = image.copy()
                    resized.thumbnail(
                        (edge, edge),
                        resample=getattr(Image, "Resampling", Image).LANCZOS,
                    )
                    for quality in (90, 86, 82, 78, 74, 70, 66):
                        buffer = BytesIO()
                        resized.save(
                            buffer,
                            format="JPEG",
                            quality=quality,
                            optimize=True,
                            progressive=True,
                        )
                        candidate = buffer.getvalue()
                        if not smallest_candidate or len(candidate) < len(smallest_candidate):
                            smallest_candidate = candidate
                        if len(candidate) <= max_bytes:
                            smallest_candidate = candidate
                            break
                    if smallest_candidate and len(smallest_candidate) <= max_bytes:
                        break
                    if edge <= 512:
                        break
                    edge = max(512, int(edge * 0.8))

            stem = re.sub(r"[^A-Za-z0-9._-]+", "_", source_path.stem).strip("._-")
            if not stem:
                stem = f"reference-{index}"
            destination = upload_root / f"{index:02d}-{stem[:120]}-muse.jpg"
            destination.write_bytes(smallest_candidate)
            upload_paths.append(str(destination))
        return upload_root, upload_paths
    except Exception:
        shutil.rmtree(upload_root, ignore_errors=True)
        raise


def optimize_flow_reference_images(
    paths: list[str],
    *,
    task_id: str = "",
    max_bytes: int = FLOW_REFERENCE_UPLOAD_MAX_BYTES,
    max_edge: int = FLOW_REFERENCE_UPLOAD_MAX_EDGE,
) -> tuple[Path | None, list[str]]:
    """Compress reference images for faster Flow uploads while preserving filenames.

    Original stems (NFC-normalized) are kept intact so Google Flow's @<filename>
    ingredient references match the user's uploaded asset names. Source files
    are left untouched.
    """
    source_paths = [Path(path) for path in paths if str(path or "").strip()]
    if not source_paths:
        return None, []

    task_tag = re.sub(r"[^A-Za-z0-9]+", "", str(task_id or ""))[:8].lower() or uuid.uuid4().hex[:8]
    upload_root = Path(tempfile.mkdtemp(prefix=f"dola_flow_refs_{task_tag}_"))
    upload_paths: list[str] = []
    used_names: set[str] = set()
    resample = getattr(Image, "Resampling", Image).LANCZOS
    try:
        for index, source_path in enumerate(source_paths, start=1):
            try:
                source_size = source_path.stat().st_size
                with Image.open(source_path) as opened:
                    source_format = str(opened.format or "").upper()
                    transposed = ImageOps.exif_transpose(opened)
                    width, height = transposed.size
                    has_alpha = (
                        transposed.mode in {"RGBA", "LA"}
                        or "transparency" in transposed.info
                    )
                    if has_alpha:
                        rgba = transposed.convert("RGBA")
                        background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                        rgb_image = Image.alpha_composite(background, rgba).convert("RGB")
                    else:
                        rgb_image = transposed.convert("RGB")
            except Exception as exc:
                raise ValueError(
                    f"Cannot prepare Flow reference image {source_path.name}: {exc}"
                ) from exc

            orig_ext = ".webp" if source_format == "WEBP" else ".jpg"
            must_compress = (
                source_size > max_bytes
                or max(width, height) > max_edge
                or source_format not in {"JPEG", "WEBP"}
            )
            try_smaller = (not must_compress) and (
                source_size > FLOW_REFERENCE_RECOMPRESS_MIN_BYTES
            )

            out_bytes: bytes | None = None
            out_ext = orig_ext
            if must_compress or try_smaller:
                edge = min(max(1, int(max_edge)), max(rgb_image.size))
                best_bytes = b""
                best_ext = ".jpg"
                while True:
                    resized = rgb_image.copy()
                    resized.thumbnail((edge, edge), resample=resample)
                    jpeg_best = b""
                    for quality in (82, 76, 70, 64, 58):
                        buffer = BytesIO()
                        resized.save(
                            buffer,
                            format="JPEG",
                            quality=quality,
                            optimize=True,
                            progressive=True,
                        )
                        candidate = buffer.getvalue()
                        if not jpeg_best or len(candidate) < len(jpeg_best):
                            jpeg_best = candidate
                        if len(candidate) <= max_bytes:
                            jpeg_best = candidate
                            break
                    if not best_bytes or len(jpeg_best) < len(best_bytes):
                        best_bytes = jpeg_best
                        best_ext = ".jpg"

                    if source_format == "WEBP":
                        webp_buffer = BytesIO()
                        resized.save(
                            webp_buffer,
                            format="WEBP",
                            quality=75,
                            method=4,
                        )
                        webp_bytes = webp_buffer.getvalue()
                        if len(webp_bytes) < len(best_bytes):
                            best_bytes = webp_bytes
                            best_ext = ".webp"

                    if best_bytes and len(best_bytes) <= max_bytes:
                        break
                    if edge <= 512:
                        break
                    edge = max(512, int(edge * 0.85))

                if must_compress or (best_bytes and len(best_bytes) < source_size):
                    out_bytes = best_bytes
                    out_ext = best_ext

            if out_bytes is None:
                preserved_ext = source_path.suffix.lower()
                out_ext = preserved_ext if preserved_ext in _PRESERVED_IMAGE_SUFFIXES else orig_ext
                out_bytes = source_path.read_bytes()

            source_stem = unicodedata.normalize("NFC", source_path.stem).strip() or f"reference-{index}"
            candidate_name = f"{source_stem}{out_ext}"
            duplicate = 2
            while candidate_name.casefold() in used_names:
                candidate_name = f"{source_stem}-{duplicate}{out_ext}"
                duplicate += 1
            used_names.add(candidate_name.casefold())

            destination = upload_root / candidate_name
            destination.write_bytes(out_bytes)
            upload_paths.append(str(destination))
        return upload_root, upload_paths
    except Exception:
        shutil.rmtree(upload_root, ignore_errors=True)
        raise


def _reference_image_size_error(actual_bytes: int | None = None) -> ReferenceImageSizeError:
    limit_mb = config.REFERENCE_IMAGE_MAX_BYTES / (1024 * 1024)
    limit_label = f"{limit_mb:.1f}".rstrip("0").rstrip(".")
    detail = f"Reference image exceeds single file size limit (maximum {limit_label} MB"
    if actual_bytes:
        actual_mb = actual_bytes / (1024 * 1024)
        detail += f", received {actual_mb:.1f} MB"
    return ReferenceImageSizeError(detail + ")")


def _inline_reference_store_dir() -> Path:
    database_path = Path(config.DB_PATH).expanduser().resolve()
    return database_path.parent / ".dola-reference-images"


def _verified_inline_image(data: bytes, declared_mime: str = "") -> str:
    if len(data) > config.REFERENCE_IMAGE_MAX_BYTES:
        raise _reference_image_size_error(len(data))
    try:
        with Image.open(BytesIO(data)) as image:
            image.verify()
            image_format = image.format
    except Exception as exc:
        raise ValueError("Base64 reference is not a valid image") from exc
    if image_format not in _ALLOWED_IMAGE_FORMATS:
        raise ValueError("Reference image only supports JPEG, PNG, WEBP")
    expected_formats = {
        "image/jpeg": "JPEG",
        "image/jpg": "JPEG",
        "image/png": "PNG",
        "image/webp": "WEBP",
    }
    expected_format = expected_formats.get(str(declared_mime or "").lower())
    if expected_format and image_format != expected_format:
        raise ValueError("Base64 reference MIME type does not match its image data")
    return _ALLOWED_IMAGE_FORMATS[image_format]


def _decode_inline_reference(value: str) -> tuple[bytes, str] | None:
    text = str(value or "").strip()
    match = _INLINE_REFERENCE_DATA_RE.fullmatch(text)
    declared_mime = ""
    if match:
        declared_mime = match.group("mime").lower()
        encoded = match.group("data")
    elif text.lower().startswith("data:"):
        raise ValueError(
            "Base64 image data URI must use image/jpeg, image/png, or image/webp"
        )
    else:
        compact = re.sub(r"\s+", "", text)
        if not re.fullmatch(r"[A-Za-z0-9+/=_-]+", compact):
            return None
        encoded = compact

    encoded = re.sub(r"\s+", "", encoded)
    max_encoded_length = 4 * ((config.REFERENCE_IMAGE_MAX_BYTES + 2) // 3) + 4
    if len(encoded) > max_encoded_length:
        raise _reference_image_size_error()
    if not encoded:
        raise ValueError("Base64 reference image data is empty")
    padded = encoded + ("=" * (-len(encoded) % 4))
    try:
        data = base64.b64decode(padded, altchars=b"-_", validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Base64 reference image data is invalid") from exc
    suffix = _verified_inline_image(data, declared_mime)
    return data, suffix


def _store_inline_reference(value: str) -> tuple[str, int, Path | None] | None:
    decoded = _decode_inline_reference(value)
    if decoded is None:
        return None
    data, suffix = decoded
    digest = hashlib.sha256(data).hexdigest()
    root = _inline_reference_store_dir()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(root, 0o700)
    asset_path = root / f"{digest}{suffix}"
    created_path = None
    if not asset_path.exists():
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(prefix=f".{digest}.", dir=root, delete=False) as handle:
                temporary_path = Path(handle.name)
                handle.write(data)
            temporary_path.replace(asset_path)
            created_path = asset_path
        except Exception:
            if temporary_path:
                temporary_path.unlink(missing_ok=True)
            raise
    return f"dola-ref://{digest}", len(data), created_path


def _read_inline_reference(value: str) -> tuple[bytes, str]:
    match = _INLINE_REFERENCE_TOKEN_RE.fullmatch(str(value or "").strip())
    if not match:
        raise ValueError("Invalid stored base64 reference image")
    digest = match.group(1).lower()
    root = _inline_reference_store_dir()
    for suffix in _ALLOWED_IMAGE_FORMATS.values():
        asset_path = root / f"{digest}{suffix}"
        if not asset_path.is_file():
            continue
        data = asset_path.read_bytes()
        actual_suffix = _verified_inline_image(data)
        if hashlib.sha256(data).hexdigest() != digest or actual_suffix != suffix:
            raise ValueError("Stored base64 reference image failed integrity check")
        return data, suffix
    raise ValueError("Stored base64 reference image is no longer available")


def _live_inline_reference_digests() -> set[str] | None:
    database_path = Path(config.DB_PATH).expanduser().resolve()
    if not database_path.is_file():
        return None
    live: set[str] = set()
    try:
        with sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True, timeout=2) as connection:
            tables = [row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )]
            for table in tables:
                quoted_table = '"' + str(table).replace('"', '""') + '"'
                columns = {row[1] for row in connection.execute(f"PRAGMA table_info({quoted_table})")}
                if "reference_images" not in columns:
                    continue
                for (raw,) in connection.execute(f"SELECT reference_images FROM {quoted_table}"):
                    try:
                        references = json.loads(raw or "[]") if isinstance(raw, str) else raw
                    except (TypeError, json.JSONDecodeError):
                        continue
                    if not isinstance(references, list):
                        continue
                    for reference in references:
                        match = _INLINE_REFERENCE_TOKEN_RE.fullmatch(str(reference or "").strip())
                        if match:
                            live.add(match.group(1).lower())
    except sqlite3.Error:
        return None
    return live


def _prune_orphaned_inline_references() -> bool:
    root = _inline_reference_store_dir()
    if not root.is_dir():
        return True
    live = _live_inline_reference_digests()
    if live is None:
        return False
    cutoff = time.time() - _INLINE_REFERENCE_GC_GRACE_SEC
    for asset_path in root.iterdir():
        match = re.fullmatch(r"([a-f0-9]{64})\.(?:jpg|png|webp)", asset_path.name, re.I)
        if not match or match.group(1).lower() in live:
            continue
        try:
            if asset_path.is_file() and asset_path.stat().st_mtime < cutoff:
                asset_path.unlink(missing_ok=True)
        except OSError:
            continue
    return True


async def _maybe_prune_orphaned_inline_references() -> None:
    global _last_inline_reference_gc
    if time.monotonic() - _last_inline_reference_gc < _INLINE_REFERENCE_GC_INTERVAL_SEC:
        return
    async with _inline_reference_gc_lock:
        if time.monotonic() - _last_inline_reference_gc < _INLINE_REFERENCE_GC_INTERVAL_SEC:
            return
        try:
            completed = await asyncio.to_thread(_prune_orphaned_inline_references)
        except Exception:
            completed = False
        if completed:
            _last_inline_reference_gc = time.monotonic()


def _normalize_media_path(value: str) -> str:
    normalized = str(value or "").strip().replace("\\", "/")
    if not normalized or normalized.startswith("/") or "\x00" in normalized:
        return ""
    segments = [segment for segment in normalized.split("/") if segment]
    if not segments or any(
        segment in {".", ".."} or "\x00" in segment for segment in segments
    ):
        return ""
    return "/".join(segments)


def _is_trusted_local_media_url(url: str) -> bool:
    """Allow only Dola's loopback media proxy, never arbitrary private URLs."""
    if not isinstance(url, str) or len(url) > 4096:
        return False
    try:
        parsed = urlparse(url)
        configured = urlparse(config.STUDIO_URL)
        configured_port = configured.port or (443 if configured.scheme == "https" else 80)
        parsed_port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return False

    if (
        parsed.scheme != "http"
        or configured.scheme != "http"
        or parsed.hostname not in _LOCAL_HOSTNAMES
        or configured.hostname not in _LOCAL_HOSTNAMES
        or parsed_port != configured_port
        or parsed.path != _MEDIA_PROXY_PATH
        or parsed.username
        or parsed.password
        or parsed.fragment
    ):
        return False

    query = parse_qs(parsed.query, keep_blank_values=True)
    if set(query) - {"source", "path", "relative_path", "session_id"}:
        return False
    if "path" in query and "relative_path" in query:
        return False

    def one(name: str) -> str:
        values = query.get(name, [])
        return values[0].strip() if len(values) == 1 else ""

    source = one("source")
    relative_path = _normalize_media_path(one("path") or one("relative_path"))
    session_id = one("session_id")
    if source not in _MEDIA_SOURCES or not relative_path:
        return False
    if session_id and session_id != "global":
        if not re.fullmatch(_SESSION_ID_PATTERN, session_id):
            return False
    return True


def validate_public_url(url: str) -> str:
    """Accepts only public HTTP(S) URLs, blocks localhost, private network, and credentials."""
    if not isinstance(url, str) or len(url) > 4096:
        raise ValueError("Invalid reference image URL")
    parsed = urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Reference image only supports public http/https URLs")
    if parsed.username or parsed.password:
        raise ValueError("Reference image URL must not contain authentication credentials")
    host = parsed.hostname
    try:
        # SSRF check: check direct IP and DNS resolution against private/reserved ranges
        addresses = {ipaddress.ip_address(host)}
    except ValueError:
        try:
            infos = awaitable_getaddrinfo(host)
            addresses = {ipaddress.ip_address(x) for x in infos}
        except Exception as exc:
            raise ValueError(f"Failed to resolve reference image domain: {host}") from exc
    if not addresses or any(
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
        or ip.is_multicast or ip.is_unspecified
        for ip in addresses
    ):
        raise ValueError("Reference image points to private or reserved IP address (SSRF blocked)")
    return url


def awaitable_getaddrinfo(host: str) -> list[str]:
    """Synchronous DNS resolution wrapper."""
    return [item[4][0] for item in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]


async def _validate_url_async(url: str) -> str:
    if not isinstance(url, str) or len(url) > 4096:
        raise ValueError("Invalid reference image URL")
    parsed = urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Reference image only supports public http/https URLs")
    if parsed.username or parsed.password:
        raise ValueError("Reference image URL must not contain authentication credentials")
    if _is_trusted_local_media_url(url):
        return url
    host = parsed.hostname
    try:
        addresses = {ipaddress.ip_address(host)}
    except ValueError:
        try:
            resolved = await asyncio.to_thread(awaitable_getaddrinfo, host)
            addresses = {ipaddress.ip_address(x) for x in resolved}
        except Exception as exc:
            raise ValueError(f"Failed to resolve reference image domain: {host}") from exc
    if not addresses or any(
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
        or ip.is_multicast or ip.is_unspecified
        for ip in addresses
    ):
        raise ValueError("Reference image points to private or reserved IP address (SSRF blocked)")
    return url


async def validate_reference_urls(urls: list[str]) -> list[str]:
    if len(urls) > config.REFERENCE_IMAGE_MAX_COUNT:
        raise ValueError(f"Maximum of {config.REFERENCE_IMAGE_MAX_COUNT} reference images allowed")
    await _maybe_prune_orphaned_inline_references()
    normalized = []
    seen_inputs = set()
    seen_normalized = set()
    inline_total_bytes = 0
    inline_total_limit = max(1, int(config.REFERENCE_IMAGE_MAX_TOTAL_BYTES))
    for raw in urls:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("Reference image entry must be a non-empty string")
        value = raw.strip()
        if value in seen_inputs:
            continue
        seen_inputs.add(value)

        token_match = _INLINE_REFERENCE_TOKEN_RE.fullmatch(value)
        if token_match:
            _read_inline_reference(value)
            reference = value
        elif value.lower().startswith(("http://", "https://")):
            reference = await _validate_url_async(value)
        else:
            stored = _store_inline_reference(value)
            if stored is None:
                reference = await _validate_url_async(value)
            else:
                reference, image_size, _ = stored
                if reference not in seen_normalized:
                    inline_total_bytes += image_size
                    if inline_total_bytes > inline_total_limit:
                        limit_mb = inline_total_limit / (1024 * 1024)
                        raise ValueError(
                            f"Total decoded base64 reference image size exceeds {limit_mb:g} MB"
                        )

        if reference not in seen_normalized:
            normalized.append(reference)
            seen_normalized.add(reference)
    return normalized


async def _read_response_image(resp: aiohttp.ClientResponse) -> tuple[bytes, str]:
    content_length = resp.headers.get("Content-Length")
    try:
        content_length_bytes = int(content_length) if content_length else 0
    except (TypeError, ValueError):
        content_length_bytes = 0
    if content_length_bytes > config.REFERENCE_IMAGE_MAX_BYTES:
        raise _reference_image_size_error(content_length_bytes)
    chunks = []
    total = 0
    async for chunk in resp.content.iter_chunked(64 * 1024):
        total += len(chunk)
        if total > config.REFERENCE_IMAGE_MAX_BYTES:
            raise _reference_image_size_error(total)
        chunks.append(chunk)
    data = b"".join(chunks)
    try:
        with Image.open(BytesIO(data)) as image:
            image.verify()
            fmt = image.format
    except Exception as exc:
        raise ValueError("Reference file is not a valid image") from exc
    if fmt not in _ALLOWED_IMAGE_FORMATS:
        raise ValueError("Reference image only supports JPEG, PNG, WEBP")
    return data, _ALLOWED_IMAGE_FORMATS[fmt]


def _local_media_download_url(url: str) -> str:
    """Fetch our own public media through the same loopback route.

    Preserve the stored user URL; avoid the public tunnel for server-to-server
    access. Only the configured public origin and validated media route qualify.
    """
    try:
        parsed, public = urlparse(url), urlparse(config.PUBLIC_BASE)
        if (parsed.scheme, parsed.netloc) != (public.scheme, public.netloc):
            return url
        local = urlparse(config.STUDIO_URL)
        candidate = urlunparse((local.scheme, local.netloc, parsed.path, "", parsed.query, parsed.fragment))
        if not parsed.username and not parsed.password and _is_trusted_local_media_url(candidate):
            return candidate
    except ValueError:
        pass
    return url


def _public_media_download_url(url: str) -> str:
    """Turn a trusted Studio media proxy URL into a public MaiVideo URL.

    The Studio proxy is useful in a browser because it can carry the user's
    auth cookie. A Gateway worker has no browser cookie, however. MaiVideo's
    media endpoint also accepts the validated ``session_id`` query parameter,
    so use the public static route as a server-to-server fallback for library
    images selected during retry.
    """
    if not _is_trusted_local_media_url(url):
        return url
    try:
        parsed = urlparse(url)
        query = parse_qs(parsed.query, keep_blank_values=True)

        def one(name: str) -> str:
            values = query.get(name, [])
            return values[0].strip() if len(values) == 1 else ""

        source = one("source")
        relative_path = _normalize_media_path(one("path") or one("relative_path"))
        if source not in _MEDIA_SOURCES or not relative_path:
            return url
        public = urlparse(config.MAIVIDEO_PUBLIC_URL)
        if public.scheme not in {"http", "https"} or not public.netloc:
            return url
        public_path = "/static/" + quote(source, safe="") + "/" + "/".join(
            quote(segment, safe="") for segment in relative_path.split("/")
        )
        session_id = one("session_id")
        public_query = urlencode({"session_id": session_id}) if session_id else ""
        return urlunparse((
            public.scheme,
            public.netloc,
            public_path,
            "",
            public_query,
            "",
        ))
    except (TypeError, ValueError):
        return url


def _is_configured_maivideo_static_url(url: str) -> bool:
    """Match only MaiVideo's configured public static origin."""
    try:
        parsed = urlparse(url)
        configured = urlparse(config.MAIVIDEO_PUBLIC_URL)
        parsed_port = parsed.port or (443 if parsed.scheme == "https" else 80)
        configured_port = configured.port or (443 if configured.scheme == "https" else 80)
        return bool(
            parsed.scheme in {"http", "https"}
            and configured.scheme in {"http", "https"}
            and parsed.hostname
            and parsed.hostname.lower() == (configured.hostname or "").lower()
            and parsed_port == configured_port
            and parsed.path.startswith("/static/")
        )
    except ValueError:
        return False


def _server_authenticated_export_url(url: str) -> str:
    """Remove a stale user session from Gateway-owned MaiVideo exports.

    The image API is called with the Gateway's server credential, so generated
    exports belong to that credential's MaiVideo account, not to the end user's
    source-image session. Keep the original URL first; this variant is only a
    fallback for old rows that persisted the wrong session_id.
    """
    if not (config.MAIVIDEO_API_KEY or config.MAIVIDEO_AUTH_TOKEN):
        return ""
    if not _is_configured_maivideo_static_url(url):
        return ""
    parsed = urlparse(url)
    if not parsed.path.startswith("/static/exports/"):
        return ""
    query = parse_qs(parsed.query, keep_blank_values=True)
    if not query.get("session_id"):
        return ""
    query.pop("session_id", None)
    return urlunparse(parsed._replace(query=urlencode(query, doseq=True)))


def _reference_download_headers(url: str) -> dict[str, str]:
    headers = {"User-Agent": "dola-pool-reference-fetch/1.0"}
    # Never send the service credential while a user session is present: the
    # MaiVideo static route correctly rejects a mismatched session_id. For a
    # Gateway-owned export without that query, API-key/token auth is the
    # authoritative ownership proof. User-library uploads must stay scoped to
    # their own session even when the URL happens to omit its query string.
    try:
        parsed = urlparse(url)
        query = parse_qs(parsed.query, keep_blank_values=True)
    except ValueError:
        parsed = None
        query = {}
    if (
        parsed is not None
        and _is_configured_maivideo_static_url(url)
        and parsed.path.startswith("/static/exports/")
        and not query.get("session_id")
    ):
        if config.MAIVIDEO_API_KEY:
            headers["X-API-Key"] = config.MAIVIDEO_API_KEY
        if config.MAIVIDEO_AUTH_TOKEN:
            headers["X-Auth-Token"] = config.MAIVIDEO_AUTH_TOKEN
            headers["Authorization"] = "Bearer " + config.MAIVIDEO_AUTH_TOKEN
    return headers


async def download_one_image(session: aiohttp.ClientSession, url: str, dest: Path) -> Path:
    if _INLINE_REFERENCE_TOKEN_RE.fullmatch(str(url or "").strip()):
        data, suffix = _read_inline_reference(url)
        path = dest.with_suffix(suffix)
        path.write_bytes(data)
        return path
    url = _local_media_download_url(url)
    candidate_urls = []
    for candidate in (url, _public_media_download_url(url)):
        if candidate and candidate not in candidate_urls:
            candidate_urls.append(candidate)
        authenticated_variant = _server_authenticated_export_url(candidate)
        if authenticated_variant and authenticated_variant not in candidate_urls:
            candidate_urls.append(authenticated_variant)
    last_error = None
    for candidate_url in candidate_urls:
        current = await _validate_url_async(candidate_url)
        # Try configured proxy first, fall back to direct connection if blocked
        # External MaiVideo URLs may use the configured egress proxy. Local
        # Dola media is always fetched directly and never sent through it.
        proxies = [None] if _is_trusted_local_media_url(candidate_url) else []
        if not proxies:
            if config.PROXY:
                proxies.append(config.PROXY)
            proxies.append(None)
        for proxy in proxies:
            for attempt in range(_REFERENCE_DOWNLOAD_MAX_ATTEMPTS):
                current = await _validate_url_async(candidate_url)
                redirects = 0
                should_retry = False
                retry_after = None
                response_status = None
                try:
                    while True:
                        async with _global_reference_download_semaphore():
                            async with session.get(
                                current,
                                allow_redirects=False,
                                proxy=proxy,
                                timeout=aiohttp.ClientTimeout(total=config.REFERENCE_DOWNLOAD_TIMEOUT),
                                headers=_reference_download_headers(current),
                            ) as resp:
                                if 300 <= resp.status < 400 and resp.headers.get("Location"):
                                    redirects += 1
                                    if redirects > 10:
                                        last_error = ValueError(
                                            "Too many redirects while downloading reference image"
                                        )
                                        break
                                    current = await _validate_url_async(
                                        urljoin(current, resp.headers["Location"])
                                    )
                                    continue
                                if resp.status != 200:
                                    response_status = resp.status
                                    last_error = ValueError(
                                        f"Failed to download reference image: HTTP {resp.status}"
                                    )
                                    retry_after = resp.headers.get("Retry-After")
                                    should_retry = (
                                        resp.status in _REFERENCE_DOWNLOAD_RETRYABLE_STATUSES
                                    )
                                    break
                                data, suffix = await _read_response_image(resp)
                                # Keep the original uploaded filename whenever it has a
                                # safe, browser-recognised image suffix. This name is
                                # later passed to SeedancePro's File bridge. For a URL
                                # without a usable suffix, retain the original stem and
                                # add the verified image suffix returned by PIL.
                                path = (
                                    dest
                                    if dest.suffix.lower() in _PRESERVED_IMAGE_SUFFIXES
                                    else dest.with_suffix(suffix)
                                )
                                path.write_bytes(data)
                                return path
                except ReferenceImageSizeError:
                    # Retrying the same response through another proxy cannot
                    # make an oversized file smaller. Preserve the typed error
                    # so the task handler can report a clear size-specific
                    # failure instead of falling back to SUBMIT_FAILED.
                    raise
                except Exception as exc:
                    last_error = exc
                    should_retry = isinstance(
                        exc,
                        (aiohttp.ClientError, asyncio.TimeoutError, TimeoutError),
                    )
                if not should_retry or attempt + 1 >= _REFERENCE_DOWNLOAD_MAX_ATTEMPTS:
                    break
                delay = _reference_download_retry_delay(retry_after, attempt)
                host = urlparse(current).hostname or "unknown"
                status_label = (
                    str(response_status)
                    if response_status is not None
                    else type(last_error).__name__
                )
                print(
                    f"[media] retry reference download host={host} status={status_label} "
                    f"retry={attempt + 1}/{_REFERENCE_DOWNLOAD_MAX_ATTEMPTS - 1} "
                    f"wait={delay:.1f}s",
                    flush=True,
                )
                await asyncio.sleep(delay)
    raise ValueError(str(last_error) if last_error else "Failed to download reference image")


def _reference_destination_names(names, count: int) -> list[str]:
    """Build safe, stable temporary names without losing uploaded filenames."""
    values = list(names) if isinstance(names, (list, tuple)) else []
    used: set[str] = set()
    result: list[str] = []
    for index in range(max(0, int(count))):
        raw = str(values[index] if index < len(values) else "").strip()
        # A browser File name may contain a path when it came from a drag/drop
        # source. Only its leaf is meaningful to Dola and it must never escape
        # the task-owned temporary directory.
        raw = re.split(r"[\\/]", raw)[-1]
        raw = unicodedata.normalize("NFC", re.sub(r"[\x00-\x1f\x7f]", "", raw)).strip()
        if raw in {"", ".", ".."}:
            raw = f"reference-{index + 1}"
        raw = raw[:180]
        candidate = raw
        duplicate = 2
        stem = Path(raw).stem or f"reference-{index + 1}"
        suffix = Path(raw).suffix
        while candidate.casefold() in used:
            candidate = f"{stem}-{duplicate}{suffix}"
            duplicate += 1
        used.add(candidate.casefold())
        result.append(candidate)
    return result


async def download_reference_images(
    urls: list[str], task_id: str, names: list[str] | None = None
) -> tuple[Path | None, list[str]]:
    """Download references, retaining their uploaded filenames where safe."""
    urls = await validate_reference_urls(urls)
    if not urls:
        return None, []
    root = Path(tempfile.mkdtemp(prefix=f"dola_ref_{task_id}_"))
    try:
        destination_names = _reference_destination_names(names, len(urls))
        connector = aiohttp.TCPConnector(
            limit=max(1, config.REFERENCE_DOWNLOAD_CONCURRENCY)
        )
        async with aiohttp.ClientSession(connector=connector) as session:
            semaphore = asyncio.Semaphore(
                min(config.REFERENCE_DOWNLOAD_CONCURRENCY, len(urls))
            )

            async def download_at(index: int, url: str) -> tuple[int, str]:
                async with semaphore:
                    path = await download_one_image(session, url, root / destination_names[index])
                    return index, str(path)

            downloaded = await asyncio.gather(
                *(download_at(index, url) for index, url in enumerate(urls))
            )
            paths = [path for _, path in sorted(downloaded)]
        return root, paths
    except Exception:
        for child in root.glob("*"):
            child.unlink(missing_ok=True)
        root.rmdir()
        raise
