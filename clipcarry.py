#!/usr/bin/env python3
"""
clipcarry.py - LAN clipboard sync for Windows, macOS and Linux.

Syncs plain text, clipboard images (lossless PNG) and copied files/folders (ZIP
bundle extracted into a local inbox and placed on the OS file clipboard) across
all connected machines via a hub-and-spoke LAN model.

Usage:
  # Initialize and run hub on one machine:
  python clipcarry.py --init-hub
  python clipcarry.py

  # Initialize and run client on another machine:
  python clipcarry.py --init-client --hub-url https://<host-ip>:8765 --token <token> --fingerprint <fingerprint>
  python clipcarry.py
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import ctypes.util
import hashlib
import hmac
import http.client
import io
import json
import logging
import os
import platform
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Optional, Union

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
ZIP_MAGICS = (b"PK\x03\x04", b"PK\x05\x06")

KIND_TEXT = "text"
KIND_IMAGE = "image"
KIND_FILES = "files"

ALL_KINDS = (KIND_TEXT, KIND_IMAGE, KIND_FILES)

CONTENT_TYPE_BY_KIND = {
    KIND_TEXT: "text/plain",
    KIND_IMAGE: "image/png",
    KIND_FILES: "application/zip",
}
KIND_BY_CONTENT_TYPE = {v: k for k, v in CONTENT_TYPE_BY_KIND.items()}

DEFAULT_PORT = 8765
DEFAULT_MAX_BYTES = 50 * 1024 * 1024  # 50 MB cap for images and file bundles
DEFAULT_POLL_MS = 400
DEFAULT_INBOX_KEEP = 5
LONG_POLL_TIMEOUT_S = 25
SOCKET_TIMEOUT_S = 120  # stalled connections must not hold a hub thread forever
CERT_VALID_DAYS = 3650
MAX_DISCARDED_BODY_BYTES = 1024 * 1024
SLEEP_GAP_S = 10  # a watcher tick this much late means the machine was suspended
LINUX_LOCK_CHECK_S = 2.0

IS_WINDOWS = platform.system() == "Windows"
IS_MACOS = platform.system() == "Darwin"
IS_LINUX = platform.system() == "Linux"

LOG = logging.getLogger("clipcarry")


@dataclass(frozen=True)
class ClipboardPayload:
    kind: str  # one of ALL_KINDS
    data: bytes
    published: float = field(default=0.0, compare=False)  # set by the hub that stores it

    def age_s(self) -> float:
        """Seconds since the hub stored this copy, counting any time it slept."""
        return max(clock_s() - self.published, 0.0)


def clock_s() -> float:
    """Seconds on a clock that keeps counting during sleep and ignores changes to the time."""
    if IS_WINDOWS:
        tick = ctypes.windll.kernel32.GetTickCount64
        tick.restype = ctypes.c_uint64
        return tick() / 1000.0
    # Linux needs BOOTTIME to count sleep; macOS has no BOOTTIME and its raw clock counts it.
    return time.clock_gettime(getattr(time, "CLOCK_BOOTTIME", None) or time.CLOCK_MONOTONIC_RAW)


def default_config_path() -> Path:
    return Path.home() / ".clipcarry" / "config.json"


def default_inbox_dir() -> Path:
    return Path.home() / ".clipcarry" / "inbox"


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_valid_png(data: bytes) -> bool:
    return len(data) >= len(PNG_MAGIC) and data[: len(PNG_MAGIC)] == PNG_MAGIC


def is_valid_zip(data: bytes) -> bool:
    return len(data) >= 4 and data[:4] in ZIP_MAGICS


def is_valid_text(data: bytes) -> bool:
    try:
        return bool(data.decode("utf-8"))
    except UnicodeDecodeError:
        return False


def normalize_text(text: str) -> str:
    """One form on every OS, so text read back after a paste hashes the same as when it was sent."""
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\0", "")


def is_valid_payload(kind: str, data: bytes) -> bool:
    if kind == KIND_TEXT:
        return is_valid_text(data)
    if kind == KIND_IMAGE:
        return is_valid_png(data)
    if kind == KIND_FILES:
        return is_valid_zip(data)
    return False


# ---------------------------------------------------------------------------
# File Bundle Packing & Safe Extraction
# ---------------------------------------------------------------------------

def _unique_top_name(name: str, used: set[str]) -> str:
    if name not in used:
        used.add(name)
        return name
    stem = Path(name).stem
    suffix = Path(name).suffix
    idx = 2
    while True:
        candidate = f"{stem} ({idx}){suffix}"
        if candidate not in used:
            used.add(candidate)
            return candidate
        idx += 1


def pack_files_to_zip(paths: list[Path], max_bytes: int = DEFAULT_MAX_BYTES) -> Optional[bytes]:
    """
    Pack one or more local files/folders into a deterministic ZIP archive.
    Returns None if no valid files exist or if total uncompressed size exceeds max_bytes.
    """
    existing = [p for p in paths if p.exists()]
    if not existing:
        return None

    entries: list[tuple[str, Optional[Path]]] = []
    total_bytes = 0
    used_top_names: set[str] = set()

    def add(arcname: str, source: Optional[Path]) -> None:
        # macOS hands out accents as separate characters, which look wrong or fail to match elsewhere.
        entries.append((unicodedata.normalize("NFC", arcname), source))

    for raw_path in existing:
        top_name = _unique_top_name(raw_path.name, used_top_names)
        if raw_path.is_file():
            try:
                size = raw_path.stat().st_size
            except OSError:
                continue
            total_bytes += size
            if total_bytes > max_bytes:
                LOG.warning(
                    "Skipping copied files: size exceeds max_bytes (%d bytes)", max_bytes
                )
                return None
            add(top_name, raw_path)
        elif raw_path.is_dir():
            added_any = False
            for root, dirs, files in os.walk(raw_path, followlinks=False):
                dirs.sort()
                files.sort()
                root_path = Path(root)
                rel_root = root_path.relative_to(raw_path)
                rel_prefix = (
                    f"{top_name}/{rel_root.as_posix()}"
                    if str(rel_root) != "."
                    else top_name
                )
                if not dirs and not files:
                    add(f"{rel_prefix}/", None)
                    added_any = True
                for fname in files:
                    fpath = root_path / fname
                    if fpath.is_symlink():
                        continue
                    try:
                        size = fpath.stat().st_size
                    except OSError:
                        continue
                    total_bytes += size
                    if total_bytes > max_bytes:
                        LOG.warning(
                            "Skipping copied folder %s: size exceeds max_bytes (%d bytes)",
                            raw_path.name,
                            max_bytes,
                        )
                        return None
                    add(f"{rel_prefix}/{fname}", fpath)
                    added_any = True
            if not added_any:
                add(f"{top_name}/", None)

    if not entries:
        return None

    entries.sort(key=lambda item: item[0])
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname, src_path in entries:
            zi = zipfile.ZipInfo(filename=arcname, date_time=(2020, 1, 1, 0, 0, 0))
            if src_path is None:
                zf.writestr(zi, b"")
            else:
                zi.compress_type = zipfile.ZIP_DEFLATED
                zf.writestr(zi, src_path.read_bytes())

    zip_bytes = buf.getvalue()
    if len(zip_bytes) > max_bytes:
        LOG.warning("Skipping copied files: compressed archive exceeds max_bytes")
        return None
    return zip_bytes


def extract_zip_to_inbox(
    zip_bytes: bytes,
    inbox_dir: Path,
    batch_label: str,
    max_bytes: int = DEFAULT_MAX_BYTES,
    keep_batches: int = DEFAULT_INBOX_KEEP,
) -> list[Path]:
    """
    Safely extract a ZIP bundle into inbox_dir/<batch_label>/ with zip-slip
    and zip-bomb protection. Returns the list of top-level extracted paths.
    """
    inbox_dir.mkdir(parents=True, exist_ok=True)
    if not IS_WINDOWS:
        os.chmod(inbox_dir, 0o700)
    batch_dir = (inbox_dir / batch_label).resolve()
    if batch_dir.parent != inbox_dir.resolve():
        raise ValueError(f"Unsafe batch label: {batch_label!r}")
    if batch_dir.exists():
        shutil.rmtree(batch_dir, ignore_errors=True)
    batch_dir.mkdir(parents=True, exist_ok=True)

    top_names: list[str] = []
    seen_top: set[str] = set()
    extracted_bytes = 0

    with zipfile.ZipFile(io.BytesIO(zip_bytes), mode="r") as zf:
        for info in zf.infolist():
            raw_name = info.filename.replace("\\", "/")
            has_control_char = any(ord(c) < 32 for c in raw_name)
            if not raw_name or raw_name.startswith("/") or ":" in raw_name or has_control_char:
                raise ValueError(f"Unsafe archive path: {info.filename!r}")
            parts = [p for p in raw_name.split("/") if p]
            if not parts or any(p in (".", "..") for p in parts):
                raise ValueError(f"Unsafe archive path traversal: {info.filename!r}")

            dest = (batch_dir / Path(*parts)).resolve()
            if not dest.is_relative_to(batch_dir):
                raise ValueError(f"Archive path escapes inbox: {info.filename!r}")

            top = parts[0]
            if top not in seen_top:
                seen_top.add(top)
                top_names.append(top)

            if raw_name.endswith("/") or info.is_dir():
                dest.mkdir(parents=True, exist_ok=True)
                continue

            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, dest.open("wb") as dst:
                while True:
                    chunk = src.read(65536)
                    if not chunk:
                        break
                    extracted_bytes += len(chunk)
                    if extracted_bytes > max_bytes:
                        raise ValueError("Archive exceeds max_bytes while extracting")
                    dst.write(chunk)

    prune_inbox(inbox_dir, keep_batches=keep_batches, protect=batch_dir)
    return [batch_dir / name for name in top_names]


def prune_inbox(inbox_dir: Path, keep_batches: int = DEFAULT_INBOX_KEEP, protect: Optional[Path] = None) -> None:
    if not inbox_dir.exists():
        return
    dirs = [d for d in inbox_dir.iterdir() if d.is_dir()]
    dirs.sort(key=lambda d: d.stat().st_mtime, reverse=True)
    for old_dir in dirs[keep_batches:]:
        if protect is not None and old_dir.resolve() == protect.resolve():
            continue
        shutil.rmtree(old_dir, ignore_errors=True)


def _paths_inside_dir(paths: list[Path], parent: Path) -> bool:
    try:
        parent_res = parent.resolve()
        return bool(paths) and all(p.resolve().is_relative_to(parent_res) for p in paths)
    except OSError:
        return False


# ---------------------------------------------------------------------------
# OS Clipboard Backends
# ---------------------------------------------------------------------------

# What a backend read: encoded text, PNG bytes, or the paths of copied files.
ClipboardContent = tuple[str, Union[bytes, list[Path]]]

URL_ONLY = re.compile(r"\s*[a-z][a-z0-9+.-]*://\S+\s*", re.IGNORECASE)


def choose_text_or_image(
    text: str, read_image: Callable[[], Optional[bytes]]
) -> Optional[ClipboardContent]:
    """
    Spreadsheets add a picture to copied cells, where the text is wanted. Browsers add
    the address to a copied image, where the image is.
    """
    if not text or URL_ONLY.fullmatch(text):
        image = read_image()
        if image is not None:
            return KIND_IMAGE, image
    return (KIND_TEXT, text.encode("utf-8", errors="replace")) if text else None


class ClipboardBackend:
    """Platform-specific clipboard reader/writer."""

    def get_sequence_number(self) -> int:
        raise NotImplementedError

    def is_locked(self, fresh: bool = False) -> bool:
        """
        Whether the screen is locked. False where the desktop does not say.
        fresh asks now, for a backend that otherwise reuses a recent answer.
        """
        return False

    def has_syncable_content(self) -> bool:
        raise NotImplementedError

    def read_content(self) -> Optional[ClipboardContent]:
        """The current copy, or None if it is unsupported or its app marked it private."""
        raise NotImplementedError

    def read_payload(
        self, inbox_dir: Path, max_bytes: int, kinds: tuple[str, ...] = ALL_KINDS
    ) -> Optional[ClipboardPayload]:
        content = self.read_content()
        if content is None or content[0] not in kinds:
            return None
        kind, data = content
        if kind == KIND_FILES:
            data = None if _paths_inside_dir(data, inbox_dir) else pack_files_to_zip(data, max_bytes)
        elif kind == KIND_TEXT:
            data = normalize_text(data.decode("utf-8")).encode("utf-8")
        return ClipboardPayload(kind=kind, data=data) if data else None

    def write_text(self, text: str) -> bool:
        raise NotImplementedError

    def write_png(self, png_bytes: bytes) -> bool:
        raise NotImplementedError

    def write_files(self, paths: list[Path]) -> bool:
        raise NotImplementedError

    def stop(self) -> None:
        pass


class WindowsClipboard(ClipboardBackend):
    """
    Uses Win32 user32 via ctypes for 0%-CPU change detection and format checks.
    Text goes through Win32 directly. PowerShell (.NET System.Windows.Forms.Clipboard)
    is only invoked when an image or file drop list is actually copied or received.
    """

    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 2
    HWND_MESSAGE = -3
    WTS_CURRENT_SESSION = 0xFFFFFFFF
    WTS_SESSION_INFO_EX = 25
    WTS_SESSIONSTATE_LOCK = 0
    # Set by password managers and private browsing windows. The first excludes a copy
    # by being present, the others by holding zero.
    EXCLUDE_FORMAT = "ExcludeClipboardContentFromMonitorProcessing"
    PERMISSION_FORMATS = ("CanIncludeInClipboardHistory", "CanUploadToCloudClipboard")

    CF_BITMAP = 2
    CF_DIB = 8
    CF_HDROP = 15
    CF_DIBV5 = 17
    CREATE_NO_WINDOW = 0x08000000

    _READ_FILES_PS = r"""
