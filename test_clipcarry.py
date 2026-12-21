#!/usr/bin/env python3
"""Unit and integration tests for clipcarry.py (images + files)."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import os
import platform
import socket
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

import clipcarry

PNG_1X1_RED = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
PNG_1X1_BLUE = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPj/HwADBwIAMCbHYQAAAABJRU5ErkJggg=="
)


class FakeClipboard(clipcarry.ClipboardBackend):
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seq = 1
        self._png: Optional[bytes] = None
        self._text: Optional[str] = None
        self._files: Optional[list[Path]] = None
        self.image_write_count = 0
        self.file_write_count = 0
        self.locked = False

    def is_locked(self, fresh: bool = False) -> bool:
        return self.locked

    def simulate_user_copy_image(self, png_bytes: Optional[bytes]) -> None:
        with self._lock:
            self._png = png_bytes
            self._files = None
            self._text = None
            self._seq += 1

    def simulate_user_copy_files(self, paths: list[Path]) -> None:
        with self._lock:
            self._files = list(paths)
            self._png = None
            self._text = None
            self._seq += 1

    def get_sequence_number(self) -> int:
        with self._lock:
            return self._seq

    def simulate_user_copy_text(self, text: str) -> None:
        self.write_text(text)

    def has_syncable_content(self) -> bool:
        return self.read_content() is not None

    def read_content(self):
        with self._lock:
            if self._files is not None:
                return clipcarry.KIND_FILES, list(self._files)
            if self._text is not None:
                return clipcarry.KIND_TEXT, self._text.encode()
            if self._png is not None:
                return clipcarry.KIND_IMAGE, self._png
            return None

    def write_text(self, text: str) -> bool:
        with self._lock:
            self._text, self._png, self._files = text, None, None
            self._seq += 1
            return True

    @property
    def current_text(self) -> Optional[str]:
        with self._lock:
            return self._text

    def write_png(self, png_bytes: bytes) -> bool:
        with self._lock:
            self._png = png_bytes
            self._files = None
            self._text = None
            self._seq += 1
            self.image_write_count += 1
            return True

    def write_files(self, paths: list[Path]) -> bool:
        with self._lock:
            self._files = list(paths)
            self._png = None
            self._text = None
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


def wait_until(case: unittest.TestCase, predicate, timeout_s: float = 3.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not predicate():
        case.assertLess(time.monotonic(), deadline, "timed out")
        time.sleep(0.02)


@contextlib.contextmanager
def adjustable_clock():
    """Yield a list whose one item is added to the sync clock, as time asleep would be."""
    real, offset = clipcarry.clock_s, [0.0]
    with unittest.mock.patch.object(clipcarry, "clock_s", lambda: real() + offset[0]):
        yield offset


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

            z1 = clipcarry.pack_files_to_zip([src_file, src_dir], max_bytes=1024 * 1024)
            z2 = clipcarry.pack_files_to_zip([src_file, src_dir], max_bytes=1024 * 1024)
            self.assertIsNotNone(z1)
            self.assertEqual(z1, z2)  # Deterministic hashing

            inbox = root / "inbox"
            extracted = clipcarry.extract_zip_to_inbox(z1, inbox, batch_label="1_abc", max_bytes=1024 * 1024)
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
            self.assertIsNone(clipcarry.pack_files_to_zip([big], max_bytes=1024))

            # Zip-slip attempt
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("../escape.txt", "nope")
            with self.assertRaises(ValueError):
                clipcarry.extract_zip_to_inbox(buf.getvalue(), root / "inbox", "bad", max_bytes=1024 * 1024)

            # Zip-bomb (compressed tiny, expands past max_bytes)
            buf2 = io.BytesIO()
            with zipfile.ZipFile(buf2, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("bomb.txt", b"0" * 50000)
            with self.assertRaises(ValueError):
                clipcarry.extract_zip_to_inbox(buf2.getvalue(), root / "inbox", "bomb", max_bytes=4096)

    def test_mac_style_accents_are_composed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            decomposed = Path(tmp) / "caf\u0065\u0301.txt"
            decomposed.write_text("x", encoding="utf-8")
            with zipfile.ZipFile(io.BytesIO(clipcarry.pack_files_to_zip([decomposed]))) as zf:
                self.assertEqual(zf.namelist(), ["caf\u00e9.txt"])

    def test_inbox_pruning_keeps_latest_batches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sample = root / "a.txt"
            sample.write_text("x", encoding="utf-8")
            z = clipcarry.pack_files_to_zip([sample])
            assert z is not None
            inbox = root / "inbox"
            for i in range(5):
                clipcarry.extract_zip_to_inbox(z, inbox, batch_label=f"batch_{i}", keep_batches=2)
                time.sleep(0.02)
            remaining = [d.name for d in inbox.iterdir() if d.is_dir()]
            self.assertEqual(len(remaining), 2)
            self.assertIn("batch_4", remaining)


class TestClipCarryHubAndSync(unittest.TestCase):
    def setUp(self) -> None:
        self.token = "test-secret-token-123"
        self.hub_state = clipcarry.HubState(token=self.token, max_bytes=64 * 1024)
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), clipcarry.make_hub_handler(self.hub_state)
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

        oversized = clipcarry.PNG_MAGIC + (b"\x00" * (70 * 1024))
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

            agent_hub = clipcarry.ClipboardSyncAgent(
                clipboard=cb_hub,
                device_id="win-desktop",
                poll_ms=50,
                inbox_dir=root / "inbox_hub",
                local_hub=self.hub_state,
                token=self.token,
            )
            agent_win2 = clipcarry.ClipboardSyncAgent(
                clipboard=cb_win2,
                device_id="win-laptop",
                poll_ms=50,
                inbox_dir=root / "inbox_win2",
                hub_url=self.base_url,
                token=self.token,
            )
            agent_mac = clipcarry.ClipboardSyncAgent(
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
                wait_until(self, 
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
                wait_until(self, 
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


class TestTextAndKindFilters(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.hub = clipcarry.HubState(token="t")
        self.addCleanup(self.hub.close)

    def _start(self, name: str, **options) -> FakeClipboard:
        clipboard = FakeClipboard()
        agent = clipcarry.ClipboardSyncAgent(
            clipboard=clipboard, device_id=name, poll_ms=100,
            inbox_dir=self.root / name, local_hub=self.hub, **options,
        )
        agent.start()
        self.addCleanup(agent.stop)
        time.sleep(0.05)
        return clipboard

    def test_text_syncs_with_line_endings_made_uniform(self) -> None:
        home, work = self._start("home"), self._start("work")
        home.simulate_user_copy_text("caf\u00e9\r\nline 2")
        wait_until(self, lambda: work.current_text == "caf\u00e9\nline 2")

    def test_copying_the_same_text_again_replaces_an_unsynced_copy_elsewhere(self) -> None:
        home, work = self._start("home"), self._start("work")
        home.simulate_user_copy_text("wanted")
        wait_until(self, lambda: work.current_text == "wanted")
        work.simulate_user_copy_image(None)  # e.g. a password the backend refuses to read
        time.sleep(0.3)
        home.simulate_user_copy_text("wanted")
        wait_until(self, lambda: work.current_text == "wanted")

    def test_received_text_is_not_sent_back(self) -> None:
        home, work = self._start("home"), self._start("work")
        home.simulate_user_copy_text("x")
        wait_until(self, lambda: work.current_text == "x")
        work.simulate_user_copy_text("x")
        time.sleep(0.3)
        self.assertEqual(self.hub.wait_for_update(0, "", timeout_s=0.1)[0], 1)

    def test_a_machine_that_does_not_send_files_never_opens_them(self) -> None:
        home, work = self._start("home"), self._start("work", send=("text", "image"))
        secret = self.root / "work.txt"
        secret.write_text("internal", encoding="utf-8")
        with unittest.mock.patch.object(clipcarry, "pack_files_to_zip") as pack:
            work.simulate_user_copy_files([secret])
            time.sleep(0.3)
            pack.assert_not_called()
        work.simulate_user_copy_text("still syncs")
        wait_until(self, lambda: home.current_text == "still syncs")
        self.assertEqual(home.file_write_count, 0)

    def test_a_machine_can_refuse_to_receive_a_kind(self) -> None:
        home, work = self._start("home"), self._start("work", receive=("text",))
        home.simulate_user_copy_image(PNG_1X1_RED)
        time.sleep(0.3)
        home.simulate_user_copy_text("after")
        wait_until(self, lambda: work.current_text == "after")
        self.assertEqual(work.image_write_count, 0)

    def test_init_records_the_kinds_and_rejects_unknown_ones(self) -> None:
        cfg = self.root / "config.json"
        args = ["--config", str(cfg), "--init-client", "--hub-url", "http://h:1", "--token", "t"]
        with contextlib.redirect_stdout(io.StringIO()):
            clipcarry.main([*args, "--send", "text,image"])
        saved = json.loads(cfg.read_text(encoding="utf-8"))
        self.assertEqual(saved["send"], ["text", "image"])
        self.assertEqual(saved["receive"], ["text", "image", "files"])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            clipcarry.main([*args, "--send", "txt"])

    def test_text_wins_over_a_rendered_image_but_not_when_it_is_the_image_url(self) -> None:
        def choose(text: str):
            return clipcarry.choose_text_or_image(text, lambda: PNG_1X1_RED)

        self.assertEqual(choose("a\tb"), ("text", b"a\tb"))
        self.assertEqual(choose("https://x.test/cat.png"), ("image", PNG_1X1_RED))
        self.assertEqual(clipcarry.choose_text_or_image("https://x.test/", lambda: None)[0], "text")

    def test_linux_password_manager_copies_are_not_read(self) -> None:
        backend = clipcarry.LinuxClipboard.__new__(clipcarry.LinuxClipboard)
        backend._formats = lambda: ["UTF8_STRING", "x-kde-passwordManagerHint"]
        backend._get = lambda mime: b"hunter2"
        self.assertIsNone(backend.read_content())


class TestLockedMachines(unittest.TestCase):
    """A locked machine asks the hub for nothing, and never gets what it missed."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.hub = clipcarry.HubState(token="t")
        self.server = clipcarry.HubServer(("127.0.0.1", 0), self.hub)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.hub.close)

    def _start(self, clipboard: FakeClipboard, **options) -> None:
        options = options or {"hub_url": self.url, "token": "t"}
        agent = clipcarry.ClipboardSyncAgent(
            clipboard=clipboard, device_id="work", poll_ms=100, inbox_dir=self.root, **options
        )
        agent.start()
        self.addCleanup(agent.stop)
        time.sleep(0.2)

    def _copy_at_home(self, text: str) -> None:
        self.hub.publish(clipcarry.ClipboardPayload(clipcarry.KIND_TEXT, text.encode()), "home")

    def _wait(self, query: str):
        request = urllib.request.Request(
            f"{self.url}/wait?{query}", headers={"Authorization": "Bearer t"}
        )
        with urllib.request.urlopen(request, timeout=5) as resp:
            return resp.status, resp.headers, resp.read()

    def test_hub_can_announce_a_copy_without_sending_it(self) -> None:
        self._copy_at_home("secret")
        status, headers, body = self._wait("since=0&peek=1")
        self.assertEqual((status, body, headers["X-Clip-Seq"]), (204, b"", "1"))
        self.assertGreaterEqual(float(headers["X-Clip-Age"]), 0)

    def test_copy_announced_to_a_poll_already_waiting_is_not_downloaded(self) -> None:
        work = FakeClipboard()
        with unittest.mock.patch.object(
            self.hub, "wait_for_update", wraps=self.hub.wait_for_update
        ) as waits:
            self._start(work)
            work.locked = True
            self._copy_at_home("secret")
            time.sleep(0.5)
        waits.assert_called_once()
        self.assertIsNone(work.current_text)

    def test_unlocking_does_not_deliver_what_was_copied_while_locked(self) -> None:
        for name, options in (("client", {}), ("hub host", {"local_hub": self.hub})):
            with self.subTest(name):
                work = FakeClipboard()
                work.locked = True
                self._start(work, **options)
                self._copy_at_home(f"missed by {name}")
                time.sleep(0.3)
                work.locked = False
                time.sleep(0.5)
                self.assertIsNone(work.current_text)
                self._copy_at_home(f"new for {name}")
                wait_until(self, lambda: work.current_text == f"new for {name}")

    def test_starting_does_not_deliver_an_earlier_copy(self) -> None:
        self._copy_at_home("from last night")
        time.sleep(0.1)
        work = FakeClipboard()
        self._start(work)
        time.sleep(0.3)
        self.assertIsNone(work.current_text)

    def test_setting_the_system_clock_back_does_not_block_copies(self) -> None:
        work = FakeClipboard()
        self._start(work)
        an_hour_ago = time.time() - 3600
        with unittest.mock.patch("time.time", lambda: an_hour_ago):
            self._copy_at_home("after the correction")
            wait_until(self, lambda: work.current_text == "after the correction")

    def test_sleep_during_a_slow_clipboard_read_is_noticed(self) -> None:
        reading, release = threading.Event(), threading.Event()

        class SlowClipboard(FakeClipboard):
            def read_payload(self, *args, **kwargs):
                reading.set()
                release.wait(5)
                return None

        work = SlowClipboard()
        with adjustable_clock() as slept:
            agent = clipcarry.ClipboardSyncAgent(
                clipboard=work, device_id="work", poll_ms=100,
                inbox_dir=self.root, local_hub=self.hub,
            )
            agent.start()
            self.addCleanup(agent.stop)
            self.addCleanup(release.set)
            time.sleep(0.2)
            work.simulate_user_copy_text("a big file")
            self.assertTrue(reading.wait(3))
            slept[0] = 3600
            time.sleep(0.3)
            self.assertFalse(agent._may_take(age_s=60))

    def test_reply_that_sat_through_a_sleep_is_asked_for_again(self) -> None:
        queries: list[str] = []
        with adjustable_clock() as slept:

            class Hub(BaseHTTPRequestHandler):
                def log_message(self, *args) -> None:
                    pass

                def do_GET(self) -> None:
                    queries.append(self.path)
                    if len(queries) == 1:
                        slept[0] = 3600  # the reply was written before the client woke
                    elif len(queries) > 2:
                        agent._stop.set()
                    self.send_response(204)
                    self.send_header("X-Clip-Seq", "1")
                    self.send_header("X-Clip-Age", "0" if len(queries) == 1 else "3000")
                    self.end_headers()

            server = ThreadingHTTPServer(("127.0.0.1", 0), Hub)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            agent = clipcarry.ClipboardSyncAgent(
                clipboard=FakeClipboard(), device_id="work", inbox_dir=self.root,
                hub_url=f"http://127.0.0.1:{server.server_address[1]}", token="t",
            )
            agent._remote_listen_loop()
        self.assertEqual(["since=0&" in q and "peek=1" in q for q in queries[:2]], [True, True])

    def test_this_machine_reports_whether_it_is_locked(self) -> None:
        if not os.environ.get("CLIPCARRY_TEST_REAL_CLIPBOARD") and platform.system() == "Linux":
            self.skipTest("needs a desktop session")
        clipboard = clipcarry.create_clipboard_backend()
        self.addCleanup(clipboard.stop)
        self.assertIs(clipboard.is_locked(), False)


