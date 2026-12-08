#!/usr/bin/env python3
"""HTTP console and local process supervisor for the radio video link."""
import argparse
from collections import defaultdict, deque
from contextlib import suppress
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from subprocess import run, TimeoutExpired
from tempfile import TemporaryDirectory, NamedTemporaryFile
import signal
from threading import Condition, Lock, Thread
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4

from pipeline import CODEC_FIELDS, FILE_FORMATS, Pipeline

ROOT = Path(__file__).resolve().parent.parent
GROUPS = ("system", "tx", "rx", "radio", "packets", "errors")
MAX_UPLOAD = 128 * 1024 * 1024
MEDIA_TYPE = "multipart/x-mixed-replace; boundary=frame"
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
}


class Journal:
    def __init__(self):
        self.changed = Condition()
        self.instance = uuid4().hex
        self.sequence = 0
        self.groups = defaultdict(lambda: deque(maxlen=250))

    def publish(self, event):
        with self.changed:
            self.sequence += 1
            event.setdefault("id", f"{self.instance}:{self.sequence}")
            self.groups[event["type"]].append((self.sequence, event))
            self.changed.notify_all()

    def log(self, group, line, level="info"):
        self.publish({"type": group, "line": line, "level": level,
                      "time": datetime.now().strftime("%H:%M:%S")})

    def snapshot(self):
        with self.changed:
            return {key: [event for _, event in entries] for key, entries in self.groups.items()}

    def stream(self, write, last_id):
        with self.changed:
            instance, _, sequence = last_id.partition(":")
            cursor = int(sequence) if instance == self.instance and sequence.isdecimal() else self.sequence
            cursor = min(cursor, self.sequence)
        while True:
            with self.changed:
                self.changed.wait_for(lambda: self.sequence > cursor, timeout=10)
                entries = sorted((index, event) for group in self.groups.values()
                                 for index, event in group if index > cursor)
                cursor = self.sequence
            if not entries:
                write(b": keepalive\n\n")
            for index, event in entries:
                data = json.dumps(event, ensure_ascii=False)
                write(f"id: {self.instance}:{index}\ndata: {data}\n\n".encode())


class RadioServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, args):
        super().__init__((args.bind, args.port), Handler)
        self.mode = args.mode
        self.peer = args.tx_peer
        self.peer_state = {"running": False}
        self.peer_lock = Lock()
        self.upload_lock = Lock()
        self.file_id = None
        self.storage = None
        if self.mode == "tx":
            cache = Path.home() / ".cache" / "phys-radio"
            cache.mkdir(parents=True, exist_ok=True)
            self.storage = TemporaryDirectory(dir=cache)
        self.journal = Journal()
        self.pipeline = Pipeline(args.mode, args.radio, args.camera, args.test_pattern, self.journal.log)
        self.journal.log("system", f"Сервер radio-{args.mode} запущен")
        if self.peer:
            Thread(target=self._poll_peer, daemon=True).start()

    def remote(self, path, body=None, timeout=3):
        data = None if body is None else json.dumps(body).encode()
        request = Request(self.peer + path, data=data, headers={"Content-Type": "application/json"})
        return urlopen(request, timeout=timeout)

    def _poll_peer(self):
        seen = deque(maxlen=2000)
        connected = False
        while True:
            try:
                # Serialize status updates with remote start/stop.
                with self.peer_lock, self.remote("/api/status") as response:
                    self.peer_state = json.load(response)["tx"]
                if not connected:
                    self.journal.log("system", "Передатчик доступен")
                connected = True
                with self.remote("/api/logs") as response:
                    for group, events in json.load(response).items():
                        for event in events:
                            if event["id"] in seen:
                                continue
                            seen.append(event["id"])
                            event["type"] = "tx" if group == "system" else group
                            if group in ("radio", "packets", "errors"):
                                event["line"] = "TX · " + event["line"]
                            self.journal.publish(event)
            except (OSError, ValueError, KeyError):
                with self.peer_lock:
                    self.peer_state = {"running": False}
                if connected:
                    self.journal.log("system", "Связь с передатчиком потеряна", "warn")
                connected = False
            sleep(1)


def bounded_int(value, name, minimum, maximum, step=1):
    if type(value) is not int or not minimum <= value <= maximum or (value - minimum) % step:
        raise ValueError(f"{name}: допустимы значения от {minimum} до {maximum}, шаг {step}")
    return value


