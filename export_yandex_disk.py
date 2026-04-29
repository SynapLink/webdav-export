#!/usr/bin/env python3
"""Export all active files from a Yandex Disk account.

The default method is WebDAV with a Yandex login and app password. The REST API
OAuth path is still available by setting YANDEX_DISK_METHOD=rest.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


API_BASE = "https://cloud-api.yandex.net/v1/disk"
WEBDAV_BASE = "https://webdav.yandex.com/"
USER_AGENT = "yandex-disk-export/1.0"
RETRYABLE_HTTP_STATUS = {408, 425, 429, 500, 502, 503, 504}
INVALID_WINDOWS_CHARS = set('<>:"\\|?*')
WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
DAV_NS = "{DAV:}"


class YandexDiskError(RuntimeError):
    """Raised when Yandex Disk returns an unrecoverable API error."""


class IncompleteDownloadError(OSError):
    """Raised when a download finishes before the advertised size."""


@dataclass
class ExportStats:
    directories: int = 0
    files: int = 0
    downloaded: int = 0
    skipped: int = 0
    failed: int = 0
    bytes_downloaded: int = 0


def load_dotenv(path: Path) -> None:
    """Load KEY=VALUE pairs from a .env file without overriding real env vars."""
    if not path.exists():
        return
    if not path.is_file():
        raise ValueError(f"Env file is not a file: {path}")

    for line_number, raw_line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            raise ValueError(f"Invalid .env line {line_number}: expected KEY=VALUE")

        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            raise ValueError(f"Invalid .env line {line_number}: empty key")
        if key in os.environ:
            continue

        os.environ[key] = parse_dotenv_value(value.strip())


def parse_dotenv_value(value: str) -> str:
    if not value:
        return ""
    if value[0] in {"'", '"'}:
        quote = value[0]
        if len(value) < 2 or not value.endswith(quote):
            raise ValueError("Invalid quoted .env value")
        value = value[1:-1]
        if quote == '"':
            value = (
                value.replace("\\n", "\n")
                .replace("\\r", "\r")
                .replace("\\t", "\t")
                .replace('\\"', '"')
                .replace("\\\\", "\\")
            )
        return value

    if " #" in value:
        value = value.split(" #", 1)[0].rstrip()
    return value


def env_bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def env_int(name: str, default: int) -> int:
    value = os.environ.get(name)
    if value is None or not value.strip():
        return default
    return int(value)


def env_float(name: str, default: float) -> float:
    value = os.environ.get(name)
    if value is None or not value.strip():
        return default
    return float(value)


def create_output_dir(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        return True
    except OSError as exc:
        print(
            f"Cannot create output directory: {path}",
            file=sys.stderr,
        )
        if path.drive and not Path(path.drive + "\\").exists():
            print(
                f"The drive {path.drive}\\ does not exist. Change YANDEX_DISK_OUTPUT "
                "in .env or pass --output with an existing drive/path.",
                file=sys.stderr,
            )
        else:
            print(f"OS error: {exc}", file=sys.stderr)
        return False


class ManifestWriter:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = self.path.open("w", encoding="utf-8")

    def write(self, record: dict[str, Any]) -> None:
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            **record,
        }
        self._handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        self._handle.flush()

    def close(self) -> None:
        self._handle.close()

    def __enter__(self) -> "ManifestWriter":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class YandexDiskClient:
    def __init__(self, token: str, timeout: float, retries: int, quiet: bool = False) -> None:
        self.token = token
        self.timeout = timeout
        self.retries = max(1, retries)
        self.quiet = quiet

    def resource(self, path: str, page_size: int, offset: int) -> dict[str, Any]:
        return self._get_json(
            "/resources",
            {
                "path": path,
                "limit": str(page_size),
                "offset": str(offset),
            },
        )

    def download_href(self, path: str) -> str:
        payload = self._get_json("/resources/download", {"path": path})
        href = payload.get("href")
        if not isinstance(href, str) or not href:
            raise YandexDiskError(f"Yandex API did not return a download URL for {path!r}")
        return href

    def download_headers(self) -> dict[str, str]:
        return {}

    def _get_json(self, endpoint: str, params: dict[str, str]) -> dict[str, Any]:
        query = urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
        url = f"{API_BASE}{endpoint}?{query}"
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "application/json",
                "Authorization": f"OAuth {self.token}",
                "User-Agent": USER_AGENT,
            },
        )

        for attempt in range(1, self.retries + 1):
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    raw = response.read()
                return json.loads(raw.decode("utf-8"))
            except urllib.error.HTTPError as exc:
                detail = _read_error_detail(exc)
                if exc.code in RETRYABLE_HTTP_STATUS and attempt < self.retries:
                    _sleep_before_retry(attempt, exc.headers, self.quiet)
                    continue
                raise YandexDiskError(f"Yandex API returned HTTP {exc.code}: {detail}") from exc
            except (TimeoutError, socket.timeout, urllib.error.URLError) as exc:
                if attempt < self.retries:
                    _sleep_before_retry(attempt, None, self.quiet)
                    continue
                raise YandexDiskError(f"Yandex API request failed: {exc}") from exc

        raise YandexDiskError("Yandex API request failed after retries")


class WebDAVClient:
    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        timeout: float,
        retries: int,
        quiet: bool = False,
    ) -> None:
        self.base_url = base_url.rstrip("/") + "/"
        self.username = username
        self.password = password
        self.timeout = timeout
        self.retries = max(1, retries)
        self.quiet = quiet
        basic = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
        self._auth_headers = {"Authorization": f"Basic {basic}"}

    def resource(self, path: str, page_size: int, offset: int) -> dict[str, Any]:
        del page_size
        if offset > 0:
            return {"_embedded": {"items": [], "total": 0}}

        items = self._propfind(normalize_webdav_path(path))
        return {"_embedded": {"items": items, "total": len(items)}}

    def download_href(self, path: str) -> str:
        return self._path_to_url(normalize_webdav_path(path))

    def download_headers(self) -> dict[str, str]:
        return dict(self._auth_headers)

    def _propfind(self, path: str) -> list[dict[str, Any]]:
        body = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<d:propfind xmlns:d="DAV:">'
            "<d:prop>"
            "<d:resourcetype/>"
            "<d:getcontentlength/>"
            "<d:getlastmodified/>"
            "<d:getetag/>"
            "<d:getcontenttype/>"
            "</d:prop>"
            "</d:propfind>"
        ).encode("utf-8")
        headers = {
            **self._auth_headers,
            "Accept": "application/xml, text/xml",
            "Content-Type": "application/xml; charset=utf-8",
            "Depth": "1",
            "User-Agent": USER_AGENT,
        }
        request = urllib.request.Request(
            self._path_to_url(path),
            data=body,
            headers=headers,
            method="PROPFIND",
        )

        for attempt in range(1, self.retries + 1):
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    raw = response.read()
                return self._parse_propfind(path, raw)
            except urllib.error.HTTPError as exc:
                detail = _read_error_detail(exc)
                if exc.code in RETRYABLE_HTTP_STATUS and attempt < self.retries:
                    _sleep_before_retry(attempt, exc.headers, self.quiet)
                    continue
                raise YandexDiskError(f"WebDAV returned HTTP {exc.code}: {detail}") from exc
            except (TimeoutError, socket.timeout, urllib.error.URLError) as exc:
                if attempt < self.retries:
                    _sleep_before_retry(attempt, None, self.quiet)
                    continue
                raise YandexDiskError(f"WebDAV request failed: {exc}") from exc

        raise YandexDiskError("WebDAV request failed after retries")

    def _parse_propfind(self, directory_path: str, raw: bytes) -> list[dict[str, Any]]:
        try:
            root = ET.fromstring(raw)
        except ET.ParseError as exc:
            raise YandexDiskError(f"WebDAV returned invalid XML: {exc}") from exc

        directory_path = normalize_webdav_path(directory_path)
        items: list[dict[str, Any]] = []
        for response in root.findall(f"{DAV_NS}response"):
            href = response.findtext(f"{DAV_NS}href")
            if not href:
                continue

            item_path = normalize_webdav_path(href_to_path(href))
            if same_webdav_path(item_path, directory_path):
                continue

            prop = response.find(
                f"{DAV_NS}propstat/{DAV_NS}prop",
            )
            if prop is None:
                continue

            resource_type = prop.find(f"{DAV_NS}resourcetype")
            is_dir = resource_type is not None and resource_type.find(f"{DAV_NS}collection") is not None
            item_type = "dir" if is_dir else "file"
            size = parse_optional_int(prop.findtext(f"{DAV_NS}getcontentlength"))
            name = path_name(item_path)

            items.append(
                {
                    "name": name,
                    "path": item_path,
                    "type": item_type,
                    "size": size,
                    "modified": prop.findtext(f"{DAV_NS}getlastmodified"),
                    "etag": prop.findtext(f"{DAV_NS}getetag"),
                    "mime_type": prop.findtext(f"{DAV_NS}getcontenttype"),
                }
            )

        return items

    def _path_to_url(self, path: str) -> str:
        path = normalize_webdav_path(path)
        if path == "/":
            return self.base_url

        encoded = "/".join(
            urllib.parse.quote(segment, safe="")
            for segment in path.strip("/").split("/")
        )
        return urllib.parse.urljoin(self.base_url, encoded)


def _read_error_detail(exc: urllib.error.HTTPError) -> str:
    try:
        body = exc.read().decode("utf-8", errors="replace")
    except Exception:
        return exc.reason or "unknown error"

    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return body.strip() or exc.reason or "unknown error"

    for key in ("message", "description", "error"):
        value = payload.get(key)
        if value:
            return str(value)
    return body.strip() or exc.reason or "unknown error"


def _sleep_before_retry(
    attempt: int,
    headers: urllib.response.addinfourl | Any | None,
    quiet: bool,
) -> None:
    delay = None
    retry_after = headers.get("Retry-After") if headers else None
    if retry_after and str(retry_after).isdigit():
        delay = min(120, int(str(retry_after)))
    if delay is None:
        delay = min(60, 2 ** (attempt - 1))

    if not quiet:
        print(f"Retrying in {delay}s...", file=sys.stderr)
    time.sleep(delay)


def parse_optional_int(value: str | None) -> int | None:
    if value is None:
        return None
    value = value.strip()
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def normalize_webdav_path(path: str) -> str:
    path = urllib.parse.urlparse(path).path if "://" in path else path
    path = urllib.parse.unquote(path)
    if path.startswith("disk:"):
        path = path[5:]
    if not path or path == "/":
        return "/"
    if not path.startswith("/"):
        path = f"/{path}"
    return "/" + "/".join(segment for segment in path.split("/") if segment)


def normalize_rest_path(path: str) -> str:
    path = path.strip()
    if not path or path == "/":
        return "disk:/"
    if path.startswith("disk:"):
        return path
    if path.startswith("/"):
        return f"disk:{path}"
    return f"disk:/{path}"


def href_to_path(href: str) -> str:
    parsed = urllib.parse.urlparse(href)
    path = parsed.path if parsed.path else href
    return urllib.parse.unquote(path)


def path_name(path: str) -> str:
    path = normalize_webdav_path(path)
    if path == "/":
        return "_"
    return path.rsplit("/", 1)[-1] or "_"


def same_webdav_path(left: str, right: str) -> bool:
    return normalize_webdav_path(left).rstrip("/") == normalize_webdav_path(right).rstrip("/")


def sanitize_segment(name: str) -> str:
    cleaned = []
    for char in name:
        if ord(char) < 32 or char in INVALID_WINDOWS_CHARS:
            cleaned.append("_")
        else:
            cleaned.append(char)

    result = "".join(cleaned).rstrip(" .")
    if not result:
        result = "_"

    stem = result.split(".", 1)[0].upper()
    if stem in WINDOWS_RESERVED_NAMES:
        result = f"_{result}"

    return result


def unique_local_name(original_name: str, used_names: set[str]) -> str:
    safe = sanitize_segment(original_name)
    candidate = safe
    suffix = 1
    stem, extension = os.path.splitext(safe)

    while candidate.casefold() in used_names:
        candidate = f"{stem}~{suffix}{extension}"
        suffix += 1

    used_names.add(candidate.casefold())
    return candidate


def item_name(item: dict[str, Any]) -> str:
    name = item.get("name")
    if isinstance(name, str) and name:
        return name

    remote_path = str(item.get("path", "")).rstrip("/")
    fallback = remote_path.rsplit("/", 1)[-1]
    return urllib.parse.unquote(fallback) or "_"


def iter_directory_items(
    client: YandexDiskClient,
    remote_path: str,
    page_size: int,
) -> Iterable[dict[str, Any]]:
    offset = 0
    while True:
        payload = client.resource(remote_path, page_size=page_size, offset=offset)
        embedded = payload.get("_embedded") or {}
        items = embedded.get("items") or []
        if not isinstance(items, list):
            raise YandexDiskError(f"Unexpected API response while listing {remote_path!r}")

        for item in items:
            if isinstance(item, dict):
                yield item

        offset += len(items)
        total = embedded.get("total")
        if not items:
            return
        if isinstance(total, int) and offset >= total:
            return


def file_md5(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.md5(usedforsecurity=False)
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def should_skip_existing(
    local_path: Path,
    remote_size: int | None,
    remote_md5: str | None,
    verify_md5: bool,
    overwrite: bool,
) -> bool:
    if overwrite or not local_path.exists() or not local_path.is_file():
        return False

    if remote_size is not None and local_path.stat().st_size != remote_size:
        return False

    if verify_md5 and remote_md5:
        return file_md5(local_path).lower() == remote_md5.lower()

    return True


def download_remote_file(
    client: YandexDiskClient,
    remote_path: str,
    local_path: Path,
    remote_size: int | None,
    remote_md5: str | None,
    verify_md5: bool,
    resume: bool,
) -> int:
    local_path.parent.mkdir(parents=True, exist_ok=True)
    partial_path = local_path.with_name(f"{local_path.name}.part")

    if local_path.exists():
        local_path.unlink()

    if not resume and partial_path.exists():
        partial_path.unlink()

    for attempt in range(1, client.retries + 1):
        try:
            href = client.download_href(remote_path)
            _download_once(
                href,
                partial_path,
                remote_size,
                client.timeout,
                resume,
                client.quiet,
                client.download_headers(),
            )

            if verify_md5 and remote_md5:
                actual_md5 = file_md5(partial_path)
                if actual_md5.lower() != remote_md5.lower():
                    partial_path.unlink(missing_ok=True)
                    raise OSError(
                        f"MD5 mismatch for {remote_path}: expected {remote_md5}, got {actual_md5}"
                    )

            os.replace(partial_path, local_path)
            return local_path.stat().st_size
        except urllib.error.HTTPError as exc:
            if exc.code == 416 and remote_size is not None and partial_path.exists():
                if partial_path.stat().st_size == remote_size:
                    os.replace(partial_path, local_path)
                    return local_path.stat().st_size

            if exc.code in RETRYABLE_HTTP_STATUS and attempt < client.retries:
                _sleep_before_retry(attempt, exc.headers, client.quiet)
                continue
            raise
        except (TimeoutError, socket.timeout, urllib.error.URLError, IncompleteDownloadError):
            if attempt < client.retries:
                _sleep_before_retry(attempt, None, client.quiet)
                continue
            raise

    raise OSError(f"Download failed after retries: {remote_path}")


def _download_once(
    href: str,
    partial_path: Path,
    expected_size: int | None,
    timeout: float,
    resume: bool,
    quiet: bool,
    extra_headers: dict[str, str] | None = None,
) -> None:
    start = partial_path.stat().st_size if resume and partial_path.exists() else 0
    if expected_size is not None and start >= expected_size:
        partial_path.parent.mkdir(parents=True, exist_ok=True)
        if start > expected_size:
            with partial_path.open("wb") as handle:
                handle.truncate(expected_size)
        else:
            partial_path.touch(exist_ok=True)
        return

    headers = {"User-Agent": USER_AGENT}
    if extra_headers:
        headers.update(extra_headers)
    if start > 0:
        headers["Range"] = f"bytes={start}-"

    request = urllib.request.Request(href, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        status = getattr(response, "status", response.getcode())
        if start > 0 and status == 206:
            mode = "ab"
            downloaded = start
        else:
            mode = "wb"
            downloaded = 0

        partial_path.parent.mkdir(parents=True, exist_ok=True)
        last_report = time.monotonic()
        with partial_path.open(mode) as handle:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                handle.write(chunk)
                downloaded += len(chunk)

                if not quiet and time.monotonic() - last_report >= 5:
                    print(_format_progress(downloaded, expected_size))
                    last_report = time.monotonic()

    if expected_size is not None and partial_path.stat().st_size != expected_size:
        actual = partial_path.stat().st_size
        raise IncompleteDownloadError(f"incomplete download: expected {expected_size} bytes, got {actual}")


def _format_progress(downloaded: int, expected_size: int | None) -> str:
    if expected_size:
        percent = downloaded / expected_size * 100
        return f"  {downloaded / 1024 / 1024:.1f} MiB / {expected_size / 1024 / 1024:.1f} MiB ({percent:.1f}%)"
    return f"  {downloaded / 1024 / 1024:.1f} MiB"


def export_directory(
    client: YandexDiskClient,
    remote_path: str,
    local_dir: Path,
    page_size: int,
    manifest: ManifestWriter,
    stats: ExportStats,
    args: argparse.Namespace,
) -> None:
    if not args.dry_run:
        local_dir.mkdir(parents=True, exist_ok=True)
    stats.directories += 1
    manifest.write(
        {
            "type": "dir",
            "remote_path": remote_path,
            "local_path": str(local_dir),
            "status": "dry_run" if args.dry_run else "created",
        }
    )

    used_names: set[str] = set()
    try:
        items = list(iter_directory_items(client, remote_path, page_size))
    except Exception as exc:
        stats.failed += 1
        manifest.write(
            {
                "type": "dir",
                "remote_path": remote_path,
                "local_path": str(local_dir),
                "status": "failed",
                "error": str(exc),
            }
        )
        if args.stop_on_error:
            raise
        print(f"[failed] {remote_path}: {exc}", file=sys.stderr)
        return

    for item in items:
        name = item_name(item)
        remote_item_path = str(item.get("path") or f"{remote_path.rstrip('/')}/{name}")
        local_name = unique_local_name(name, used_names)
        local_item_path = local_dir / local_name
        item_type = item.get("type")

        if item_type == "dir":
            if not args.quiet:
                print(f"[dir] {remote_item_path}")
            export_directory(
                client,
                remote_item_path,
                local_item_path,
                page_size,
                manifest,
                stats,
                args,
            )
        elif item_type == "file":
            export_file(client, item, remote_item_path, local_item_path, manifest, stats, args)
        else:
            stats.failed += 1
            manifest.write(
                {
                    "type": str(item_type or "unknown"),
                    "remote_path": remote_item_path,
                    "local_path": str(local_item_path),
                    "status": "skipped",
                    "error": f"unsupported item type: {item_type!r}",
                }
            )
            print(f"[skipped] unsupported item type {item_type!r}: {remote_item_path}", file=sys.stderr)


def export_file(
    client: YandexDiskClient,
    item: dict[str, Any],
    remote_path: str,
    local_path: Path,
    manifest: ManifestWriter,
    stats: ExportStats,
    args: argparse.Namespace,
) -> None:
    stats.files += 1
    remote_size = item.get("size") if isinstance(item.get("size"), int) else None
    remote_md5 = item.get("md5") if isinstance(item.get("md5"), str) else None

    base_record = {
        "type": "file",
        "remote_path": remote_path,
        "local_path": str(local_path),
        "size": remote_size,
        "modified": item.get("modified"),
        "md5": remote_md5,
        "sha256": item.get("sha256"),
        "etag": item.get("etag"),
        "mime_type": item.get("mime_type"),
    }

    try:
        if should_skip_existing(
            local_path,
            remote_size,
            remote_md5,
            args.verify_md5,
            args.overwrite,
        ):
            stats.skipped += 1
            manifest.write({**base_record, "status": "skipped_existing"})
            if not args.quiet:
                print(f"[skip] {remote_path}")
            return

        if args.dry_run:
            manifest.write({**base_record, "status": "dry_run"})
            if not args.quiet:
                print(f"[dry-run] {remote_path} -> {local_path}")
            return

        if not args.quiet:
            size_label = f" ({remote_size / 1024 / 1024:.1f} MiB)" if remote_size else ""
            print(f"[download] {remote_path}{size_label}")

        downloaded = download_remote_file(
            client,
            remote_path,
            local_path,
            remote_size,
            remote_md5,
            args.verify_md5,
            resume=not args.no_resume,
        )
        stats.downloaded += 1
        stats.bytes_downloaded += downloaded
        manifest.write({**base_record, "status": "downloaded", "downloaded_bytes": downloaded})
    except Exception as exc:
        stats.failed += 1
        manifest.write({**base_record, "status": "failed", "error": str(exc)})
        print(f"[failed] {remote_path}: {exc}", file=sys.stderr)
        if args.stop_on_error:
            raise


def parse_args() -> argparse.Namespace:
    env_parser = argparse.ArgumentParser(add_help=False)
    env_parser.add_argument(
        "--env-file",
        type=Path,
        default=Path(os.environ.get("YANDEX_DISK_ENV_FILE", ".env")),
        help="Path to a .env file. Defaults to .env.",
    )
    env_args, _ = env_parser.parse_known_args()
    load_dotenv(env_args.env_file)

    parser = argparse.ArgumentParser(
        description="Export all active files from Yandex Disk to a local folder.",
        parents=[env_parser],
    )
    parser.add_argument(
        "--method",
        choices=("webdav", "rest"),
        default=os.environ.get("YANDEX_DISK_METHOD", "webdav").strip().lower(),
        help="Export method. Defaults to YANDEX_DISK_METHOD or webdav.",
    )
    parser.add_argument(
        "--webdav-url",
        default=os.environ.get("YANDEX_DISK_WEBDAV_URL", WEBDAV_BASE),
        help="Yandex Disk WebDAV endpoint.",
    )
    parser.add_argument(
        "--username",
        default=(
            os.environ.get("YANDEX_DISK_WEBDAV_USERNAME")
            or os.environ.get("YANDEX_DISK_USERNAME")
        ),
        help="Yandex username/email for WebDAV. Defaults to YANDEX_DISK_WEBDAV_USERNAME.",
    )
    parser.add_argument(
        "--password",
        default=(
            os.environ.get("YANDEX_DISK_WEBDAV_PASSWORD")
            or os.environ.get("YANDEX_DISK_APP_PASSWORD")
            or os.environ.get("YANDEX_DISK_PASSWORD")
        ),
        help="Yandex Disk WebDAV app password. Prefer .env over command-line history.",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("YANDEX_DISK_TOKEN"),
        help="Yandex OAuth token for --method rest.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(os.environ.get("YANDEX_DISK_OUTPUT", "yandex-disk-export")),
        help="Export output directory. Defaults to YANDEX_DISK_OUTPUT or ./yandex-disk-export.",
    )
    parser.add_argument(
        "--remote-root",
        default=os.environ.get("YANDEX_DISK_ROOT", "/"),
        help="Yandex Disk path to export. Defaults to YANDEX_DISK_ROOT or /.",
    )
    parser.add_argument(
        "--page-size",
        type=int,
        default=env_int("YANDEX_DISK_PAGE_SIZE", 1000),
        help="Number of directory entries requested per API page.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=env_float("YANDEX_DISK_TIMEOUT", 60.0),
        help="HTTP timeout in seconds.",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=env_int("YANDEX_DISK_RETRIES", 5),
        help="Retry attempts per API/download step.",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        default=env_bool("YANDEX_DISK_OVERWRITE"),
        help="Re-download files even if they exist.",
    )
    parser.add_argument(
        "--verify-md5",
        action="store_true",
        default=env_bool("YANDEX_DISK_VERIFY_MD5"),
        help="Verify downloaded files when Yandex provides MD5.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=env_bool("YANDEX_DISK_DRY_RUN"),
        help="List what would be exported without downloading files.",
    )
    parser.add_argument(
        "--no-resume",
        action="store_true",
        default=env_bool("YANDEX_DISK_NO_RESUME"),
        help="Discard .part files instead of resuming them.",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        default=env_bool("YANDEX_DISK_QUIET"),
        help="Reduce console output.",
    )
    parser.add_argument(
        "--stop-on-error",
        action="store_true",
        default=env_bool("YANDEX_DISK_STOP_ON_ERROR"),
        help="Stop on the first failed item.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.method == "rest" and not args.token:
        print(
            "Missing OAuth token. Add YANDEX_DISK_TOKEN to .env, set it in the environment, or pass --token.",
            file=sys.stderr,
        )
        return 2
    if args.method == "webdav" and (not args.username or not args.password):
        print(
            "Missing WebDAV credentials. Add YANDEX_DISK_WEBDAV_USERNAME and "
            "YANDEX_DISK_WEBDAV_PASSWORD to .env, or pass --username and --password.",
            file=sys.stderr,
        )
        return 2

    if args.page_size < 1:
        print("--page-size must be at least 1", file=sys.stderr)
        return 2

    output_dir = args.output.resolve()
    files_dir = output_dir / "files"
    manifest_path = output_dir / "manifest.jsonl"
    if not create_output_dir(output_dir):
        return 2

    if args.method == "webdav":
        client = WebDAVClient(
            base_url=args.webdav_url,
            username=args.username,
            password=args.password,
            timeout=args.timeout,
            retries=args.retries,
            quiet=args.quiet,
        )
        remote_root = normalize_webdav_path(args.remote_root)
    else:
        client = YandexDiskClient(
            token=args.token,
            timeout=args.timeout,
            retries=args.retries,
            quiet=args.quiet,
        )
        remote_root = normalize_rest_path(args.remote_root)
    stats = ExportStats()

    started = time.monotonic()
    with ManifestWriter(manifest_path) as manifest:
        export_directory(
            client=client,
            remote_path=remote_root,
            local_dir=files_dir,
            page_size=args.page_size,
            manifest=manifest,
            stats=stats,
            args=args,
        )

    elapsed = time.monotonic() - started
    print(
        "Export complete: "
        f"{stats.downloaded} downloaded, "
        f"{stats.skipped} skipped, "
        f"{stats.failed} failed, "
        f"{stats.files} files seen, "
        f"{stats.directories} directories seen, "
        f"{stats.bytes_downloaded / 1024 / 1024:.1f} MiB downloaded "
        f"in {elapsed:.1f}s."
    )
    print(f"Files: {files_dir}")
    print(f"Manifest: {manifest_path}")
    return 1 if stats.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
