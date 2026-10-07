"""Token-scoped local HTTP sessions for completed backtests."""

from __future__ import annotations

import json
import mimetypes
import os
import secrets
import sys
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from ohlryn.backtest.report_projection import ReportProjection


class ReportSession:
    def __init__(
        self, artifact: Path, *, data_dir: Path | None = None, workspace: Path | None = None
    ):
        self.projection = ReportProjection(Path(artifact), data_dir=data_dir, workspace=workspace)
        self.token = secrets.token_urlsafe(24)
        self.server: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None
        self.lock = threading.Lock()
        self.stopped = threading.Event()

    @property
    def url(self) -> str:
        if self.server is None:
            raise RuntimeError("report session has not started")
        return f"http://127.0.0.1:{self.server.server_port}/{self.token}/"

    def start(self) -> ReportSession:
        if self.server is not None:
            raise RuntimeError("report session already started")
        session = self
        assets = files("ohlryn.backtest").joinpath("report_static")
        if not assets.joinpath("index.html").is_file():
            raise ValueError(
                "Packaged report assets are missing; "
                "build apps/report before opening a source checkout."
            )

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                host = urlsplit(session.url).netloc
                if (
                    self.headers.get("Host") != host
                    or self.headers.get("Origin", f"http://{host}") != f"http://{host}"
                ):
                    self.send_error(HTTPStatus.FORBIDDEN)
                    return
                parsed = urlsplit(self.path)
                prefix = f"/{session.token}/"
                path = unquote(parsed.path)
                if not path.startswith(prefix):
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                relative = path[len(prefix) :]
                if relative.startswith("api/"):
                    route = relative[4:]
                    try:
                        # Protect lazy query caches across concurrent browser requests.
                        with session.lock:
                            result = session.projection.query(route, parse_qs(parsed.query))
                        payload = json.dumps(result, allow_nan=False, ensure_ascii=False).encode(
                            "utf-8"
                        )
                    except KeyError:
                        self.send_error(HTTPStatus.NOT_FOUND)
                        return
                    except (ValueError, OSError) as exc:
                        self._send(
                            HTTPStatus.BAD_REQUEST,
                            json.dumps({"error": str(exc)}).encode(),
                            "application/json",
                        )
                        return
                    self._send(
                        HTTPStatus.OK, payload, "application/json", download=route == "export"
                    )
                    return
                relative = relative or "index.html"
                if any(part in {"", ".", ".."} for part in relative.split("/")) or "\\" in relative:
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                resource = assets.joinpath(*relative.split("/"))
                if not resource.is_file():
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                self._send(
                    HTTPStatus.OK,
                    resource.read_bytes(),
                    mimetypes.guess_type(relative)[0] or "application/octet-stream",
                )

            def _send(
                self,
                status: HTTPStatus,
                payload: bytes,
                content_type: str,
                *,
                download: bool = False,
            ) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                if download:
                    self.send_header(
                        "Content-Disposition", 'attachment; filename="ohlryn-report.json"'
                    )
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    def close(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            if self.thread is not None:
                self.thread.join(timeout=5)
            self.server = None
        if self.projection.legacy_charts is not None:
            self.projection.legacy_charts.close()
        self.stopped.set()

    def __enter__(self) -> ReportSession:
        return self.start()

    def __exit__(self, *args: object) -> None:
        self.close()


def open_report_session(
    artifact: Path,
    *,
    data_dir: Path | None = None,
    workspace: Path | None = None,
    browser_opener=None,
    no_browser: bool = False,
) -> None:  # type: ignore[no-untyped-def]
    """Serve until Ctrl-C; opener failure closes only the viewer, never the run."""
    with ReportSession(artifact, data_dir=data_dir, workspace=workspace) as session:
        print(f"Report URL: {session.url}", flush=True)
        print("Local report session: press Ctrl-C to close.", flush=True)
        headless = sys.platform not in {"darwin", "win32"} and not (
            os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
        )
        if no_browser or headless:
            print("Browser opening skipped; use the local URL above.", flush=True)
        elif not (browser_opener or webbrowser.open)(session.url):
            raise OSError("Browser opener declined the report URL")
        try:
            session.stopped.wait()
        except KeyboardInterrupt:
            pass