param([string]$OutPath)
Add-Type -AssemblyName System.Windows.Forms
if ([System.Windows.Forms.Clipboard]::ContainsFileDropList()) {
    $list = [System.Windows.Forms.Clipboard]::GetFileDropList()
    if ($null -ne $list -and $list.Count -gt 0) {
        $lines = New-Object System.Collections.Generic.List[string]
        foreach ($item in $list) { $lines.Add([string]$item) }
        [System.IO.File]::WriteAllLines($OutPath, $lines, [System.Text.Encoding]::UTF8)
        exit 0
    }
}
exit 2
"""

    _WRITE_FILES_PS = r"""
param([string]$InPath)
Add-Type -AssemblyName System.Windows.Forms
$lines = [System.IO.File]::ReadAllLines($InPath, [System.Text.Encoding]::UTF8)
$sc = New-Object System.Collections.Specialized.StringCollection
foreach ($line in $lines) {
    if (-not [string]::IsNullOrWhiteSpace($line)) {
        [void]$sc.Add($line)
    }
}
if ($sc.Count -eq 0) { exit 2 }
[System.Windows.Forms.Clipboard]::SetFileDropList($sc)
"""

    _READ_IMAGE_PS = r"""
param([string]$OutPath)
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$data = [System.Windows.Forms.Clipboard]::GetDataObject()
if ($null -eq $data) { exit 2 }
if ($data.GetDataPresent('PNG')) {
    $ms = $data.GetData('PNG')
    if ($ms -is [System.IO.MemoryStream]) {
        [System.IO.File]::WriteAllBytes($OutPath, $ms.ToArray())
        $ms.Dispose()
        exit 0
    }
}
if ([System.Windows.Forms.Clipboard]::ContainsImage()) {
    $img = [System.Windows.Forms.Clipboard]::GetImage()
    if ($null -ne $img) {
        try {
            $img.Save($OutPath, [System.Drawing.Imaging.ImageFormat]::Png)
            exit 0
        } finally {
            $img.Dispose()
        }
    }
}
exit 2
"""

    _WRITE_IMAGE_PS = r"""
