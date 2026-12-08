#!/usr/bin/env python3
"""Local-only web interface for compressor.py.

Run:
    python server.py

The browser is opened automatically at http://127.0.0.1:8000.
"""

import argparse
import json
import os
import secrets
import shutil
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import compressor


HOST = "127.0.0.1"
DEFAULT_PORT = 8000
MAX_UPLOAD_BYTES = 200 * 1024 * 1024  # 200 MB
DOWNLOAD_TTL_SECONDS = 10 * 60
CLEANUP_INTERVAL_SECONDS = 30
COPY_BUFFER = 1024 * 1024
FALLBACK_UPLOAD_NAME = "upload.bin"


class RequestError(Exception):
    """A request error that should be shown to the browser."""

    def __init__(self, message, status=HTTPStatus.BAD_REQUEST):
        super().__init__(message)
        self.status = status


def sanitize_filename(raw_name, fallback=FALLBACK_UPLOAD_NAME):
    """Return a safe download name with no directory or control characters."""
    if not raw_name:
        return fallback

    try:
        decoded = urllib.parse.unquote(raw_name, errors="replace")
    except Exception:
        decoded = raw_name

    # Treat both slash styles as separators, then keep only the final component.
    name = decoded.replace("\\", "/").rsplit("/", 1)[-1]

    safe_characters = []
    for character in name:
        if character in '<>:"/\\|?*' or not character.isprintable():
            safe_characters.append("_")
        else:
            safe_characters.append(character)
    name = "".join(safe_characters).strip().rstrip(" .")

    if not name or name in (".", ".."):
        return fallback

    if len(name) > 180:
        stem, extension = os.path.splitext(name)
        name = stem[: max(1, 180 - len(extension))] + extension

    return name


def _content_disposition(filename):
    """Build an attachment header that also works for non-ASCII names."""
    ascii_name = filename.encode("ascii", "replace").decode("ascii")
    ascii_name = ascii_name.replace('"', "_").replace("\r", "_").replace("\n", "_")
    encoded = urllib.parse.quote(filename, safe="")
    return 'attachment; filename="{}"; filename*=UTF-8\'\'{}'.format(ascii_name, encoded)


def _friendly_compressor_error(error):
    """Hide CLI-specific or temporary-path details from web users."""
    message = str(error)

    if "Unsupported or unrecognized archive format" in message or "Re-run with --algo" in message:
        return (
            "Unsupported or unrecognized archive format. Upload a .gz, .bz2, "
            ".xz, or .zip archive."
        )
    if message.startswith("Could not decompress"):
        return "Could not decompress the archive. It may be corrupt or unsupported."
    if message.startswith("Compression failed"):
        return "Compression failed. The file could not be compressed."
    return message


class DownloadStore:
    """Owns temporary files and removes downloads after use or after a TTL."""

    def __init__(self, ttl_seconds=DOWNLOAD_TTL_SECONDS):
        self.root = Path(tempfile.mkdtemp(prefix="compressor-web-"))
        self.ttl_seconds = ttl_seconds
        self._items = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._sweeper = threading.Thread(
            target=self._sweep_loop,
            name="compressor-download-cleanup",
            daemon=True,
        )
        self._sweeper.start()

    def new_temp_path(self, suffix=""):
        handle, name = tempfile.mkstemp(dir=str(self.root), suffix=suffix)
        os.close(handle)
        return Path(name)

    def add(self, path, download_name):
        token = secrets.token_urlsafe(24)
        with self._lock:
            self._items[token] = (Path(path), download_name, time.time())
        return token

    def get(self, token):
        now = time.time()
        expired = None
        with self._lock:
            entry = self._items.get(token)
            if entry is None:
                return None
            if now - entry[2] > self.ttl_seconds:
                expired = self._items.pop(token, None)
            else:
                return entry
        if expired is not None:
            self._unlink(expired[0])
        return None

    def consume(self, token):
        with self._lock:
            entry = self._items.pop(token, None)
        if entry is not None:
            self._unlink(entry[0])

    def cleanup_expired(self):
        now = time.time()
        expired = []
        with self._lock:
            for token, entry in list(self._items.items()):
                if now - entry[2] > self.ttl_seconds:
                    expired.append(self._items.pop(token))
        for entry in expired:
            self._unlink(entry[0])

    def close(self):
        self._stop.set()
        with self._lock:
            entries = list(self._items.values())
            self._items.clear()
        for entry in entries:
            self._unlink(entry[0])
        shutil.rmtree(str(self.root), ignore_errors=True)

    def _sweep_loop(self):
        while not self._stop.wait(CLEANUP_INTERVAL_SECONDS):
            self.cleanup_expired()

    @staticmethod
    def _unlink(path):
        try:
            path.unlink()
        except OSError:
            pass


class CompressorHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, handler_class, store, index_html, max_upload_size):
        self.store = store
        self.index_html = index_html
        self.max_upload_size = max_upload_size
        super().__init__(server_address, handler_class)