def validate_codec(video):
    if not isinstance(video, dict):
        raise ValueError("Укажите параметры H.264")
    for key, minimum, maximum, step in (
        ("width", 16, 1920, 2), ("height", 16, 1080, 2),
        ("fps", 1, 30, 1), ("bitrateKbps", 1, 2000, 1), ("gop", 1, 300, 1),
    ):
        bounded_int(video.get(key), key, minimum, maximum, step)
    if video["profile"] not in ("baseline", "main", "high"):
        raise ValueError("Недопустимый профиль H.264")
    if video["preset"] not in ("ultrafast", "superfast", "veryfast", "faster", "fast", "medium"):
        raise ValueError("Недопустимый пресет x264")
    return {key: video[key] for key in CODEC_FIELDS}


def validate_start(payload):
    channel = bounded_int(payload.get("channel"), "Радиоканал", 1, 82)
    if payload["mode"] == "rx":
        return channel, None
    video = payload.get("video")
    if not isinstance(video, dict) or video.get("codec") != "h264":
        raise ValueError("Для передачи требуются параметры видео H.264")
    video = {"gop": video.get("fps"), "profile": "baseline", "preset": "ultrafast", **video}
    validate_codec(video)
    if video.get("source", "camera") not in ("camera", "file"):
        raise ValueError("Неизвестный источник видео")
    if video.get("source") == "file" and not isinstance(video.get("fileId"), str):
        raise ValueError("Выберите видеофайл")
    bounded_int(video.get("startMs", 0), "Позиция видео (мс)", 0, 2147483647)
    bounded_int(video.get("queueFrames", 2), "Очередь TX", 1, 8)
    for option in ("loop", "mirror"):
        if type(video.get(option, False)) is not bool:
            raise ValueError("Недопустимый параметр " + option)
    return channel, video