param([string]$InPath)
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$bytes = [System.IO.File]::ReadAllBytes($InPath)
$pngStream = New-Object System.IO.MemoryStream(,$bytes)
$bmpStream = New-Object System.IO.MemoryStream(,$bytes)
$bmp = $null
try {
    $bmp = New-Object System.Drawing.Bitmap($bmpStream)
    $dataObj = New-Object System.Windows.Forms.DataObject
    $dataObj.SetData('PNG', $false, $pngStream)
    $dataObj.SetData([System.Windows.Forms.DataFormats]::Bitmap, $true, $bmp)
    [System.Windows.Forms.Clipboard]::SetDataObject($dataObj, $true, 5, 100)
} finally {
    if ($null -ne $bmp) { $bmp.Dispose() }
    $bmpStream.Dispose()
    $pngStream.Dispose()
}
"""

    def __init__(self) -> None:
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        ptr, uint = ctypes.c_void_p, ctypes.c_uint
        signatures = [
            (self._user32.GetClipboardSequenceNumber, [], ctypes.c_uint32),
            (self._user32.IsClipboardFormatAvailable, [uint], ctypes.c_int),
            (self._user32.RegisterClipboardFormatW, [ctypes.c_wchar_p], uint),
            (self._user32.OpenClipboard, [ptr], ctypes.c_int),
            (self._user32.CloseClipboard, [], ctypes.c_int),
            (self._user32.EmptyClipboard, [], ctypes.c_int),
            (self._user32.GetClipboardData, [uint], ptr),
            (self._user32.SetClipboardData, [uint, ptr], ptr),
            (
                self._user32.CreateWindowExW,
                [uint, ctypes.c_wchar_p, ctypes.c_wchar_p, uint] + [ctypes.c_int] * 4 + [ptr] * 4,
                ptr,
            ),
            (self._user32.DestroyWindow, [ptr], ctypes.c_int),
            (self._kernel32.GlobalAlloc, [uint, ctypes.c_size_t], ptr),
            (self._kernel32.GlobalFree, [ptr], ptr),
            (self._kernel32.GlobalLock, [ptr], ptr),
            (self._kernel32.GlobalUnlock, [ptr], ctypes.c_int),
            (self._kernel32.GlobalSize, [ptr], ctypes.c_size_t),
        ]
        for function, argtypes, restype in signatures:
            function.argtypes, function.restype = argtypes, restype
        self._wtsapi32 = ctypes.WinDLL("wtsapi32", use_last_error=True)
        self._wtsapi32.WTSQuerySessionInformationW.argtypes = [
            ptr, uint, ctypes.c_int, ctypes.POINTER(ptr), ctypes.POINTER(ctypes.c_uint32)
        ]
        self._wtsapi32.WTSFreeMemory.argtypes = [ptr]
        self._locked = False
        self._cf_png = self._user32.RegisterClipboardFormatW("PNG")
        self._cf_exclude = self._user32.RegisterClipboardFormatW(self.EXCLUDE_FORMAT)
        self._cf_permissions = [
            self._user32.RegisterClipboardFormatW(name) for name in self.PERMISSION_FORMATS
        ]

    def get_sequence_number(self) -> int:
        return int(self._user32.GetClipboardSequenceNumber())

    def is_locked(self, fresh: bool = False) -> bool:
        info, size = ctypes.c_void_p(), ctypes.c_uint32()
        if not self._wtsapi32.WTSQuerySessionInformationW(
            None, self.WTS_CURRENT_SESSION, self.WTS_SESSION_INFO_EX,
            ctypes.byref(info), ctypes.byref(size),
        ):
            return self._locked
        try:
            # WTSINFOEXW.Data.WTSInfoExLevel1.SessionFlags; the union is 8-byte aligned.
            flags = ctypes.c_int32.from_address(info.value + 16).value
            self._locked = flags == self.WTS_SESSIONSTATE_LOCK
            return self._locked
        finally:
            self._wtsapi32.WTSFreeMemory(info)

    def has_files(self) -> bool:
        return bool(self._user32.IsClipboardFormatAvailable(self.CF_HDROP))

    def has_image(self) -> bool:
        for fmt in (self._cf_png, self.CF_DIBV5, self.CF_DIB, self.CF_BITMAP):
            if fmt and self._user32.IsClipboardFormatAvailable(fmt):
                return True
        return False

    def has_syncable_content(self) -> bool:
        return self.has_files() or self.has_image() or self._has_format(self.CF_UNICODETEXT)

    def _has_format(self, fmt: int) -> bool:
        return bool(self._user32.IsClipboardFormatAvailable(fmt))

    @contextlib.contextmanager
    def _open_clipboard(self, owner: Optional[int] = None):
        for _ in range(25):
            if self._user32.OpenClipboard(owner):
                break
            time.sleep(0.02)  # another program has it open
        else:
            raise OSError("the clipboard is in use by another program")
        try:
            yield
        finally:
            self._user32.CloseClipboard()

    def _get_bytes(self, fmt: int) -> bytes:
        """Read one format; the clipboard must be open."""
        handle = self._user32.GetClipboardData(fmt)
        address = self._kernel32.GlobalLock(handle) if handle else None
        if not address:
            return b""
        try:
            return ctypes.string_at(address, self._kernel32.GlobalSize(handle))
        finally:
            self._kernel32.GlobalUnlock(handle)

    def _is_private(self) -> bool:
        if self._has_format(self._cf_exclude):
            return True
        permissions = [fmt for fmt in self._cf_permissions if self._has_format(fmt)]
        if not permissions:
            return False
        with self._open_clipboard():
            return any(self._get_bytes(fmt)[:4] == bytes(4) for fmt in permissions)

    def _read_text(self) -> str:
        if not self._has_format(self.CF_UNICODETEXT):
            return ""
        with self._open_clipboard():
            raw = self._get_bytes(self.CF_UNICODETEXT)
        return raw.decode("utf-16-le", errors="replace").split("\0", 1)[0]

    def write_text(self, text: str) -> bool:
        data = (text.replace("\n", "\r\n") + "\0").encode("utf-16-le", errors="replace")
        # SetClipboardData needs the clipboard to be owned by a window.
        window = self._user32.CreateWindowExW(
            0, "STATIC", None, 0, 0, 0, 0, 0, self.HWND_MESSAGE, None, None, None
        )
        handle = self._kernel32.GlobalAlloc(self.GMEM_MOVEABLE, len(data))
        try:
            ctypes.memmove(self._kernel32.GlobalLock(handle), data, len(data))
            self._kernel32.GlobalUnlock(handle)
            with self._open_clipboard(window):
                self._user32.EmptyClipboard()
                if self._user32.SetClipboardData(self.CF_UNICODETEXT, handle):
                    handle = None  # Windows owns the memory now
            return handle is None
        except OSError as exc:
            LOG.warning("Windows clipboard text write failed: %s", exc)
            return False
        finally:
            if handle:
                self._kernel32.GlobalFree(handle)
            self._user32.DestroyWindow(window)

    def _run_ps(self, script_body: str, arg_path: str) -> subprocess.CompletedProcess:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".ps1", delete=False, encoding="utf-8"
        ) as script_file:
            script_file.write(script_body)
            script_path = script_file.name
        try:
            return subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-STA",
                    "-File",
                    script_path,
                    arg_path,
                ],
                capture_output=True,
                timeout=15,
                creationflags=self.CREATE_NO_WINDOW,
            )
        finally:
            try:
                os.unlink(script_path)
            except OSError:
                pass

    def _read_file_paths(self) -> Optional[list[Path]]:
        fd, tmp_path = tempfile.mkstemp(suffix=".txt", prefix="clipcarry_rf_")
        os.close(fd)
        try:
            res = self._run_ps(self._READ_FILES_PS, tmp_path)
            if res.returncode != 0:
                return None
            raw = Path(tmp_path).read_text(encoding="utf-8-sig")
            paths = [Path(line.strip()) for line in raw.splitlines() if line.strip()]
            return paths or None
        except Exception as exc:
            LOG.warning("Windows clipboard file read failed: %s", exc)
            return None
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    def _read_png(self) -> Optional[bytes]:
        fd, tmp_path = tempfile.mkstemp(suffix=".png", prefix="clipcarry_ri_")
        os.close(fd)
        try:
            res = self._run_ps(self._READ_IMAGE_PS, tmp_path)
            if res.returncode != 0:
                return None
            data = Path(tmp_path).read_bytes()
            return data if is_valid_png(data) else None
        except Exception as exc:
            LOG.warning("Windows clipboard image read failed: %s", exc)
            return None
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    def read_content(self) -> Optional[ClipboardContent]:
        if self._is_private():
            return None
        # Check files first so copying an image file in Explorer syncs as a named file
        if self.has_files():
            paths = self._read_file_paths()
            return (KIND_FILES, paths) if paths else None
        return choose_text_or_image(
            self._read_text(), lambda: self._read_png() if self.has_image() else None
        )

    def write_png(self, png_bytes: bytes) -> bool:
        if not is_valid_png(png_bytes):
            return False
        fd, tmp_path = tempfile.mkstemp(suffix=".png", prefix="clipcarry_wi_")
        os.close(fd)
        try:
            Path(tmp_path).write_bytes(png_bytes)
            res = self._run_ps(self._WRITE_IMAGE_PS, tmp_path)
            if res.returncode != 0:
                LOG.warning(
                    "Windows clipboard image write failed (rc=%d): %s",
                    res.returncode,
                    res.stderr.decode("utf-8", errors="replace").strip(),
                )
                return False
            return True
        except Exception as exc:
            LOG.warning("Windows clipboard image write error: %s", exc)
            return False
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    def write_files(self, paths: list[Path]) -> bool:
        if not paths:
            return False
        fd, tmp_path = tempfile.mkstemp(suffix=".txt", prefix="clipcarry_wf_")
        os.close(fd)
        try:
            Path(tmp_path).write_text(
                "\n".join(str(p.resolve()) for p in paths) + "\n", encoding="utf-8"
            )
            res = self._run_ps(self._WRITE_FILES_PS, tmp_path)
            if res.returncode != 0:
                LOG.warning(
                    "Windows clipboard file write failed (rc=%d): %s",
                    res.returncode,
                    res.stderr.decode("utf-8", errors="replace").strip(),
                )
                return False
            return True
        except Exception as exc:
            LOG.warning("Windows clipboard file write error: %s", exc)
            return False
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


class MacOSClipboard(ClipboardBackend):
    """
    Uses built-in macOS osascript (JXA + AppKit.NSPasteboard).
    Maintains a lightweight persistent watcher for changeCount so idle CPU
    stays near 0%, falling back to one-shot polling if the watcher exits.
    """

    _WATCH_JXA = r"""
ObjC.import('AppKit');
ObjC.import('Foundation');
var pb = $.NSPasteboard.generalPasteboard;
var out = $.NSFileHandle.fileHandleWithStandardOutput;
var last = -1;
while (true) {
    var c = pb.changeCount;
    if (c !== last) {
        last = c;
        var s = $(String(c) + "\n").dataUsingEncoding($.NSUTF8StringEncoding);
        out.writeData(s);
    }
    $.NSThread.sleepForTimeInterval(0.4);
}
"""

    _GET_SEQ_JXA = r"""
ObjC.import('AppKit');
String($.NSPasteboard.generalPasteboard.changeCount);
"""

    # Prints the kinds found: "files", or "text" and "image" in either combination.
    _READ_JXA = r"""