class CompressorRequestHandler(BaseHTTPRequestHandler):
    server_version = "CompressorWeb/1.0"
    protocol_version = "HTTP/1.1"

    # Keep the terminal focused on the startup message instead of access logs.
    def log_message(self, format_string, *args):
        return

    # ------------------------------------------------------------------
    # HTTP methods
    # ------------------------------------------------------------------

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)

        if parsed.path in ("/", "/index.html"):
            self._send_html()
            return

        if parsed.path.startswith("/download/"):
            self._send_download(parsed.path[len("/download/") :])
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found."})

    def do_POST(self):
        parsed = urllib.parse.urlsplit(self.path)

        if parsed.path == "/api/compress":
            self._handle_compress(parsed.query)
            return

        if parsed.path == "/api/decompress":
            self._handle_decompress()
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found."})

    # ------------------------------------------------------------------
    # Response helpers
    # ------------------------------------------------------------------

    def _common_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")

    def _send_bytes(self, status, content_type, body, extra_headers=None):
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self._common_headers()
            for name, value in (extra_headers or []):
                self.send_header(name, value)
            self.end_headers()
            if self.command != "HEAD" and body:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_html(self):
        body = self.server.index_html.encode("utf-8")
        self._send_bytes(
            HTTPStatus.OK,
            "text/html; charset=utf-8",
            body,
            extra_headers=[
                (
                    "Content-Security-Policy",
                    "default-src 'self'; style-src 'unsafe-inline'; "
                    "script-src 'unsafe-inline'; img-src 'self' data:; "
                    "connect-src 'self'; base-uri 'none'; form-action 'self'",
                )
            ],
        )

    def _send_json(self, status, payload, close=False):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        close = close or int(status) >= 400
        if close:
            self.close_connection = True
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self._common_headers()
            if close:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_download(self, token):
        token = urllib.parse.unquote(token)
        entry = self.server.store.get(token)
        if entry is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Download not found or expired."})
            return

        path, download_name, _created = entry
        try:
            download_file = open(path, "rb")
        except OSError:
            self.server.store.consume(token)
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Download not found or expired."})
            return

        try:
            with download_file:
                size = os.fstat(download_file.fileno()).st_size
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(size))
                self.send_header("Content-Disposition", _content_disposition(download_name))
                self._common_headers()
                self.end_headers()
                shutil.copyfileobj(download_file, self.wfile, COPY_BUFFER)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            # The link is intentionally one-shot; the file is also removed by TTL.
            self.server.store.consume(token)

    # ------------------------------------------------------------------
    # Request helpers
    # ------------------------------------------------------------------

    def _uploaded_filename(self, fallback=FALLBACK_UPLOAD_NAME):
        return sanitize_filename(self.headers.get("X-Filename", ""), fallback=fallback)

    def _content_length(self):
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            raise RequestError("Missing Content-Length header.", HTTPStatus.LENGTH_REQUIRED)
        try:
            length = int(raw_length)
        except (TypeError, ValueError):
            raise RequestError("Invalid Content-Length header.")
        if length < 0:
            raise RequestError("Invalid Content-Length header.")
        if length > self.server.max_upload_size:
            raise RequestError(
                "File is too large. The maximum size is 200 MB.",
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            )
        return length

    def _read_body(self, length, destination):
        remaining = length
        try:
            with open(destination, "wb") as output:
                while remaining > 0:
                    chunk = self.rfile.read(min(COPY_BUFFER, remaining))
                    if not chunk:
                        raise RequestError("Upload ended before all bytes were received.")
                    output.write(chunk)
                    remaining -= len(chunk)
        except RequestError:
            raise
        except OSError as exc:
            raise RequestError("Could not save the uploaded file: {}".format(exc)) from exc

    @staticmethod
    def _algorithm_from_query(query):
        parameters = urllib.parse.parse_qs(query)
        values = parameters.get("algo")
        return (values[0] if values else "gzip").lower()

    # ------------------------------------------------------------------
    # API handlers
    # ------------------------------------------------------------------

    def _handle_compress(self, query):
        upload_path = None
        output_path = None
        started = time.perf_counter()

        try:
            algorithm = self._algorithm_from_query(query)
            filename = self._uploaded_filename()
            length = self._content_length()
            if length == 0:
                raise RequestError("The uploaded file is empty. Nothing to compress.")

            upload_path = self.server.store.new_temp_path(".upload")
            self._read_body(length, upload_path)

            if algorithm not in compressor.ALGORITHMS:
                raise RequestError(
                    "Unsupported compression algorithm. Choose gzip, bz2, lzma, or zip."
                )

            output_path = self.server.store.new_temp_path(".archive")
            original_size = upload_path.stat().st_size
            expected_digest = compressor._compress_stream(
                upload_path,
                output_path,
                algorithm,
                original_size,
                filename,
                show_progress=False,
            )
            compressor._verify_archive(output_path, algorithm, expected_digest)

            compressed_size = output_path.stat().st_size
            saved_percent = compressor._savings_percent(original_size, compressed_size)
            download_name = sanitize_filename(
                filename + compressor.OUTPUT_EXTENSIONS[algorithm]
            )
            token = self.server.store.add(output_path, download_name)
            output_path = None  # Ownership transferred to the download store.

            warning = None
            if saved_percent < compressor.LOW_SAVINGS_THRESHOLD:
                warning = (
                    "Warning: this file seems to be already compressed. "
                    "Saved only {:.1f}%.".format(saved_percent)
                )

            self._send_json(
                HTTPStatus.OK,
                {
                    "original_size": original_size,
                    "compressed_size": compressed_size,
                    "saved_percent": saved_percent,
                    "elapsed_seconds": time.perf_counter() - started,
                    "algorithm": algorithm,
                    "download_url": "/download/{}".format(token),
                    "download_name": download_name,
                    "warning": warning,
                },
            )

        except RequestError as exc:
            self._send_json(exc.status, {"error": str(exc)})
        except compressor.CompressorError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": _friendly_compressor_error(exc)})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            traceback.print_exc()
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": "The server could not compress this file. Please try again."},
            )
        finally:
            if upload_path is not None:
                DownloadStore._unlink(upload_path)
            if output_path is not None:
                DownloadStore._unlink(output_path)

    def _handle_decompress(self):
        archive_path = None
        payload_path = None
        started = time.perf_counter()

        try:
            filename = self._uploaded_filename(fallback="archive.bin")
            length = self._content_length()
            if length == 0:
                raise RequestError("The uploaded archive is empty.")

            archive_path = self.server.store.new_temp_path(".upload")
            self._read_body(length, archive_path)

            algorithm = compressor._detect_algorithm(archive_path)
            payload_path = self.server.store.new_temp_path(".restored")
            compressor._decompress_stream(
                archive_path,
                payload_path,
                algorithm,
                show_progress=False,
            )

            if compressor._looks_like_tar(payload_path):
                raise compressor.CompressorError(
                    "Folder/tar archives are not supported in the web interface. "
                    "Use the command-line tool for folders."
                )

            restored_size = payload_path.stat().st_size
            default_target = compressor._default_decompress_target(
                Path(filename),
                False,
            )
            download_name = sanitize_filename(
                default_target.name,
                fallback="restored.bin",
            )
            token = self.server.store.add(payload_path, download_name)
            payload_path = None  # Ownership transferred to the download store.

            self._send_json(
                HTTPStatus.OK,
                {
                    "archive_size": archive_path.stat().st_size,
                    "restored_size": restored_size,
                    "elapsed_seconds": time.perf_counter() - started,
                    "algorithm": algorithm,
                    "download_url": "/download/{}".format(token),
                    "download_name": download_name,
                },
            )

        except RequestError as exc:
            self._send_json(exc.status, {"error": str(exc)})
        except compressor.CompressorError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": _friendly_compressor_error(exc)})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            traceback.print_exc()
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": "The server could not decompress this file. Please try again."},
            )
        finally:
            if archive_path is not None:
                DownloadStore._unlink(archive_path)
            if payload_path is not None:
                DownloadStore._unlink(payload_path)