class Handler(BaseHTTPRequestHandler):
    def write(self, data):
        self.wfile.write(data)
        self.wfile.flush()

    def reply(self, body, content_type, status=200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.write(body)

    def json_reply(self, value, status=200):
        self.reply(json.dumps(value, ensure_ascii=False).encode(), "application/json; charset=utf-8", status)

    def begin_stream(self, content_type):
        self.connection.settimeout(8)
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def do_GET(self):
        path = urlsplit(self.path).path
        app = self.server
        with suppress(BrokenPipeError, ConnectionResetError, TimeoutError):
            if path in ASSETS:
                name, content_type = ASSETS[path]
                self.reply((ROOT / "frontend" / name).read_bytes(), content_type)
            elif path == "/api/status":
                states = {app.mode: app.pipeline.status()}
                if app.peer:
                    states["tx"] = app.peer_state
                self.json_reply(states)
            elif path == "/api/logs":
                self.json_reply(app.journal.snapshot())
            elif path == "/api/events":
                self.begin_stream("text/event-stream; charset=utf-8")
                app.journal.stream(self.write, self.headers.get("Last-Event-ID", ""))
            elif path == f"/media/{app.mode}" and app.pipeline.status().get("url"):
                self.begin_stream(MEDIA_TYPE)
                app.pipeline.stream(self.write)
            elif path == "/media/tx" and app.peer:
                self._preview_proxy()
            else:
                self.json_reply({"error": "Ресурс недоступен"}, 404)

    def _preview_proxy(self):
        try:
            response = self.server.remote("/media/tx", timeout=5)
        except (URLError, OSError):
            self.json_reply({"error": "Предпросмотр передатчика недоступен"}, 502)
            return
        with response:
            self.begin_stream(MEDIA_TYPE)
            while chunk := response.read1(65536):
                self.write(chunk)

    def _upload(self):
        app = self.server
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 < size <= MAX_UPLOAD:
            raise ValueError("Выберите видеофайл размером до 128 МиБ")
        self.connection.settimeout(60)

        def chunks():
            remaining = size
            while remaining:
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    raise ValueError("Загрузка прервана")
                remaining -= len(chunk)
                yield chunk

        if app.peer:
            request = Request(app.peer + "/api/video-file", data=chunks(),
                              headers={"Content-Length": str(size), "Content-Type": "application/octet-stream"})
            with urlopen(request, timeout=90) as response:
                return json.load(response)
        if app.mode != "tx":
            raise ValueError("Передатчик не настроен")
        if not app.upload_lock.acquire(blocking=False):
            raise ValueError("Идёт другая загрузка. Повторите после её завершения.")
        try:
            if app.pipeline.status()["running"]:
                raise ValueError("Сначала остановите передачу")
            with NamedTemporaryFile(dir=app.storage.name) as upload:
                for chunk in chunks():
                    upload.write(chunk)
                upload.flush()
                try:
                    probe = run(["ffprobe", "-v", "error", "-protocol_whitelist", "file",
                                 "-format_whitelist", FILE_FORMATS, "-select_streams", "V:0",
                                 "-show_entries", "stream=codec_type", "-of", "csv=p=0", upload.name],
                                capture_output=True, timeout=12)
                except TimeoutExpired:
                    raise ValueError("Не удалось прочитать видеофайл за 12 секунд")
                if probe.returncode or b"video" not in probe.stdout.splitlines():
                    raise ValueError("Выберите MP4, MOV, WebM, MKV, AVI или TS с видеодорожкой")
                # Keep the previous selection usable until validation succeeds.
                target = Path(app.storage.name)
                link = target / "validated"
                link.hardlink_to(upload.name)
                link.replace(target / "video")
            app.file_id = uuid4().hex
            app.journal.log("tx", f"Видеофайл загружен · {size:,} байт")
            return {"fileId": app.file_id}
        finally:
            app.upload_lock.release()

    def do_POST(self):
        app = self.server
        path = urlsplit(self.path).path
        if path not in ("/api/start", "/api/stop", "/api/video-file", "/api/codec"):
            self.json_reply({"error": "Неизвестная команда"}, 404)
            return
        origin = self.headers.get("Origin")
        if origin and urlsplit(origin).netloc != self.headers.get("Host"):
            self.json_reply({"error": "Запрос с другого сайта"}, 403)
            return
        try:
            if path == "/api/video-file":
                self.json_reply(self._upload())
                return
            if self.headers.get_content_type() != "application/json":
                raise ValueError("Ожидается JSON")
            count = int(self.headers.get("Content-Length", "0"))
            if not 0 < count <= 4096:
                raise ValueError("Недопустимый размер запроса")
            payload = json.loads(self.rfile.read(count))
            if not isinstance(payload, dict) or payload.get("mode") not in ("tx", "rx"):
                raise ValueError("Выберите передачу или приём")
            start = path == "/api/start"
            apply_codec = path == "/api/codec"
            if start:
                channel, video = validate_start(payload)
            elif apply_codec:
                if payload["mode"] != "tx":
                    raise ValueError("Настройки кодека применяются на передатчике")
                changes = validate_codec(payload.get("video"))
            if payload["mode"] == app.mode:
                if start:
                    with app.upload_lock:
                        file_path = None
                        if video and video.get("source") == "file":
                            if app.file_id != video["fileId"]:
                                raise ValueError("Выбранный файл устарел. Загрузите его ещё раз.")
                            file_path = Path(app.storage.name) / "video"
                        result = app.pipeline.start(channel, video, file_path)
                elif apply_codec:
                    result = app.pipeline.apply_codec(changes)
                else:
                    result = app.pipeline.stop()
            elif app.peer and payload["mode"] == "tx":
                with app.peer_lock, app.remote(path, payload, timeout=7) as response:
                    result = app.peer_state = json.load(response)
            else:
                raise ValueError("Плата для выбранного режима не настроена")
        except HTTPError as error:
            with error:
                self.reply(error.read(4096), "application/json; charset=utf-8", error.code)
        except (ValueError, UnicodeError) as error:
            self.json_reply({"error": str(error)}, 400)
        except OSError as error:
            app.journal.log("errors", str(error), "error")
            self.json_reply({"error": str(error)}, 502)
        else:
            self.json_reply(result)


def shutdown(_signal, _frame):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", required=True, choices=("tx", "rx"))
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--camera", default="/dev/video0")
    parser.add_argument("--radio", default=str(ROOT / "radio-link"))
    parser.add_argument("--tx-peer", help="URL передатчика, например http://radio-tx.local:8080")
    parser.add_argument("--test-pattern", action="store_true", help="Тестовое изображение вместо USB-камеры")
    args = parser.parse_args()
    if args.tx_peer:
        peer = urlsplit(args.tx_peer)
        if args.mode != "rx" or peer.scheme != "http" or not peer.hostname or peer.path not in ("", "/") or peer.query or peer.fragment:
            parser.error("--tx-peer задаётся только на RX и должен быть HTTP-адресом TX")
        args.tx_peer = args.tx_peer.rstrip("/")
    signal.signal(signal.SIGTERM, shutdown)
    with RadioServer(args) as server:
        print(f"radio-{args.mode}: http://{args.bind}:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.pipeline.stop()


if __name__ == "__main__":
    main()