ObjC.import('AppKit');
ObjC.import('Foundation');
function run(argv) {
    var dataPath = argv[0], textPath = argv[1];
    var pb = $.NSPasteboard.generalPasteboard;

    // Password managers mark what they copy: https://nspasteboard.org
    var types = ObjC.deepUnwrap(pb.types) || [];
    if (types.indexOf('org.nspasteboard.ConcealedType') >= 0 ||
        types.indexOf('org.nspasteboard.TransientType') >= 0) {
        return "";
    }

    // 1) Check file URLs first so copying a file in Finder preserves its filename
    var items = pb.pasteboardItems;
    if (!items.isNil() && items.count > 0) {
        var filePaths = [];
        for (var i = 0; i < items.count; i++) {
            var item = items.objectAtIndex(i);
            var urlStr = item.stringForType($.NSPasteboardTypeFileURL);
            if (!urlStr.isNil()) {
                var nsUrl = $.NSURL.URLWithString(urlStr);
                if (!nsUrl.isNil()) {
                    var resolved = nsUrl.filePathURL;
                    var pathObj = (!resolved.isNil()) ? resolved.path : nsUrl.path;
                    if (!pathObj.isNil()) {
                        filePaths.push(ObjC.unwrap(pathObj));
                    }
                }
            }
        }
        if (filePaths.length > 0) {
            var content = $(filePaths.join("\n") + "\n").dataUsingEncoding($.NSUTF8StringEncoding);
            content.writeToFileAtomically(dataPath, true);
            return "files";
        }
    }

    var kinds = [];
    var text = pb.stringForType($.NSPasteboardTypeString);
    if (!text.isNil() && text.length > 0) {
        text.dataUsingEncoding($.NSUTF8StringEncoding).writeToFileAtomically(textPath, true);
        kinds.push("text");
    }

    // 2) Image formats (PNG first, then TIFF -> PNG)
    var png = pb.dataForType($.NSPasteboardTypePNG);
    if (png.isNil()) {
        var tiffData = pb.dataForType($.NSPasteboardTypeTIFF);
        if (!tiffData.isNil()) {
            var rep = $.NSBitmapImageRep.imageRepWithData(tiffData);
            if (!rep.isNil()) {
                png = rep.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $({}));
            }
        }
    }
    if (!png.isNil()) {
        png.writeToFileAtomically(dataPath, true);
        kinds.push("image");
    }
    return kinds.join(" ");
}
"""

    _WRITE_TEXT_JXA = r"""
ObjC.import('AppKit');
ObjC.import('Foundation');
function run(argv) {
    var str = $.NSString.stringWithContentsOfFileEncodingError(argv[0], $.NSUTF8StringEncoding, null);
    if (str.isNil()) {
        return "err";
    }
    var pb = $.NSPasteboard.generalPasteboard;
    pb.clearContents;
    return pb.setStringForType(str, $.NSPasteboardTypeString) ? "ok" : "err";
}
"""

    _WRITE_IMAGE_JXA = r"""
ObjC.import('AppKit');
ObjC.import('Foundation');
function run(argv) {
    var inPath = argv[0];
    var data = $.NSData.dataWithContentsOfFile(inPath);
    if (data.isNil()) {
        return "err";
    }
    var pb = $.NSPasteboard.generalPasteboard;
    pb.clearContents;
    pb.setDataForType(data, $.NSPasteboardTypePNG);
    return "ok";
}
"""

    _WRITE_FILES_JXA = r"""
ObjC.import('AppKit');
ObjC.import('Foundation');
function run(argv) {
    var inPath = argv[0];
    var str = $.NSString.stringWithContentsOfFileEncodingError(inPath, $.NSUTF8StringEncoding, null);
    if (str.isNil()) {
        return "err";
    }
    var lines = ObjC.unwrap(str).split(/\r?\n/);
    var urls = $.NSMutableArray.alloc.init;
    for (var i = 0; i < lines.length; i++) {
        var p = lines[i].trim();
        if (p.length > 0) {
            urls.addObject($.NSURL.fileURLWithPath(p));
        }
    }
    if (urls.count === 0) {
        return "err";
    }
    var pb = $.NSPasteboard.generalPasteboard;
    pb.clearContents;
    var ok = pb.writeObjects(urls);
    return ok ? "ok" : "err";
}
"""

    def __init__(self) -> None:
        self._session = self._load_session_api()
        self._lock = threading.Lock()
        self._seq = -1
        self._stop_event = threading.Event()
        self._watcher_proc: Optional[subprocess.Popen] = None
        self._watcher_thread = threading.Thread(
            target=self._watch_loop, name="macos-pb-watch", daemon=True
        )
        self._watcher_thread.start()

    @staticmethod
    def _load_session_api():
        cg = ctypes.CDLL(ctypes.util.find_library("CoreGraphics"))
        cf = ctypes.CDLL(ctypes.util.find_library("CoreFoundation"))
        ptr = ctypes.c_void_p
        cg.CGSessionCopyCurrentDictionary.restype = ptr
        cf.CFStringCreateWithCString.argtypes = [ptr, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFStringCreateWithCString.restype = ptr
        cf.CFDictionaryGetValue.argtypes = [ptr, ptr]
        cf.CFDictionaryGetValue.restype = ptr
        cf.CFBooleanGetValue.argtypes = [ptr]
        cf.CFBooleanGetValue.restype = ctypes.c_bool
        cf.CFRelease.argtypes = [ptr]
        utf8 = 0x08000100
        key = cf.CFStringCreateWithCString(None, b"CGSSessionScreenIsLocked", utf8)
        return cg, cf, key

    def is_locked(self, fresh: bool = False) -> bool:
        cg, cf, key = self._session
        session = cg.CGSessionCopyCurrentDictionary()
        if not session:
            return False  # not running in a desktop session
        try:
            value = cf.CFDictionaryGetValue(session, key)  # present only while locked
            return bool(value) and cf.CFBooleanGetValue(value)
        finally:
            cf.CFRelease(session)

    def _watch_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                proc = subprocess.Popen(
                    ["osascript", "-l", "JavaScript", "-e", self._WATCH_JXA],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    bufsize=1,
                )
                self._watcher_proc = proc
                assert proc.stdout is not None
                for line in proc.stdout:
                    if self._stop_event.is_set():
                        break
                    line = line.strip()
                    if line.lstrip("-").isdigit():
                        with self._lock:
                            self._seq = int(line)
                proc.wait(timeout=2)
            except Exception as exc:
                LOG.debug("macOS pasteboard watcher exited: %s", exc)
            if not self._stop_event.is_set():
                time.sleep(1.0)

    def stop(self) -> None:
        self._stop_event.set()
        proc = self._watcher_proc
        if proc is not None and proc.poll() is None:
            proc.terminate()

    def _refresh_seq_sync(self) -> int:
        try:
            res = subprocess.run(
                ["osascript", "-l", "JavaScript", "-e", self._GET_SEQ_JXA],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if res.returncode == 0:
                val = int(res.stdout.strip())
                with self._lock:
                    self._seq = val
                return val
        except Exception as exc:
            LOG.debug("macOS changeCount refresh failed: %s", exc)
        return -1

    def get_sequence_number(self) -> int:
        with self._lock:
            if self._seq >= 0:
                return self._seq
        return self._refresh_seq_sync()

    def has_syncable_content(self) -> bool:
        return True  # Checked atomically inside read_payload to avoid double osascript spawn

    def _run_jxa_file(self, script_body: str, *args: str) -> subprocess.CompletedProcess:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".js", delete=False, encoding="utf-8"
        ) as script_file:
            script_file.write(script_body)
            script_path = script_file.name
        try:
            return subprocess.run(
                ["osascript", "-l", "JavaScript", script_path, *args],
                capture_output=True,
                text=True,
                timeout=15,
            )
        finally:
            try:
                os.unlink(script_path)
            except OSError:
                pass

    def read_content(self) -> Optional[ClipboardContent]:
        with tempfile.TemporaryDirectory(prefix="clipcarry_") as tmp:
            data_path, text_path = Path(tmp) / "data", Path(tmp) / "text"
            try:
                res = self._run_jxa_file(self._READ_JXA, str(data_path), str(text_path))
                if res.returncode != 0:
                    LOG.warning("macOS clipboard read failed: %s", res.stderr.strip())
                    return None
                kinds = res.stdout.split()
                if KIND_FILES in kinds:
                    raw = data_path.read_text(encoding="utf-8")
                    return KIND_FILES, [Path(line) for line in raw.splitlines() if line]
                text = text_path.read_bytes().decode("utf-8") if KIND_TEXT in kinds else ""
                return choose_text_or_image(
                    text, lambda: data_path.read_bytes() if KIND_IMAGE in kinds else None
                )
            except Exception as exc:
                LOG.warning("macOS clipboard read failed: %s", exc)
                return None

    def write_text(self, text: str) -> bool:
        return self._write_from_file(self._WRITE_TEXT_JXA, text.encode("utf-8"))

    def write_png(self, png_bytes: bytes) -> bool:
        return is_valid_png(png_bytes) and self._write_from_file(self._WRITE_IMAGE_JXA, png_bytes)

    def write_files(self, paths: list[Path]) -> bool:
        listing = "".join(f"{p.resolve()}\n" for p in paths)
        return bool(paths) and self._write_from_file(self._WRITE_FILES_JXA, listing.encode("utf-8"))

    def _write_from_file(self, script: str, data: bytes) -> bool:
        with tempfile.TemporaryDirectory(prefix="clipcarry_") as tmp:
            path = Path(tmp) / "data"
            path.write_bytes(data)
            try:
                res = self._run_jxa_file(script, str(path))
            except (OSError, subprocess.SubprocessError) as exc:
                LOG.warning("macOS clipboard write failed: %s", exc)
                return False
        if res.returncode != 0 or res.stdout.strip() != "ok":
            LOG.warning("macOS clipboard write failed: %s", res.stderr.strip())
            return False
        self._refresh_seq_sync()
        return True


def parse_file_uris(text: str) -> list[Path]:
    """Local paths from a text/uri-list or x-special/gnome-copied-files clipboard."""
    paths = []
    for line in text.splitlines():
        uri = urllib.parse.urlsplit(line.strip())
        if uri.scheme == "file" and uri.netloc in ("", "localhost"):
            paths.append(Path(os.fsdecode(urllib.parse.unquote_to_bytes(uri.path))))
    return paths


class LogindLock:
    """The screen lock as loginctl reports it for this user's desktop session."""

    def __init__(self) -> None:
        self._loginctl = shutil.which("loginctl")
        self._guard = threading.Lock()
        self._session_id = ""
        self._locked = False
        self._checked = -LINUX_LOCK_CHECK_S
        self._failures = 0

    def is_locked(self, fresh: bool = False) -> bool:
        with self._guard:
            # A locked answer is never reused, so an unlock is seen on the next call.
            stale = time.monotonic() - self._checked >= LINUX_LOCK_CHECK_S
            if self._loginctl and (fresh or self._locked or stale):
                self._query()
                self._checked = time.monotonic()
            return self._locked

    def _ask(self, *args: str) -> str:
        command = [self._loginctl, *args, "--value"]
        return subprocess.run(
            command, capture_output=True, text=True, timeout=5, check=True
        ).stdout.strip()

    def _find_session(self) -> str:
        # The environment can name an ended or SSH session, so the user's display comes first.
        try:
            session = self._ask("show-user", str(os.getuid()), "--property=Display")
        except subprocess.CalledProcessError:
            session = ""
        return session or os.environ.get("XDG_SESSION_ID", "")

    def _query(self) -> None:
        """Update the answer, keeping the last one when loginctl fails."""
        try:
            self._session_id = self._session_id or self._find_session()
            hint = self._ask("show-session", self._session_id, "--property=LockedHint")
            self._locked = hint == "yes"
            self._failures = 0
        except (OSError, subprocess.SubprocessError) as exc:
            self._session_id = ""  # the session may have ended; look it up again
            self._failures += 1
            if self._failures == 3:
                LOG.warning("Cannot tell whether the screen is locked: %s", exc)


