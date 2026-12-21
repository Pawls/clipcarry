#!/usr/bin/env python3
"""Unit and integration tests for clipimg.py (images + files)."""

from __future__ import annotations

import base64
import hashlib
import io
import os
import platform
import subprocess
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.error
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

import clipimg

PNG_1X1_RED = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
PNG_1X1_BLUE = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPj/HwADBwIAMCbHYQAAAABJRU5ErkJggg=="
)


class FakeClipboard(clipimg.ClipboardBackend):
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seq = 1
        self._png: Optional[bytes] = None
        self._files: Optional[list[Path]] = None
        self.image_write_count = 0
        self.file_write_count = 0

    def simulate_user_copy_image(self, png_bytes: Optional[bytes]) -> None:
        with self._lock:
            self._png = png_bytes
            self._files = None
            self._seq += 1

    def simulate_user_copy_files(self, paths: list[Path]) -> None:
        with self._lock:
            self._files = list(paths)
            self._png = None
            self._seq += 1

    def get_sequence_number(self) -> int:
        with self._lock:
            return self._seq

    def has_syncable_content(self) -> bool:
        with self._lock:
            return self._files is not None or self._png is not None

    def read_payload(self, inbox_dir: Path, max_bytes: int) -> Optional[clipimg.ClipboardPayload]:
        with self._lock:
            files = list(self._files) if self._files is not None else None
            png = self._png
        if files is not None:
            if clipimg._paths_inside_dir(files, inbox_dir):
                return None
            zip_bytes = clipimg.pack_files_to_zip(files, max_bytes=max_bytes)
            return clipimg.ClipboardPayload(kind=clipimg.KIND_FILES, data=zip_bytes) if zip_bytes else None
        if png is not None:
            return clipimg.ClipboardPayload(kind=clipimg.KIND_IMAGE, data=png)
        return None

    def write_png(self, png_bytes: bytes) -> bool:
        with self._lock:
            self._png = png_bytes
            self._files = None
            self._seq += 1
            self.image_write_count += 1
            return True

    def write_files(self, paths: list[Path]) -> bool:
        with self._lock:
            self._files = list(paths)
            self._png = None
            self._seq += 1
            self.file_write_count += 1
            return True

    @property
    def current_png(self) -> Optional[bytes]:
        with self._lock:
            return self._png

    @property
    def current_files(self) -> Optional[list[Path]]:
        with self._lock:
            return list(self._files) if self._files is not None else None


