"""Real PTY/ANSI-screen regressions for narrow panes, resize and cleanup."""

import codecs
import copy
import fcntl
import os
import pty
import select
import signal
import struct
import subprocess
import sys
import termios
import time
from pathlib import Path

import pyte
import pytest
from wcwidth import wcswidth


class Terminal(pyte.HistoryScreen):
    """pyte's VT screen plus xterm's 1049 alternate-buffer save/restore.

    pyte models cursor, wrapping, Unicode and history, but doesn't implement
    alternate buffers. Only that xterm buffer switch is supplied here.
    """

    saved = None

    def set_mode(self, *modes, **kwargs):
        if kwargs.get("private") and 1049 in modes:
            self.saved = copy.deepcopy((self.buffer, self.cursor, self.history))
            self.reset()
        super().set_mode(*modes, **kwargs)

    def reset_mode(self, *modes, **kwargs):
        if kwargs.get("private") and 1049 in modes and self.saved is not None:
            self.buffer, self.cursor, self.history = self.saved
            self.saved = None
        super().reset_mode(*modes, **kwargs)


@pytest.mark.parametrize("width", [32, 48, 60, 80, 120])
@pytest.mark.parametrize("cancel", [False, True])
def test_real_tty_cleans_slots_and_restores_screen(width, cancel, tmp_path):
    _exercise(width, cancel, tmp_path)


def test_real_tty_resize_ignores_stale_columns_and_cleans_old_rows(tmp_path):
    _exercise(80, False, tmp_path, resize=True)


def _exercise(width, cancel, root, resize=False):
    master, slave = pty.openpty()
    terminal = Terminal(width, 24, history=1000)
    stream = pyte.Stream(terminal)
    decoder = codecs.getincrementaldecoder("utf-8")()
    captured = ""

    def size(columns):
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, columns, 0, 0))
        terminal.resize(columns=columns)

    size(width)
    repository = Path(__file__).parents[1]
    env = os.environ | {
        "TERM": "xterm-256color",
        "COLUMNS": "999",
        "LINES": "999",
        "PYTHONPATH": str(repository),
        "OHLRYN_ROOT": str(root / "cache"),
    }
    process = subprocess.Popen(
        [sys.executable, str(repository / "tests" / "_download_terminal_probe.py"), str(root)],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        cwd=root,
        env=env,
        start_new_session=True,
    )

    def drain():
        nonlocal captured
        if select.select([master], [], [], 0.05)[0]:
            data = os.read(master, 65536)
            text = decoder.decode(data)
            captured += text
            stream.feed(text)

    def until(predicate):
        deadline = time.monotonic() + 8
        while not predicate():
            assert time.monotonic() < deadline, captured[-3000:]
            assert process.poll() is None, captured[-3000:]
            drain()

    def check_active(count):
        rows = [line for line in terminal.display if line.strip()]
        assert len(rows) == count + (2 if count == 2 else 1), rows
        assert rows[0].startswith("download"), rows
        assert all(wcswidth(line) <= terminal.columns for line in rows)
        assert all("1h" in line for line in rows if "network" in line)
        assert terminal.saved is not None

    def frame_ready(count):
        # A PTY read can end halfway through overwriting a wide character.
        # Inspect complete screen refreshes rather than partial ANSI writes.
        frame = captured.rsplit("\x1b[H", 1)[-1].split("\r\n")
        if len(frame) != 24 or wcswidth(frame[-1]) != terminal.columns:
            return False
        return sum("network" in line for line in terminal.display) == count

    try:
        until(lambda: frame_ready(3))
        check_active(3)
        if resize:
            for columns in (48, 120):
                before = len(captured)
                size(columns)
                os.kill(process.pid, signal.SIGWINCH)
                # A full refresh paints the new actual pane, not COLUMNS=999.
                until(
                    lambda before=before, columns=columns: (
                        "\x1b[Hdownload" in captured[before:]
                        and wcswidth(captured[before:].rsplit("\x1b[H", 1)[-1].split("\r\n", 1)[0])
                        == columns
                        and frame_ready(3)
                    )
                )
                check_active(3)
        (root / "release-FIRST").touch()
        until(lambda: frame_ready(2) and "download 1/3" in terminal.display[0])
        check_active(2)
        if cancel:
            os.kill(process.pid, signal.SIGINT)
        else:
            (root / "release-SECOND").touch()
            (root / "release-BAD").touch()
        deadline = time.monotonic() + 5
        while process.poll() is None:
            assert time.monotonic() < deadline, captured[-3000:]
            drain()
        for _ in range(4):
            drain()
        assert process.returncode == (130 if cancel else 1), captured
        assert captured.count("download summary:") == 1, captured
        assert terminal.saved is None
        assert (25 << 5) in terminal.mode, "cursor must be restored"
        visible = "\n".join(terminal.display)
        history = "\n".join(
            "".join(cell.data for cell in row.values()) for row in terminal.history.top
        )
        # Final result/path lines may wrap; no transient network/slot rows remain
        # either in the restored main screen or its scrollback.
        assert "network" not in visible + history
        assert "original-screen-marker" in visible + history
        assert "fixture refusal" in captured if not cancel else "cancelled=2" in captured
    finally:
        (root / "tty-capture.txt").write_text(captured, encoding="utf-8")
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)
        os.close(master)
        os.close(slave)