class LinuxClipboard(ClipboardBackend):
    """
    Drives wl-clipboard where the Wayland compositor allows background access, and
    otherwise xclip, which on GNOME reaches the clipboard through XWayland.
    Both tools can offer only one format per copy, so files go out in the format
    the running desktop's file manager reads.
    """

    URI_LIST = "text/uri-list"
    GNOME_FILES = "x-special/gnome-copied-files"
    GNOME_FILES_DESKTOPS = {"GNOME", "UNITY", "X-CINNAMON", "MATE", "XFCE", "PANTHEON", "BUDGIE"}
    TEXT_FORMATS = ("text/plain;charset=utf-8", "UTF8_STRING", "text/plain")
    PRIVATE_FORMAT = "x-kde-passwordManagerHint"
    XFIXES_SET_SELECTION_OWNER_NOTIFY_MASK = 1

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._changes = 0
        self._lock_state = LogindLock()
        self._stop_event = threading.Event()
        self._watcher_proc: Optional[subprocess.Popen] = None
        self._wayland = self._can_watch_wayland()
        if self._wayland:
            watch = self._watch_wayland
        elif os.environ.get("DISPLAY") and shutil.which("xclip"):
            watch = self._open_x11_watch()
        else:
            raise RuntimeError(
                "No usable clipboard. Install wl-clipboard (Wayland on KDE, Sway, Hyprland) or "
                "xclip (X11, and Wayland on GNOME), and start clipcarry inside the desktop session."
            )
        threading.Thread(target=watch, name="linux-clipboard-watch", daemon=True).start()

    @staticmethod
    def _can_watch_wayland() -> bool:
        if not os.environ.get("WAYLAND_DISPLAY") or not shutil.which("wl-paste"):
            return False
        # Exits at once when the compositor lacks a data-control protocol, as GNOME's does.
        probe = subprocess.Popen(
            ["wl-paste", "--watch", "true"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        try:
            probe.wait(timeout=0.5)
            return False
        except subprocess.TimeoutExpired:
            probe.kill()
            probe.wait()
            return True

    def _count_change(self) -> None:
        with self._lock:
            self._changes += 1

    def _watch_wayland(self) -> None:
        while not self._stop_event.is_set():
            with subprocess.Popen(
                ["wl-paste", "--watch", "echo"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
            ) as proc:
                self._watcher_proc = proc
                for _ in proc.stdout:
                    self._count_change()
            self._stop_event.wait(1.0)

    def _open_x11_watch(self):
        """Subscribe to CLIPBOARD owner changes; returns the blocking loop to run in a thread."""
        x11_name, xfixes_name = ctypes.util.find_library("X11"), ctypes.util.find_library("Xfixes")
        if not x11_name or not xfixes_name:
            raise RuntimeError("libX11 and libXfixes are required (Debian/Ubuntu: libxfixes3)")
        x11, xfixes = ctypes.CDLL(x11_name), ctypes.CDLL(xfixes_name)
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        x11.XDefaultRootWindow.restype = ctypes.c_ulong
        x11.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        x11.XInternAtom.restype = ctypes.c_ulong
        x11.XNextEvent.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        xfixes.XFixesQueryExtension.argtypes = [ctypes.c_void_p] + [ctypes.POINTER(ctypes.c_int)] * 2
        xfixes.XFixesSelectSelectionInput.argtypes = [ctypes.c_void_p] + [ctypes.c_ulong] * 3

        display = x11.XOpenDisplay(None)
        if not display:
            raise RuntimeError(f"Cannot open X display {os.environ.get('DISPLAY')!r}")
        event_base, error_base = ctypes.c_int(), ctypes.c_int()
        if not xfixes.XFixesQueryExtension(display, ctypes.byref(event_base), ctypes.byref(error_base)):
            raise RuntimeError("The X server lacks the XFIXES extension")
        xfixes.XFixesSelectSelectionInput(
            display,
            x11.XDefaultRootWindow(display),
            x11.XInternAtom(display, b"CLIPBOARD", False),
            self.XFIXES_SET_SELECTION_OWNER_NOTIFY_MASK,
        )
        x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x11.XSync(display, False)

        def watch() -> None:
            event = (ctypes.c_long * 24)()  # sizeof(XEvent)
            while True:
                x11.XNextEvent(display, ctypes.byref(event))
                self._count_change()

        return watch

    def stop(self) -> None:
        self._stop_event.set()
        if self._watcher_proc is not None:
            self._watcher_proc.terminate()

    def is_locked(self, fresh: bool = False) -> bool:
        return self._lock_state.is_locked(fresh)

    def get_sequence_number(self) -> int:
        with self._lock:
            return self._changes

    def has_syncable_content(self) -> bool:
        return True  # read_content lists the formats itself

    def _get(self, mime: str) -> bytes:
        cmd = (
            ["wl-paste", "--no-newline", "--type", mime]
            if self._wayland
            else ["xclip", "-selection", "clipboard", "-o", "-t", mime]
        )
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15)
        return res.stdout if res.returncode == 0 else b""

    def _formats(self) -> list[str]:
        if not self._wayland:
            return self._get("TARGETS").decode("utf-8", errors="replace").split()
        res = subprocess.run(
            ["wl-paste", "--list-types"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15
        )
        return res.stdout.decode("utf-8", errors="replace").split()

    def _set(self, mime: str, data: bytes) -> bool:
        cmd = (
            ["wl-copy", "--type", mime]
            if self._wayland
            else ["xclip", "-selection", "clipboard", "-i", "-t", mime]
        )
        # Both tools leave a child serving the clipboard; a captured pipe would never close.
        res = subprocess.run(
            cmd, input=data, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15
        )
        if res.returncode != 0:
            LOG.warning("%s failed to set the clipboard (rc=%d)", cmd[0], res.returncode)
        return res.returncode == 0

    def read_content(self) -> Optional[ClipboardContent]:
        formats = self._formats()
        if self.PRIVATE_FORMAT in formats:
            return None
        for mime in (self.GNOME_FILES, self.URI_LIST):
            paths = parse_file_uris(self._get_text(mime)) if mime in formats else []
            if paths:
                return KIND_FILES, paths
        text_format = next((mime for mime in self.TEXT_FORMATS if mime in formats), None)
        return choose_text_or_image(
            self._get_text(text_format) if text_format else "",
            lambda: self._get_png() if "image/png" in formats else None,
        )

    def _get_text(self, mime: str) -> str:
        return self._get(mime).decode("utf-8", errors="replace")

    def _get_png(self) -> Optional[bytes]:
        data = self._get("image/png")
        return data if is_valid_png(data) else None

    def write_text(self, text: str) -> bool:
        # wl-copy also offers the X11 names for text; xclip offers exactly the one given.
        return self._set("text/plain" if self._wayland else "UTF8_STRING", text.encode("utf-8"))

    def write_png(self, png_bytes: bytes) -> bool:
        return is_valid_png(png_bytes) and self._set("image/png", png_bytes)

    def write_files(self, paths: list[Path]) -> bool:
        if not paths:
            return False
        uris = ["file://" + urllib.parse.quote(os.fsencode(p.resolve())) for p in paths]
        desktops = os.environ.get("XDG_CURRENT_DESKTOP", "").upper().split(":")
        if self.GNOME_FILES_DESKTOPS.intersection(desktops):
            return self._set(self.GNOME_FILES, "\n".join(["copy", *uris]).encode())
        return self._set(self.URI_LIST, "".join(f"{uri}\r\n" for uri in uris).encode())


def create_clipboard_backend() -> ClipboardBackend:
    if IS_WINDOWS:
        return WindowsClipboard()
    if IS_MACOS:
        return MacOSClipboard()
    if IS_LINUX:
        return LinuxClipboard()
    raise RuntimeError(f"Unsupported OS: {platform.system()}")


# ---------------------------------------------------------------------------
# Hub State & HTTP Server
# ---------------------------------------------------------------------------

class HubState:
    """Thread-safe in-memory store for the latest synced clipboard payload."""

    def __init__(self, token: str, max_bytes: int = DEFAULT_MAX_BYTES) -> None:
        self.token = token
        self.max_bytes = max_bytes
        self._cond = threading.Condition()
        self._seq = 0
        self._hash = ""
        self._payload: Optional[ClipboardPayload] = None
        self._sender = ""
        self._closed = False

    def verify_token(self, provided: str) -> bool:
        return bool(provided) and hmac.compare_digest(provided.encode(), self.token.encode())

    def publish(self, payload: ClipboardPayload, sender: str) -> tuple[int, str]:
        """
        Store a payload and return (seq, sha256). Copying the same thing again counts as
        new: another machine may have copied something unsynced since. Machines that still
        hold it ignore it by hash.
        """
        if len(payload.data) > self.max_bytes:
            raise ValueError(f"Payload exceeds max_bytes ({self.max_bytes})")
        if not is_valid_payload(payload.kind, payload.data):
            raise ValueError(f"Invalid payload for kind={payload.kind!r}")
        digest = sha256_hex(payload.data)
        with self._cond:
            self._seq += 1
            self._hash = digest
            self._payload = replace(payload, published=clock_s())
            self._sender = sender
            self._cond.notify_all()
            LOG.info(
                "Hub stored %s seq=%d from=%s size=%d bytes hash=%s",
                payload.kind,
                self._seq,
                sender,
                len(payload.data),
                digest[:12],
            )
            return self._seq, self._hash

    def wait_for_update(
        self, since_seq: int, requester: str, timeout_s: float = LONG_POLL_TIMEOUT_S
    ) -> tuple[int, Optional[ClipboardPayload], str, str]:
        """
        Block until seq > since_seq or timeout expires.
        Returns (current_seq, payload_or_None, hash, sender).
        If the update came from requester itself, payload is None so requester
        advances its cursor without re-downloading its own payload.
        """
        deadline = time.monotonic() + timeout_s
        with self._cond:
            if since_seq > self._seq:
                since_seq = 0  # the hub restarted, so the client's cursor is from an older run
            while self._seq <= since_seq and not self._closed:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return self._seq, None, "", ""
                self._cond.wait(timeout=remaining)
            if self._closed or self._seq <= since_seq:
                return self._seq, None, "", ""
            if self._sender == requester:
                return self._seq, None, self._hash, self._sender
            return self._seq, self._payload, self._hash, self._sender

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()


def make_hub_handler(state: HubState):
    class HubHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = SOCKET_TIMEOUT_S

        def log_message(self, fmt: str, *args) -> None:
            LOG.debug("HTTP %s - %s", self.address_string(), fmt % args)

        def _check_auth(self) -> bool:
            auth = self.headers.get("Authorization", "")
            prefix = "Bearer "
            if not auth.startswith(prefix):
                self._send_json(401, {"error": "missing bearer token"})
                return False
            if not state.verify_token(auth[len(prefix) :]):
                self._send_json(403, {"error": "invalid token"})
                return False
            return True

        def _abandon_request_body(self) -> None:
            """Close after this reply, so leftover body bytes are never parsed as a request.

            Closing with unread bytes resets the connection and can lose the reply, so a
            modest body is read first.
            """
            self.close_connection = True
            length = self.headers.get("Content-Length", "")
            if self.command == "POST" and length.isdigit():
                self.rfile.read(min(int(length), MAX_DISCARDED_BODY_BYTES))

        def _send_json(self, code: int, payload: dict) -> None:
            body = json.dumps(payload).encode("utf-8")
            if code >= 400:
                self._abandon_request_body()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/health":
                self._send_json(200, {"ok": True})
                return
            if parsed.path == "/wait":
                if not self._check_auth():
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                try:
                    since = int(qs.get("since", ["0"])[0])
                    timeout_s = min(
                        max(float(qs.get("timeout", [str(LONG_POLL_TIMEOUT_S)])[0]), 1.0),
                        60.0,
                    )
                except ValueError:
                    self._send_json(400, {"error": "invalid query params"})
                    return
                requester = self.headers.get("X-Device-Id", "")
                seq, payload, digest, sender = state.wait_for_update(
                    since, requester, timeout_s=timeout_s
                )
                peek = payload is not None and "peek" in qs
                if payload is None or peek:
                    self.send_response(204)
                    self.send_header("X-Clip-Seq", str(seq))
                    if peek:
                        self.send_header("X-Clip-Age", str(payload.age_s()))
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", CONTENT_TYPE_BY_KIND[payload.kind])
                self.send_header("Content-Length", str(len(payload.data)))
                self.send_header("X-Clip-Kind", payload.kind)
                self.send_header("X-Clip-Seq", str(seq))
                self.send_header("X-Clip-Hash", digest)
                self.send_header("X-Clip-Sender", sender)
                self.end_headers()
                self.wfile.write(payload.data)
                return
            self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path not in ("/payload", "/image"):
                self._send_json(404, {"error": "not found"})
                return
            if not self._check_auth():
                return
            try:
                length = int(self.headers.get("Content-Length", "-1"))
            except ValueError:
                self._send_json(400, {"error": "invalid content-length"})
                return
            if length <= 0:
                self._send_json(400, {"error": "empty body"})
                return
            if length > state.max_bytes:
                self._send_json(413, {"error": "payload too large"})
                return

            content_type = self.headers.get("Content-Type", "image/png").split(";")[0].strip().lower()
            kind = self.headers.get("X-Clip-Kind") or KIND_BY_CONTENT_TYPE.get(content_type, "")
            if kind not in CONTENT_TYPE_BY_KIND:
                self._send_json(415, {"error": f"unsupported content-type: {content_type}"})
                return

            body = self.rfile.read(length)
            sender = self.headers.get("X-Device-Id", "unknown")
            try:
                seq, digest = state.publish(ClipboardPayload(kind=kind, data=body), sender)
            except ValueError as exc:
                del self.headers["Content-Length"]  # the body is already read
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(
                200,
                {
                    "status": "ok",
                    "kind": kind,
                    "seq": seq,
                    "hash": digest,
                },
            )

    return HubHandler


class HubServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self, address: tuple[str, int], state: HubState, tls_context: Optional[ssl.SSLContext] = None
    ) -> None:
        super().__init__(address, make_hub_handler(state))
        if tls_context is not None:
            # Handshake in the handler thread, so a silent peer cannot block accept().
            self.socket = tls_context.wrap_socket(
                self.socket, server_side=True, do_handshake_on_connect=False
            )

    def handle_error(self, request, client_address) -> None:
        LOG.debug("Connection from %s failed", client_address, exc_info=True)


# ---------------------------------------------------------------------------
# TLS: self-signed hub certificate, pinned by fingerprint on each client
# ---------------------------------------------------------------------------

def find_openssl() -> Optional[str]:
    found = shutil.which("openssl")
    if found or not IS_WINDOWS:
        return found
    git_copy = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git/usr/bin/openssl.exe"
    return str(git_copy) if git_copy.exists() else None


def create_certificate(cert_path: Path, key_path: Path) -> None:
    openssl = find_openssl()
    if openssl is None:
        raise RuntimeError(
            "openssl was not found, and the hub needs it once to create its certificate. "
            "On Windows, installing Git for Windows provides it."
        )
    cert_path.parent.mkdir(parents=True, exist_ok=True)
    write_private_text(key_path, "")  # openssl then writes into a file only we can read
    with tempfile.TemporaryDirectory() as tmp:
        openssl_cfg = Path(tmp) / "req.cnf"
        openssl_cfg.write_text(
            "[req]\ndistinguished_name=dn\nprompt=no\n[dn]\nCN=clipcarry\n", encoding="ascii"
        )
        subprocess.run(
            [
                openssl, "req", "-x509", "-newkey", "rsa:3072", "-sha256", "-nodes",
                "-days", str(CERT_VALID_DAYS), "-config", str(openssl_cfg),
                "-keyout", str(key_path), "-out", str(cert_path),
            ],
            check=True,
            capture_output=True,
            timeout=60,
        )


def certificate_fingerprint(cert_path: Path) -> str:
    return sha256_hex(ssl.PEM_cert_to_DER_cert(cert_path.read_text(encoding="ascii")))


def server_tls_context(cert_path: Path, key_path: Path) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert_path, key_path)
    return context


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS that trusts exactly one certificate, checked before any request is sent."""

    def __init__(self, *args, fingerprint: str, **kwargs) -> None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.check_hostname = False  # identity is the pinned certificate, checked in connect()
        context.verify_mode = ssl.CERT_NONE
        super().__init__(*args, context=context, **kwargs)
        self._fingerprint = fingerprint

    def connect(self) -> None:
        super().connect()
        actual = sha256_hex(self.sock.getpeercert(binary_form=True))
        if not hmac.compare_digest(actual, self._fingerprint):
            self.close()
            raise ssl.SSLError("hub certificate does not match the pinned fingerprint")


class PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, fingerprint: str) -> None:
        super().__init__()
        self._fingerprint = fingerprint

    def https_open(self, req):
        return self.do_open(PinnedHTTPSConnection, req, fingerprint=self._fingerprint)


def build_hub_opener(hub_url: str, fingerprint: str) -> urllib.request.OpenerDirector:
    """Opener for hub requests: never via a proxy, and pinned when the hub uses https."""
    handlers: list[urllib.request.BaseHandler] = [urllib.request.ProxyHandler({})]
    if hub_url.startswith("https://"):
        if not fingerprint:
            raise ValueError("An https hub needs its certificate fingerprint")
        handlers.append(PinnedHTTPSHandler(fingerprint))
    return urllib.request.build_opener(*handlers)


# ---------------------------------------------------------------------------
# Local Sync Controller (used by both Hub host and remote Clients)
# ---------------------------------------------------------------------------

class ClipboardSyncAgent:
    """Watches the local OS clipboard and syncs it with the hub."""

    def __init__(
        self,
        clipboard: ClipboardBackend,
        device_id: str,
        poll_ms: int = DEFAULT_POLL_MS,
        max_bytes: int = DEFAULT_MAX_BYTES,
        inbox_dir: Optional[Path] = None,
        local_hub: Optional[HubState] = None,
        hub_url: Optional[str] = None,
        token: str = "",
        fingerprint: str = "",
        send: tuple[str, ...] = ALL_KINDS,
        receive: tuple[str, ...] = ALL_KINDS,
    ) -> None:
        if local_hub is None and not hub_url:
            raise ValueError("Either local_hub or hub_url must be provided")
        self.clipboard = clipboard
        self.device_id = device_id
        self.poll_s = max(poll_ms / 1000.0, 0.1)
        self.max_bytes = max_bytes
        self.inbox_dir = inbox_dir or default_inbox_dir()
        self.local_hub = local_hub
        self.hub_url = hub_url.rstrip("/") if hub_url else None
        self.token = token
        self.send = send
        self.receive = receive
        self._opener = build_hub_opener(self.hub_url, fingerprint) if self.hub_url else None

        self._stop = threading.Event()
        self._state_lock = threading.Lock()
        self._last_seq = -1
        self._last_hash = ""
        self._last_was_received = False
        self._remote_seq = 0
        self._fresh_since = clock_s()  # older copies were made while we were away
        self._seen = self._fresh_since  # the last time we know we were running

    def _check_lock(self, fresh: bool = False) -> bool:
        """Return whether we are locked, noting any time spent locked or asleep."""
        locked = self.clipboard.is_locked(fresh)
        now = clock_s()
        if locked or now - self._seen > SLEEP_GAP_S:
            self._fresh_since = now
        self._seen = now
        return locked

    def _presence_loop(self) -> None:
        # A thread of its own, so that slow clipboard or network work never looks like sleep.
        while not self._stop.is_set():
            try:
                self._check_lock()
            except Exception as exc:
                LOG.warning("Lock check failed: %s", exc)
            self._stop.wait(self.poll_s)

    def _may_take(self, age_s: float) -> bool:
        """Whether a copy this old was made since we started, unlocked or woke."""
        return not self._check_lock(fresh=True) and age_s <= clock_s() - self._fresh_since

    def _apply_incoming(
        self, payload: ClipboardPayload, seq: int, digest: str, sender: str
    ) -> None:
        if self._check_lock(fresh=True):
            return
        if payload.kind not in self.receive:
            LOG.info("Ignoring incoming %s: this machine does not receive it", payload.kind)
            return
        with self._state_lock:
            if digest == self._last_hash:
                return
            ok = False
            if payload.kind == KIND_TEXT:
                ok = self.clipboard.write_text(payload.data.decode("utf-8"))
            if payload.kind == KIND_IMAGE:
                ok = self.clipboard.write_png(payload.data)
            elif payload.kind == KIND_FILES:
                try:
                    batch_label = f"{seq}_{digest[:10]}"
                    extracted = extract_zip_to_inbox(
                        payload.data,
                        inbox_dir=self.inbox_dir,
                        batch_label=batch_label,
                        max_bytes=self.max_bytes,
                    )
                    ok = self.clipboard.write_files(extracted)
                except Exception as exc:
                    LOG.warning("Failed to extract incoming file bundle: %s", exc)
                    ok = False
            if ok:
                self._last_hash = digest
                self._last_was_received = True
                self._last_seq = self.clipboard.get_sequence_number()
                LOG.info(
                    "Applied incoming %s from=%s size=%d bytes hash=%s",
                    payload.kind,
                    sender,
                    len(payload.data),
                    digest[:12],
                )

    def _push_outgoing(self, payload: ClipboardPayload) -> None:
        if len(payload.data) > self.max_bytes:
            LOG.warning(
                "Skipping local %s: %d bytes > max %d",
                payload.kind,
                len(payload.data),
                self.max_bytes,
            )
            return
        digest = sha256_hex(payload.data)
        with self._state_lock:
            if digest == self._last_hash and self._last_was_received:
                return  # our own write of a received payload, not a new copy
            self._last_hash = digest
            self._last_was_received = False

        if self.local_hub is not None:
            try:
                self.local_hub.publish(payload, self.device_id)
            except Exception as exc:
                LOG.warning("Local hub publish failed: %s", exc)
            return

        assert self.hub_url is not None
        req = urllib.request.Request(
            f"{self.hub_url}/payload",
            data=payload.data,
            method="POST",
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": CONTENT_TYPE_BY_KIND[payload.kind],
                "X-Clip-Kind": payload.kind,
                "X-Device-Id": self.device_id,
            },
        )
        try:
            with self._opener.open(req, timeout=30) as resp:
                LOG.info(
                    "Uploaded local %s size=%d bytes hash=%s (HTTP %d)",
                    payload.kind,
                    len(payload.data),
                    digest[:12],
                    resp.status,
                )
        except Exception as exc:
            LOG.warning("Upload to hub failed, copy again to retry: %s", exc)
            with self._state_lock:
                if self._last_hash == digest:
                    self._last_hash = ""

    def _local_watch_loop(self) -> None:
        with self._state_lock:
            self._last_seq = self.clipboard.get_sequence_number()
        LOG.info(
            "Watching local clipboard (device=%s, initial_seq=%d)",
            self.device_id,
            self._last_seq,
        )

        while not self._stop.is_set():
            try:
                seq = self.clipboard.get_sequence_number()
                with self._state_lock:
                    unchanged = seq == self._last_seq
                if not unchanged:
                    with self._state_lock:
                        self._last_seq = seq
                    pushed = False
                    if self.clipboard.has_syncable_content():
                        payload = self.clipboard.read_payload(self.inbox_dir, self.max_bytes, self.send)
                        if payload is not None:
                            self._push_outgoing(payload)
                            pushed = True
                    if not pushed:
                        with self._state_lock:
                            self._last_hash = ""  # so the last synced copy can arrive again
            except Exception as exc:
                LOG.warning("Local clipboard watcher error: %s", exc)
            self._stop.wait(self.poll_s)

    def _wait_for_hub(self, peek: bool = False) -> http.client.HTTPResponse:
        query = f"since={self._remote_seq}&timeout={LONG_POLL_TIMEOUT_S}" + ("&peek=1" if peek else "")
        req = urllib.request.Request(
            f"{self.hub_url}/wait?{query}",
            method="GET",
            headers={
                "Authorization": f"Bearer {self.token}",
                "X-Device-Id": self.device_id,
            },
        )
        return self._opener.open(req, timeout=LONG_POLL_TIMEOUT_S + 10)

    def _receive(self, resp: http.client.HTTPResponse) -> None:
        seq_hdr = resp.headers.get("X-Clip-Seq")
        if seq_hdr and seq_hdr.isdigit():
            self._remote_seq = int(seq_hdr)
        if resp.status != 200:
            return
        data = resp.read(self.max_bytes + 1)
        if len(data) > self.max_bytes:
            LOG.warning("Skipping incoming payload larger than max_bytes")
            return
        ct = resp.headers.get("Content-Type", "image/png").split(";")[0].strip().lower()
        kind = resp.headers.get("X-Clip-Kind") or KIND_BY_CONTENT_TYPE.get(ct, KIND_IMAGE)
        digest = sha256_hex(data)
        sender = resp.headers.get("X-Clip-Sender") or "hub"
        if is_valid_payload(kind, data):
            self._apply_incoming(
                ClipboardPayload(kind=kind, data=data), self._remote_seq, digest, sender
            )

    def _remote_listen_loop(self) -> None:
        if self.local_hub is not None:
            while not self._stop.is_set():
                seq, payload, digest, sender = self.local_hub.wait_for_update(
                    self._remote_seq, self.device_id, timeout_s=5.0
                )
                self._remote_seq = seq
                if payload is not None and self._may_take(payload.age_s()):
                    self._apply_incoming(payload, seq, digest, sender)
            return

        assert self.hub_url is not None
        backoff_s = 1.0
        while not self._stop.is_set():
            try:
                if self._check_lock():
                    self._stop.wait(self.poll_s)
                    continue
                # Ask what is new first, so a copy we must not take is never downloaded.
                asked = clock_s()
                with self._wait_for_hub(peek=True) as resp:
                    backoff_s = 1.0
                    age = resp.headers.get("X-Clip-Age")
                    take = age is not None and self._may_take(float(age))
                    if age is not None and self._fresh_since > asked:
                        continue  # we were away meanwhile, so the age is out of date; ask again
                    if take:
                        with self._wait_for_hub() as body:
                            self._receive(body)
                    else:  # nothing new, too old to take, or a hub too old to peek
                        self._receive(resp)
            except urllib.error.HTTPError as exc:
                LOG.warning("Hub returned HTTP %d; retrying in %.1fs", exc.code, backoff_s)
                self._stop.wait(backoff_s)
                backoff_s = min(backoff_s * 2.0, 15.0)
            except Exception as exc:
                # A wrong certificate needs the user; an unreachable hub is routine for a laptop.
                reason = getattr(exc, "reason", exc)
                level = logging.WARNING if isinstance(reason, ssl.SSLError) else logging.DEBUG
                LOG.log(level, "Hub connection error (%s); retrying in %.1fs", exc, backoff_s)
                self._stop.wait(backoff_s)
                backoff_s = min(backoff_s * 2.0, 15.0)

    def start(self) -> list[threading.Thread]:
        t_local = threading.Thread(target=self._local_watch_loop, name="local-watch", daemon=True)
        t_remote = threading.Thread(target=self._remote_listen_loop, name="remote-listen", daemon=True)
        t_presence = threading.Thread(target=self._presence_loop, name="presence", daemon=True)
        threads = [t_presence, t_local, t_remote]
        for thread in threads:
            thread.start()
        return threads

    def stop(self) -> None:
        self._stop.set()
        self.clipboard.stop()


# ---------------------------------------------------------------------------
# Config & CLI
# ---------------------------------------------------------------------------

def write_private_text(path: Path, text: str) -> None:
    """Write a file that is never readable by other users, not even briefly."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    if not IS_WINDOWS:
        os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


def save_config(path: Path, cfg: dict) -> None:
    write_private_text(path, json.dumps(cfg, indent=2) + "\n")


def load_config(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def get_local_lan_ips() -> list[str]:
    ips: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            ips.append(s.getsockname()[0])
    except OSError:
        pass
    return ips


def parse_kinds(value: str) -> list[str]:
    kinds = [k.strip() for k in value.split(",") if k.strip()]
    unknown = set(kinds) - set(ALL_KINDS)
    if unknown:
        raise argparse.ArgumentTypeError(
            f"unknown kind {', '.join(sorted(unknown))}; choose from {', '.join(ALL_KINDS)}"
        )
    return kinds


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="LAN clipboard sync (Windows/macOS/Linux)")
    parser.add_argument("--config", type=Path, default=default_config_path(), help="Config JSON path")
    parser.add_argument("--init-hub", action="store_true", help="Create hub config with a new secret token")
    parser.add_argument("--init-client", action="store_true", help="Create client config pointing to hub")
    parser.add_argument("--hub-url", type=str, help="Hub URL for --init-client (e.g. http://192.168.1.10:8765)")
    parser.add_argument("--token", type=str, help="Shared secret token")
    parser.add_argument("--fingerprint", type=str, help="Hub certificate fingerprint for --init-client")
    parser.add_argument("--no-tls", action="store_true", help="With --init-hub: serve unencrypted HTTP")
    for option, verb in (("--send", "sends"), ("--receive", "accepts")):
        parser.add_argument(
            option, type=parse_kinds, default=list(ALL_KINDS), metavar="KINDS",
            help=f"With --init-hub/--init-client: what this machine {verb}, "
            "comma-separated (default: text,image,files)",
        )
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Hub listen port")
    parser.add_argument("--device-id", type=str, default=socket.gethostname(), help="Friendly device ID")
    parser.add_argument("--verbose", "-v", action="store_true", help="Enable debug logging")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    if args.init_hub:
        token = args.token or secrets.token_urlsafe(24)
        cfg = {
            "mode": "hub",
            "host": "0.0.0.0",
            "port": args.port,
            "token": token,
            "device_id": args.device_id,
            "poll_ms": DEFAULT_POLL_MS,
            "max_bytes": DEFAULT_MAX_BYTES,
            "send": args.send,
            "receive": args.receive,
        }
        scheme, pin_args = "http", ""
        if not args.no_tls:
            cert_path = args.config.parent / "hub-cert.pem"
            key_path = args.config.parent / "hub-key.pem"
            try:
                create_certificate(cert_path, key_path)
            except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
                print(f"Could not create the hub certificate: {exc}", file=sys.stderr)
                return 1
            cfg.update(tls_cert=str(cert_path), tls_key=str(key_path))
            scheme, pin_args = "https", f" --fingerprint {certificate_fingerprint(cert_path)}"
        save_config(args.config, cfg)
        lan_ips = get_local_lan_ips()
        host_hint = lan_ips[0] if lan_ips else socket.gethostname()
        print(f"Hub config written to: {args.config}")
        print(f"Shared token:          {token}")
        print("\nRun on each client machine:")
        print(f"  python3 clipcarry.py --init-client --hub-url {scheme}://{host_hint}:{args.port} --token {token}{pin_args}")
        return 0

    if args.init_client:
        if not args.hub_url or not args.token:
            parser.error("--init-client requires both --hub-url and --token")
        if args.hub_url.startswith("https://") and not args.fingerprint:
            parser.error("--init-client with an https hub also requires --fingerprint")
        cfg = {
            "mode": "client",
            "hub_url": args.hub_url.rstrip("/"),
            "token": args.token,
            "fingerprint": args.fingerprint or "",
            "device_id": args.device_id,
            "poll_ms": DEFAULT_POLL_MS,
            "max_bytes": DEFAULT_MAX_BYTES,
            "send": args.send,
            "receive": args.receive,
        }
        save_config(args.config, cfg)
        print(f"Client config written to: {args.config}")
        return 0

    if not args.config.exists():
        print(
            f"Config not found at {args.config}.\n"
            "Run --init-hub on the host machine or --init-client on a client machine first.",
            file=sys.stderr,
        )
        return 1

    cfg = load_config(args.config)
    mode = cfg.get("mode")
    token = cfg.get("token", "")
    device_id = cfg.get("device_id") or socket.gethostname()
    poll_ms = int(cfg.get("poll_ms", DEFAULT_POLL_MS))
    max_bytes = int(cfg.get("max_bytes", DEFAULT_MAX_BYTES))
    kinds = {
        "send": tuple(cfg.get("send", ALL_KINDS)),
        "receive": tuple(cfg.get("receive", ALL_KINDS)),
    }
    inbox_dir = Path(cfg["inbox_dir"]) if cfg.get("inbox_dir") else default_inbox_dir()

    try:
        clipboard = create_clipboard_backend()
    except RuntimeError as exc:
        print(exc, file=sys.stderr)
        return 1
    server: Optional[HubServer] = None
    hub_state: Optional[HubState] = None

    if mode == "hub":
        host = cfg.get("host", "0.0.0.0")
        port = int(cfg.get("port", DEFAULT_PORT))
        hub_state = HubState(token=token, max_bytes=max_bytes)
        tls_context = None
        if cfg.get("tls_cert"):
            tls_context = server_tls_context(Path(cfg["tls_cert"]), Path(cfg["tls_key"]))
        else:
            LOG.warning("Serving unencrypted HTTP; run --init-hub again to switch to TLS")
        server = HubServer((host, port), hub_state, tls_context)
        server_thread = threading.Thread(target=server.serve_forever, name="http-hub", daemon=True)
        server_thread.start()
        LOG.info("clipcarry hub listening on %s:%d (device=%s)", host, port, device_id)
        agent = ClipboardSyncAgent(
            clipboard=clipboard,
            device_id=device_id,
            poll_ms=poll_ms,
            max_bytes=max_bytes,
            inbox_dir=inbox_dir,
            local_hub=hub_state,
            token=token,
            **kinds,
        )
    elif mode == "client":
        hub_url = cfg["hub_url"]
        LOG.info("clipcarry client connecting to %s (device=%s)", hub_url, device_id)
        if not hub_url.startswith("https://"):
            LOG.warning("Unencrypted hub: the token and clipboard are readable on every network you join")
        agent = ClipboardSyncAgent(
            clipboard=clipboard,
            device_id=device_id,
            poll_ms=poll_ms,
            max_bytes=max_bytes,
            inbox_dir=inbox_dir,
            hub_url=hub_url,
            token=token,
            fingerprint=cfg.get("fingerprint", ""),
            **kinds,
        )
    else:
        print(f"Unknown mode in {args.config}: {mode!r}", file=sys.stderr)
        return 1

    agent.start()
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        LOG.info("Shutting down clipcarry...")
    finally:
        agent.stop()
        if hub_state is not None:
            hub_state.close()
        if server is not None:
            server.shutdown()
            server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