class TestFilePackingAndExtraction(unittest.TestCase):
    def test_pack_and_extract_files_and_folders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_file = root / "Main.kt"
            src_file.write_text("fun main() = println(\"hi\")\n", encoding="utf-8")
            src_dir = root / "pkg"
            (src_dir / "nested").mkdir(parents=True)
            (src_dir / "nested" / "Helper.kt").write_text("object Helper\n", encoding="utf-8")
            (src_dir / "empty_dir").mkdir()

            z1 = clipimg.pack_files_to_zip([src_file, src_dir], max_bytes=1024 * 1024)
            z2 = clipimg.pack_files_to_zip([src_file, src_dir], max_bytes=1024 * 1024)
            self.assertIsNotNone(z1)
            self.assertEqual(z1, z2)  # Deterministic hashing

            inbox = root / "inbox"
            extracted = clipimg.extract_zip_to_inbox(z1, inbox, batch_label="1_abc", max_bytes=1024 * 1024)
            names = sorted(p.name for p in extracted)
            self.assertEqual(names, ["Main.kt", "pkg"])

            out_main = next(p for p in extracted if p.name == "Main.kt")
            out_pkg = next(p for p in extracted if p.name == "pkg")
            self.assertEqual(out_main.read_text(encoding="utf-8"), "fun main() = println(\"hi\")\n")
            self.assertEqual((out_pkg / "nested" / "Helper.kt").read_text(encoding="utf-8"), "object Helper\n")
            self.assertTrue((out_pkg / "empty_dir").is_dir())

    def test_rejects_oversized_pack_and_zip_slip_and_zip_bomb(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            big = root / "big.bin"
            big.write_bytes(b"A" * 2048)
            self.assertIsNone(clipimg.pack_files_to_zip([big], max_bytes=1024))

            # Zip-slip attempt
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("../escape.txt", "nope")
            with self.assertRaises(ValueError):
                clipimg.extract_zip_to_inbox(buf.getvalue(), root / "inbox", "bad", max_bytes=1024 * 1024)

            # Zip-bomb (compressed tiny, expands past max_bytes)
            buf2 = io.BytesIO()
            with zipfile.ZipFile(buf2, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("bomb.txt", b"0" * 50000)
            with self.assertRaises(ValueError):
                clipimg.extract_zip_to_inbox(buf2.getvalue(), root / "inbox", "bomb", max_bytes=4096)

    def test_inbox_pruning_keeps_latest_batches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sample = root / "a.txt"
            sample.write_text("x", encoding="utf-8")
            z = clipimg.pack_files_to_zip([sample])
            assert z is not None
            inbox = root / "inbox"
            for i in range(5):
                clipimg.extract_zip_to_inbox(z, inbox, batch_label=f"batch_{i}", keep_batches=2)
                time.sleep(0.02)
            remaining = [d.name for d in inbox.iterdir() if d.is_dir()]
            self.assertEqual(len(remaining), 2)
            self.assertIn("batch_4", remaining)


class TestClipImgHubAndSync(unittest.TestCase):
    def setUp(self) -> None:
        self.token = "test-secret-token-123"
        self.hub_state = clipimg.HubState(token=self.token, max_bytes=64 * 1024)
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), clipimg.make_hub_handler(self.hub_state)
        )
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()

    def tearDown(self) -> None:
        self.hub_state.close()
        self.server.shutdown()
        self.server.server_close()

    def test_health_and_auth_guards(self) -> None:
        with urllib.request.urlopen(f"{self.base_url}/health", timeout=5) as resp:
            self.assertEqual(resp.status, 200)

        req = urllib.request.Request(f"{self.base_url}/payload", data=PNG_1X1_RED, method="POST")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 401)
        ctx.exception.close()

        req = urllib.request.Request(
            f"{self.base_url}/payload",
            data=PNG_1X1_RED,
            method="POST",
            headers={"Authorization": "Bearer wrong-token"},
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx2:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx2.exception.code, 403)
        ctx2.exception.close()

    def test_rejects_invalid_and_oversized_payloads(self) -> None:
        req = urllib.request.Request(
            f"{self.base_url}/payload",
            data=b"not a png",
            method="POST",
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "image/png"},
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 400)
        ctx.exception.close()

        oversized = clipimg.PNG_MAGIC + (b"\x00" * (70 * 1024))
        req2 = urllib.request.Request(
            f"{self.base_url}/payload",
            data=oversized,
            method="POST",
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "image/png"},
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx2:
            urllib.request.urlopen(req2, timeout=5)
        self.assertEqual(ctx2.exception.code, 413)
        ctx2.exception.close()

    def test_three_device_image_and_file_sync_without_echo_loops(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cb_hub = FakeClipboard()
            cb_win2 = FakeClipboard()
            cb_mac = FakeClipboard()

            agent_hub = clipimg.ClipboardSyncAgent(
                clipboard=cb_hub,
                device_id="win-desktop",
                poll_ms=50,
                inbox_dir=root / "inbox_hub",
                local_hub=self.hub_state,
                token=self.token,
            )
            agent_win2 = clipimg.ClipboardSyncAgent(
                clipboard=cb_win2,
                device_id="win-laptop",
                poll_ms=50,
                inbox_dir=root / "inbox_win2",
                hub_url=self.base_url,
                token=self.token,
            )
            agent_mac = clipimg.ClipboardSyncAgent(
                clipboard=cb_mac,
                device_id="macbook",
                poll_ms=50,
                inbox_dir=root / "inbox_mac",
                hub_url=self.base_url,
                token=self.token,
            )

            agent_hub.start()
            agent_win2.start()
            agent_mac.start()
            try:
                time.sleep(0.15)

                # 1) Mac copies RED image -> both Windows machines receive it; Mac does not echo
                cb_mac.simulate_user_copy_image(PNG_1X1_RED)
                self._wait_until(
                    lambda: cb_hub.current_png == PNG_1X1_RED and cb_win2.current_png == PNG_1X1_RED
                )
                time.sleep(0.2)
                self.assertEqual(cb_hub.image_write_count, 1)
                self.assertEqual(cb_win2.image_write_count, 1)
                self.assertEqual(cb_mac.image_write_count, 0)

                # 2) Windows desktop copies a code file -> Mac and Windows laptop receive extracted file
                src_code = root / "Sample.kt"
                src_code.write_text("class Sample\n", encoding="utf-8")
                cb_hub.simulate_user_copy_files([src_code])
                self._wait_until(
                    lambda: cb_mac.current_files is not None and cb_win2.current_files is not None
                )
                time.sleep(0.2)
                self.assertEqual(cb_mac.file_write_count, 1)
                self.assertEqual(cb_win2.file_write_count, 1)
                self.assertEqual(cb_hub.file_write_count, 0)

                mac_file = cb_mac.current_files[0]
                self.assertEqual(mac_file.name, "Sample.kt")
                self.assertEqual(mac_file.read_text(encoding="utf-8"), "class Sample\n")

                # 3) Plain text copy (None) does not clobber remote clipboards
                cb_mac.simulate_user_copy_image(None)
                time.sleep(0.2)
                self.assertEqual(cb_win2.file_write_count, 1)
            finally:
                agent_hub.stop()
                agent_win2.stop()
                agent_mac.stop()

    def _wait_until(self, predicate, timeout_s: float = 3.0) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.05)
        self.fail("Timed out waiting for clipboard sync")