def create_server(port=DEFAULT_PORT, max_upload_size=MAX_UPLOAD_BYTES):
    """Create the local HTTP server. Passing port=0 chooses a free port."""
    index_path = Path(__file__).with_name("index.html")
    try:
        index_html = index_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeError("Could not read index.html: {}".format(exc)) from exc

    store = DownloadStore()
    try:
        server = CompressorHTTPServer(
            (HOST, port),
            CompressorRequestHandler,
            store,
            index_html,
            max_upload_size,
        )
    except Exception:
        store.close()
        raise
    return server


def _build_parser():
    parser = argparse.ArgumentParser(
        description="Run the local-only web interface for compressor.py.",
        epilog=(
            "examples:\n"
            "  python server.py\n"
            "  python server.py --port 8080\n"
            "  python server.py --no-browser"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help="local port to listen on (default: 8000)",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="do not open the browser automatically",
    )
    return parser


def main(argv=None):
    args = _build_parser().parse_args(argv)

    try:
        server = create_server(port=args.port)
    except OSError as exc:
        print("Error: Could not start the local server: {}".format(exc), file=sys.stderr)
        return 1
    except RuntimeError as exc:
        print("Error: {}".format(exc), file=sys.stderr)
        return 1

    actual_port = server.server_address[1]
    url = "http://{}:{}/".format(HOST, actual_port)
    print("Compressor web interface: {}".format(url))
    print("Local only. Press Ctrl+C to stop.")

    if not args.no_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass

    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
        server.store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