class TestLogindLock(unittest.TestCase):
    def setUp(self) -> None:
        self.hint, self.broken, self.sessions = "no", False, {"7"}
        for patcher in (
            unittest.mock.patch("shutil.which", return_value="loginctl"),
            unittest.mock.patch("subprocess.run", self._loginctl),
            unittest.mock.patch("os.getuid", return_value=1000, create=True),
            unittest.mock.patch.dict(os.environ, XDG_SESSION_ID="ended"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.lock = clipcarry.LogindLock()

    def _loginctl(self, command, **kwargs):
        if self.broken:
            raise subprocess.TimeoutExpired(command, 5)
        if command[1] == "show-user":
            answer = "7"
        elif command[2] in self.sessions:
            answer = self.hint
        else:
            raise subprocess.CalledProcessError(1, command)
        return subprocess.CompletedProcess(command, 0, stdout=answer + "\n")

    def test_an_ended_session_in_the_environment_is_not_used(self) -> None:
        self.hint = "yes"
        self.assertTrue(self.lock.is_locked())

    def test_a_failed_check_keeps_the_last_answer(self) -> None:
        self.hint = "yes"
        self.assertTrue(self.lock.is_locked())
        self.broken = True
        self.assertTrue(self.lock.is_locked(fresh=True))

    def test_unlocking_is_seen_at_once_and_locking_when_asked(self) -> None:
        self.assertFalse(self.lock.is_locked())
        self.hint = "yes"
        self.assertTrue(self.lock.is_locked(fresh=True))
        self.hint = "no"
        self.assertFalse(self.lock.is_locked())


class TestHostileOrRestartedHub(unittest.TestCase):
    """What a client does when the hub misbehaves, restarts or is unreachable."""

    def _agent(self, clipboard: FakeClipboard, inbox: Path, hub_url: str) -> clipcarry.ClipboardSyncAgent:
        return clipcarry.ClipboardSyncAgent(
            clipboard=clipboard, device_id="client", inbox_dir=inbox, hub_url=hub_url, token="t"
        )

    def test_batch_label_cannot_delete_or_write_outside_inbox(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            inbox = home / ".clipcarry" / "inbox"
            inbox.mkdir(parents=True)
            precious = home / "precious.txt"
            precious.write_text("keep me", encoding="utf-8")
            sample = Path(tmp) / "a.txt"
            sample.write_text("x", encoding="utf-8")
            bundle = clipcarry.pack_files_to_zip([sample])
            with self.assertRaises(ValueError):
                clipcarry.extract_zip_to_inbox(bundle, inbox, batch_label="5_/../../../")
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
        restarted = clipcarry.HubState(token="t")
        restarted.publish(clipcarry.ClipboardPayload(clipcarry.KIND_IMAGE, PNG_1X1_RED), "desktop")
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

            payload = clipcarry.ClipboardPayload(clipcarry.KIND_IMAGE, PNG_1X1_RED)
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
            agent._push_outgoing(clipcarry.ClipboardPayload(clipcarry.KIND_IMAGE, PNG_1X1_RED))
        proxy.shutdown()
        proxy.server_close()
        self.assertEqual(reached_proxy, [])

    def test_non_ascii_token_is_rejected_not_crashed_on(self) -> None:
        self.assertFalse(clipcarry.HubState(token="t").verify_token("caf\u00e9"))

    def test_archive_names_with_control_characters_are_rejected(self) -> None:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("a\n/etc/passwd", "x")
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(ValueError):
            clipcarry.extract_zip_to_inbox(buf.getvalue(), Path(tmp), "1_a")


@unittest.skipUnless(clipcarry.find_openssl(), "needs openssl to create a certificate")
class TestPinnedTls(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls._tmp.name)
        cls.cert, cls.key = cls.dir / "hub-cert.pem", cls.dir / "hub-key.pem"
        clipcarry.create_certificate(cls.cert, cls.key)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def setUp(self) -> None:
        self.hub = clipcarry.HubState(token="t")
        context = clipcarry.server_tls_context(self.cert, self.key)
        self.server = clipcarry.HubServer(("127.0.0.1", 0), self.hub, context)
        self.url = f"https://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.hub.close()
        self.server.shutdown()
        self.server.server_close()

    def _push(self, fingerprint: str) -> None:
        agent = clipcarry.ClipboardSyncAgent(
            clipboard=FakeClipboard(), device_id="c", inbox_dir=self.dir / "inbox",
            hub_url=self.url, token="t", fingerprint=fingerprint,
        )
        agent._push_outgoing(clipcarry.ClipboardPayload(clipcarry.KIND_IMAGE, PNG_1X1_RED))

    def test_matching_fingerprint_syncs(self) -> None:
        self._push(clipcarry.certificate_fingerprint(self.cert))
        self.assertEqual(self.hub.wait_for_update(0, "other", timeout_s=0.1)[1].data, PNG_1X1_RED)

    def test_other_certificate_is_refused_before_the_token_is_sent(self) -> None:
        with unittest.mock.patch.object(self.hub, "verify_token") as verify:
            self._push("0" * 64)
        verify.assert_not_called()

    def test_https_without_fingerprint_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            self._push("")

    def test_silent_connection_does_not_block_other_clients(self) -> None:
        with socket.create_connection(self.server.server_address):
            self._push(clipcarry.certificate_fingerprint(self.cert))
        self.assertEqual(self.hub.wait_for_update(0, "other", timeout_s=0.1)[0], 1)

    @unittest.skipIf(platform.system() == "Windows", "POSIX permissions")
    def test_private_key_is_readable_only_by_its_owner(self) -> None:
        self.assertEqual(self.key.stat().st_mode & 0o777, 0o600)

    def test_printed_client_command_matches_the_hub(self) -> None:
        hub_cfg, client_cfg = self.dir / "h" / "config.json", self.dir / "c" / "config.json"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(clipcarry.main(["--config", str(hub_cfg), "--init-hub"]), 0)
            command = next(line for line in out.getvalue().splitlines() if "--init-client" in line)
            self.assertEqual(clipcarry.main(["--config", str(client_cfg), *command.split()[2:]]), 0)
        hub = json.loads(hub_cfg.read_text(encoding="utf-8"))
        client = json.loads(client_cfg.read_text(encoding="utf-8"))
        self.assertEqual(client["token"], hub["token"])
        self.assertTrue(client["hub_url"].startswith("https://"))
        self.assertEqual(client["fingerprint"], clipcarry.certificate_fingerprint(Path(hub["tls_cert"])))


class TestFileUris(unittest.TestCase):
    def test_parses_both_linux_file_clipboard_formats(self) -> None:
        expected = [Path("/home/u/a b.txt"), Path("/home/u/caf\u00e9.png")]
        uris = "file:///home/u/a%20b.txt", "file://localhost/home/u/caf%C3%A9.png"
        self.assertEqual(clipcarry.parse_file_uris("\r\n".join(uris) + "\r\n"), expected)
        self.assertEqual(clipcarry.parse_file_uris("copy\n" + "\n".join(uris)), expected)

    def test_ignores_web_links_and_remote_hosts(self) -> None:
        self.assertEqual(clipcarry.parse_file_uris("https://x.test/a.png\nfile://nas/share/a.png\n#c"), [])


@unittest.skipUnless(
    os.environ.get("CLIPCARRY_TEST_REAL_CLIPBOARD"), "overwrites the clipboard; opt in with an env var"
)
class TestRealClipboard(unittest.TestCase):
    """Round trips through this machine's own clipboard."""

    def setUp(self) -> None:
        self.backend = clipcarry.create_clipboard_backend()
        self.addCleanup(self.backend.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def _wait_for_change(self, since: int) -> None:
        deadline = time.monotonic() + 3
        while self.backend.get_sequence_number() == since:
            self.assertLess(time.monotonic(), deadline, "clipboard change was not noticed")
            time.sleep(0.02)

    def test_image_round_trip_is_noticed_every_time(self) -> None:
        for png in (PNG_1X1_RED, PNG_1X1_BLUE):
            before = self.backend.get_sequence_number()
            self.assertTrue(self.backend.write_png(png))
            self._wait_for_change(before)
            payload = self.backend.read_payload(self.root / "inbox", 1024)
            self.assertEqual(payload, clipcarry.ClipboardPayload(clipcarry.KIND_IMAGE, png))

    def test_file_round_trip_in_each_desktop_format(self) -> None:
        source = self.root / "a b \u00e9.txt"
        source.write_text("hello", encoding="utf-8")
        for desktop in ("ubuntu:GNOME", "KDE"):
            with self.subTest(desktop), unittest.mock.patch.dict(os.environ, XDG_CURRENT_DESKTOP=desktop):
                self.assertTrue(self.backend.write_files([source]))
                payload = self.backend.read_payload(self.root / "inbox", 1024)
                with zipfile.ZipFile(io.BytesIO(payload.data)) as zf:
                    self.assertEqual({n: zf.read(n) for n in zf.namelist()}, {source.name: b"hello"})

    def test_text_round_trip(self) -> None:
        for text in ("caf\u00e9 \U0001f600\nline 2\n", " ", "https://x.test/"):
            before = self.backend.get_sequence_number()
            self.assertTrue(self.backend.write_text(text))
            self._wait_for_change(before)
            payload = self.backend.read_payload(self.root / "inbox", 1024)
            self.assertEqual(payload, clipcarry.ClipboardPayload(clipcarry.KIND_TEXT, text.encode()))

    @unittest.skipIf(platform.system() == "Linux", "covered without a clipboard above")
    def test_copies_marked_private_are_not_read(self) -> None:
        if platform.system() == "Windows":
            command = ["powershell.exe", "-NoProfile", "-STA", "-Command", (
                "Add-Type -AssemblyName System.Windows.Forms;"
                "$d = New-Object System.Windows.Forms.DataObject; $d.SetText('hunter2');"
                "$zero = New-Object System.IO.MemoryStream(,[byte[]](0,0,0,0));"
                "$d.SetData('CanIncludeInClipboardHistory', $false, $zero);"
                "[System.Windows.Forms.Clipboard]::SetDataObject($d, $true)"
            )]
        else:
            command = ["osascript", "-l", "JavaScript", "-e", (
                "ObjC.import('AppKit'); var pb = $.NSPasteboard.generalPasteboard; pb.clearContents;"
                "pb.setStringForType($('hunter2'), $.NSPasteboardTypeString);"
                "pb.setStringForType($(''), $('org.nspasteboard.ConcealedType'));"
            )]
        subprocess.run(command, check=True, capture_output=True, timeout=30)
        self.assertIsNone(self.backend.read_payload(self.root / "inbox", 1024))

    def test_files_received_into_the_inbox_are_not_sent_back(self) -> None:
        received = self.root / "a.txt"
        received.write_text("x", encoding="utf-8")
        self.assertTrue(self.backend.write_files([received]))
        self.assertIsNone(self.backend.read_payload(self.root, 1024))


@unittest.skipUnless(platform.system() == "Windows", "Windows-only backend checks")
class TestWindowsBackend(unittest.TestCase):
    def test_win32_sequence_and_format_checks_work(self) -> None:
        backend = clipcarry.WindowsClipboard()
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