class TestHostileOrRestartedHub(unittest.TestCase):
    """What a client does when the hub misbehaves, restarts or is unreachable."""

    def _agent(self, clipboard: FakeClipboard, inbox: Path, hub_url: str) -> clipimg.ClipboardSyncAgent:
        return clipimg.ClipboardSyncAgent(
            clipboard=clipboard, device_id="client", inbox_dir=inbox, hub_url=hub_url, token="t"
        )

    def test_batch_label_cannot_delete_or_write_outside_inbox(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            inbox = home / ".clipimg" / "inbox"
            inbox.mkdir(parents=True)
            precious = home / "precious.txt"
            precious.write_text("keep me", encoding="utf-8")
            sample = Path(tmp) / "a.txt"
            sample.write_text("x", encoding="utf-8")
            bundle = clipimg.pack_files_to_zip([sample])
            with self.assertRaises(ValueError):
                clipimg.extract_zip_to_inbox(bundle, inbox, batch_label="5_/../../../")
            self.assertTrue(precious.exists())

    def test_hub_supplied_hash_is_not_trusted(self) -> None:
        sent_hash = "/../../../"

        class LyingHub(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(PNG_1X1_RED)))
                self.send_header("X-Clip-Seq", "1")
                self.send_header("X-Clip-Hash", sent_hash)
                self.end_headers()
                self.wfile.write(PNG_1X1_RED)

        server = ThreadingHTTPServer(("127.0.0.1", 0), LyingHub)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with tempfile.TemporaryDirectory() as tmp:
            agent = self._agent(FakeClipboard(), Path(tmp), f"http://127.0.0.1:{server.server_address[1]}")
            seen: list[str] = []

            def record(payload, seq, digest, sender) -> None:
                seen.append(digest)
                agent._stop.set()

            with unittest.mock.patch.object(agent, "_apply_incoming", record):
                agent._remote_listen_loop()
        server.shutdown()
        server.server_close()
        self.assertEqual(seen, [hashlib.sha256(PNG_1X1_RED).hexdigest()])

    def test_client_ahead_of_a_restarted_hub_still_gets_the_next_copy(self) -> None:
        restarted = clipimg.HubState(token="t")
        restarted.publish(clipimg.ClipboardPayload(clipimg.KIND_IMAGE, PNG_1X1_RED), "desktop")
        seq, payload, _, _ = restarted.wait_for_update(57, "client", timeout_s=0.1)
        self.assertEqual(seq, 1)
        self.assertIsNotNone(payload)

    def test_copying_again_after_a_failed_upload_retries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            agent = self._agent(FakeClipboard(), Path(tmp), "http://127.0.0.1:1")
            attempts: list[str] = []

            def refuse(*args, **kwargs):
                attempts.append("upload")
                raise urllib.error.URLError("refused")

            payload = clipimg.ClipboardPayload(clipimg.KIND_IMAGE, PNG_1X1_RED)
            with unittest.mock.patch("urllib.request.OpenerDirector.open", refuse):
                agent._push_outgoing(payload)
                agent._push_outgoing(payload)
            self.assertEqual(len(attempts), 2)

    def test_token_is_never_sent_through_a_configured_proxy(self) -> None:
        reached_proxy: list[str] = []

        class Proxy(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def do_POST(self) -> None:
                reached_proxy.append(self.headers.get("Authorization", ""))
                self.send_error(502)

        proxy = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
        proxy.daemon_threads = True
        threading.Thread(target=proxy.serve_forever, daemon=True).start()
        env = {"http_proxy": f"http://127.0.0.1:{proxy.server_address[1]}", "no_proxy": ""}
        fresh_opener = unittest.mock.patch.object(urllib.request, "_opener", None)
        with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.dict(os.environ, env), fresh_opener:
            agent = self._agent(FakeClipboard(), Path(tmp), "http://127.0.0.1:1")
            agent._push_outgoing(clipimg.ClipboardPayload(clipimg.KIND_IMAGE, PNG_1X1_RED))
        proxy.shutdown()
        proxy.server_close()
        self.assertEqual(reached_proxy, [])

    def test_non_ascii_token_is_rejected_not_crashed_on(self) -> None:
        self.assertFalse(clipimg.HubState(token="t").verify_token("caf\u00e9"))

    def test_archive_names_with_control_characters_are_rejected(self) -> None:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("a\n/etc/passwd", "x")
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(ValueError):
            clipimg.extract_zip_to_inbox(buf.getvalue(), Path(tmp), "1_a")


@unittest.skipUnless(platform.system() == "Windows", "Windows-only backend checks")
class TestWindowsBackend(unittest.TestCase):
    def test_win32_sequence_and_format_checks_work(self) -> None:
        backend = clipimg.WindowsClipboard()
        seq = backend.get_sequence_number()
        self.assertIsInstance(seq, int)
        self.assertGreaterEqual(seq, 0)
        self.assertIsInstance(backend.has_files(), bool)
        self.assertIsInstance(backend.has_image(), bool)

    def test_powershell_image_and_filedrop_objects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            png_path = Path(tmp) / "sample.png"
            png_path.write_bytes(PNG_1X1_RED)
            check_ps = (
                "Add-Type -AssemblyName System.Windows.Forms;"
                "Add-Type -AssemblyName System.Drawing;"
                f"$bytes = [System.IO.File]::ReadAllBytes('{png_path}');"
                "$ms1 = New-Object System.IO.MemoryStream(,$bytes);"
                "$ms2 = New-Object System.IO.MemoryStream(,$bytes);"
                "$bmp = New-Object System.Drawing.Bitmap($ms2);"
                "$obj = New-Object System.Windows.Forms.DataObject;"
                "$obj.SetData('PNG', $false, $ms1);"
                "$obj.SetData([System.Windows.Forms.DataFormats]::Bitmap, $true, $bmp);"
                "if (-not $obj.GetDataPresent('PNG')) { exit 10 };"
                "if (-not $obj.GetDataPresent([System.Windows.Forms.DataFormats]::Bitmap)) { exit 11 };"
                "$sc = New-Object System.Collections.Specialized.StringCollection;"
                f"[void]$sc.Add('{png_path}');"
                "if ($sc.Count -ne 1) { exit 12 };"
                "$bmp.Dispose(); $ms2.Dispose(); $ms1.Dispose(); exit 0"
            )
            res = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-STA",
                    "-Command",
                    check_ps,
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)


if __name__ == "__main__":
    unittest.main()
