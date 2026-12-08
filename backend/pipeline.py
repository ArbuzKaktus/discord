"""Local FFmpeg and RF24 processes for one Raspberry Pi."""
from io import BytesIO
import os
import re
import struct
import zlib
from collections import deque
from contextlib import suppress
from subprocess import DEVNULL, PIPE, Popen, TimeoutExpired, check_output, SubprocessError
from threading import Condition, Lock, Thread
from time import monotonic, time_ns

import av


# x264 emits one access unit delimiter before each picture (Annex B).
AUD = re.compile(rb"\x00\x00(?:\x00)?\x01\x09")
IDR = re.compile(rb"\x00\x00\x01[\x05\x25\x45\x65]")
FILE_FORMATS = "mov,matroska,webm,avi,mpegts"
MAX_FRAME = 1024 * 1024


# framecrc supplies packet lengths before tee writes the corresponding Annex B bytes.
# This releases a picture immediately, including the final picture in a file.
def encoded_frames(source, lengths):
    for line in lengths:
        if line.startswith(b"#"):
            continue
        fields = line.split(b",", 5)
        size = int(fields[4])
        if not 0 < size <= MAX_FRAME:
            raise ValueError("Недопустимый размер кадра H.264")
        frame = source.read(size)
        if len(frame) != size or not AUD.match(frame):
            raise ValueError("Неполный кадр от кодера H.264")
        yield int(fields[2]), frame


FRAME_HEADER = struct.Struct(">IIBQQ")
CODEC_FIELDS = ("width", "height", "fps", "bitrateKbps", "gop", "profile", "preset")


def process_stop(process):
    with suppress(ProcessLookupError):
        process.terminate()
    try:
        process.wait(timeout=0.6)
    except TimeoutExpired:
        with suppress(ProcessLookupError):
            process.kill()
        process.wait()


class RadioQueue:
    def __init__(self, limit):
        self.limit = limit
        self.changed = Condition()
        self.pending = deque()
        self.closed = False
        self.need_idr = True
        self.dropped = self.sent = self.failed = self.in_flight = 0
        self.last_ms = 0

    def put(self, frame, key, stamp, capture):
        with self.changed:
            if len(self.pending) >= self.limit:
                self.dropped += len(self.pending)
                self.pending.clear()
                self.need_idr = True
            if self.need_idr and not key:
                self.dropped += 1
                return
            self.need_idr = False
            self.pending.append((frame, key, stamp, capture, monotonic()))
            self.changed.notify()

    def resync(self):
        with self.changed:
            self.dropped += len(self.pending)
            self.pending.clear()
            self.need_idr = True

    def close(self):
        with self.changed:
            self.closed = True
            self.changed.notify_all()

    def status(self):
        with self.changed:
            return dict(depth=len(self.pending), limit=self.limit,
                        bytes=sum(len(item[0]) for item in self.pending),
                        pending=[dict(size=len(data), key=key, waitMs=round((monotonic()-queued)*1000))
                                 for data, key, _, _, queued in self.pending],
                        inFlightBytes=self.in_flight, dropped=self.dropped,
                        sent=self.sent, failed=self.failed, radioMs=self.last_ms)

    def send(self, radio, credits):
        with suppress(OSError), radio, credits:
            while True:
                with self.changed:
                    self.changed.wait_for(lambda: self.pending or self.closed)
                    if not self.pending:
                        return
                    frame, key, stamp, capture, queued = self.pending.popleft()
                    if monotonic() - queued > 0.25:
                        self.dropped += 1
                        while self.pending and not self.pending[0][1]:
                            self.pending.popleft()
                            self.dropped += 1
                        self.need_idr = not self.pending
                        continue
                    self.in_flight = len(frame)
                started = monotonic()
                radio.write(FRAME_HEADER.pack(len(frame), zlib.crc32(frame), key, stamp, capture))
                radio.write(frame)
                radio.flush()
                credit = credits.read(1)
                if not credit:
                    return
                with self.changed:
                    self.last_ms = round((monotonic() - started) * 1000)
                    self.in_flight = 0
                    if credit == b"\x01":
                        self.sent += 1
                    else:
                        self.failed += 1
                        while self.pending and not self.pending[0][1]:
                            self.pending.popleft()
                            self.dropped += 1
                        self.need_idr = not self.pending


class Pipeline:
    def __init__(self, mode, radio, camera, test_pattern, log):
        self.mode = mode
        self.radio = radio
        self.camera = camera
        self.test_pattern = test_pattern
        self.log = log
        self.lock = Lock()
        self.frames = Condition()
        self.processes = []
        self.generation = 0
        self.frame = None
        self.frame_id = 0
        self.timestamps = deque()
        self.history = deque(maxlen=12)
        self.queue = None
        self.video = None
        self.file_path = None
        self.file_duration = 0
        self.encoder = None
        self.encoder_thread = None
        self.file_position = 0

    def status(self):
        with self.lock:
            return self._status()

    def _status(self):
        running = bool(self.processes)
        with self.frames:
            state = {"running": running}
            if running:
                state["history"] = list(self.history)
                if self.queue:
                    state["queue"] = self.queue.status()
                    state["codec"] = {key: self.video[key] for key in CODEC_FIELDS}
            if running and self.frame:
                now = monotonic()
                self._trim_timestamps(now)
                state.update(fps=round(len(self.timestamps) / 3, 1), frameId=self.frame_id)
                if self.timestamps:
                    state["url"] = f"/media/{self.mode}"
            return state

    def _trim_timestamps(self, now):
        while self.timestamps and self.timestamps[0] <= now - 3:
            self.timestamps.popleft()

    def start(self, channel, video, file_path=None):
        with self.lock:
            if self.processes:
                raise ValueError("Сеанс уже запущен. Сначала остановите его.")
            self.generation += 1
            generation = self.generation
            with self.frames:
                self.frame = None
                self.frame_id = 0
                self.timestamps.clear()
                self.history.clear()
                self.queue = RadioQueue(video.get("queueFrames", 2)) if video else None
            try:
                radio = self._spawn([self.radio, self.mode, str(channel)],
                                    stdin=PIPE if self.mode == "tx" else DEVNULL,
                                    stdout=PIPE)
                if self.mode == "rx":
                    self._thread(self._read_radio_frames, radio.stdout, generation)
                else:
                    self.file_path = file_path
                    self.file_duration = 0
                    if file_path and video.get("loop"):
                        with av.open(str(file_path), options={"protocol_whitelist": "file",
                                                             "format_whitelist": FILE_FORMATS}) as media:
                            self.file_duration = (media.duration or 0) // 1000
                    self._thread(self.queue.send, radio.stdin, radio.stdout)
                    self._start_encoder(video)
                self._thread(self._watch, generation, bool(file_path and not video.get("loop")))
            except OSError:
                self._stop()
                raise
            details = ""
            if video:
                details = (
                    f" · H.264 Annex B, {video['width']} × {video['height']}, "
                    f"{video['fps']} к/с, {video['bitrateKbps']} кбит/с, "
                    f"GOP {video['gop']}, {video['profile']}, {video['preset']}"
                )
            self.log(self.mode, f"Запуск на канале {channel}{details}")
            return self._status()

    def _start_encoder(self, video):
        self.video = video
        self.file_position = video.get("startMs", 0)
        read_fd, write_fd = os.pipe()
        lengths = os.fdopen(read_fd, "rb")
        try:
            self.encoder = self._spawn(self._encode_command(video, self.file_path, write_fd),
                                       stdout=PIPE, pass_fds=(write_fd,))
        except BaseException:
            lengths.close()
            raise
        finally:
            os.close(write_fd)
        self.encoder_thread = self._thread(self._forward_video, self.encoder.stdout, lengths,
                                           self.queue, self.generation, video, bool(self.file_path))

    def apply_codec(self, changes):
        with self.lock:
            if self.mode != "tx" or not self.processes or self.encoder.poll() is not None:
                raise ValueError("Сначала запустите передачу")
            old = self.video
            video = {**old, **changes}
            if video == old:
                return self._status()
            previous = self.encoder
            process_stop(previous)
            self.encoder_thread.join()
            self.processes.remove(previous)
            self.queue.resync()
            if self.file_path:
                position = self.file_position
                if self.file_duration:
                    position %= self.file_duration
                video["startMs"] = position
            try:
                self._start_encoder(video)
            except OSError:
                self.log("tx", "Не удалось применить настройки. Восстанавливаем предыдущие.", "warn")
                try:
                    self._start_encoder({**old, "startMs": video.get("startMs", 0)})
                except OSError:
                    self._stop()
                raise
            self.log("tx", f"Обновление H.264 · {video['width']} × {video['height']}, "
                     f"{video['fps']} к/с, {video['bitrateKbps']} кбит/с, "
                     f"GOP {video['gop']}, {video['profile']}, {video['preset']}")
            return self._status()

    def _encode_command(self, video, file_path, length_fd):
        width, height, fps = (video[key] for key in ("width", "height", "fps"))
        bitrate = video["bitrateKbps"]
        gop = video["gop"]
        if file_path:
            capture = ["-re", "-protocol_whitelist", "file", "-format_whitelist", FILE_FORMATS]
            if video.get("loop"):
                capture.extend(["-stream_loop", "-1"])
            if video.get("startMs"):
                capture.extend(["-ss", str(video["startMs"] / 1000)])
            capture.extend(["-i", str(file_path)])
        elif self.test_pattern:
            capture = ["-re", "-f", "lavfi", "-i", f"testsrc2=size={width}x{height}:rate={fps}"]
        else:
            # Capture the camera's native MJPEG and scale to the requested output.
            capture = ["-copyts", "-timestamps", "abs", "-f", "v4l2", "-input_format", "mjpeg"]
            try:
                formats = check_output(["v4l2-ctl", "-d", self.camera, "--list-formats-ext"],
                                       stderr=DEVNULL, timeout=2).decode()
                mjpeg = re.search(r"'MJPG'([^\[]*)", formats)
                sizes = [(int(w), int(h)) for w, h in re.findall(
                    r"Size: Discrete (\d+)x(\d+)", mjpeg[1] if mjpeg else "")]
                if sizes:
                    choices = [size for size in sizes if size[0] >= width and size[1] >= height]
                    w, h = min(choices, key=lambda a: a[0]*a[1]) if choices else max(sizes)
                    capture.extend(["-video_size", f"{w}x{h}"])
            except (OSError, SubprocessError):
                pass
            capture.extend(["-threads:v", "1", "-i", self.camera])
        filters = f"fps={fps},scale={width}:{height}"
        if video.get("mirror"):
            filters += ",hflip"
        return [
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", *capture,
            "-map", "0:V:0", "-an", "-vf", filters, "-fps_mode", "passthrough", "-pix_fmt", "yuv420p",
            "-c:v", "libx264", "-threads:v", "2", "-preset", video["preset"],
            "-profile:v", video["profile"], "-tune", "zerolatency", "-bf", "0",
            "-b:v", f"{bitrate}k", "-maxrate", f"{bitrate}k", "-bufsize", f"{bitrate}k",
            "-g", str(gop), "-sc_threshold", "0", "-x264-params", "aud=1:repeat-headers=1:open-gop=0",
            "-f", "tee", f"[f=framecrc:flush_packets=1]pipe:{length_fd}|[f=h264:flush_packets=1]pipe:1",
        ]

    def _spawn(self, args, stdin=DEVNULL, stdout=DEVNULL, pass_fds=()):
        process = Popen(args, stdin=stdin, stdout=stdout, stderr=PIPE, pass_fds=pass_fds)
        self.processes.append(process)
        self._thread(self._stderr, process.stderr)
        return process

    @staticmethod
    def _thread(function, *args):
        thread = Thread(target=function, args=args, daemon=True)
        thread.start()
        return thread

    def _stderr(self, stream):
        with stream:
            for raw in stream:
                line = raw.decode("utf-8", errors="replace").strip()
                if line:
                    category = line.split(" ", 1)[0]
                    self.log(category if category in ("radio", "packets") else self.mode, line[:1500],
                             "info" if category in ("radio", "packets") else "warn")

    @staticmethod
    def _decoder():
        decoder = av.CodecContext.create("h264", "r")
        decoder.thread_count = 1
        return decoder

    def _forward_video(self, source, lengths, queue, generation, video, from_file):
        fps = video["fps"]
        camera = not from_file and not self.test_pattern
        start = video.get("startMs", 0)
        decoder = self._decoder()
        try:
            with source, lengths:
                for pts, frame in encoded_frames(source, lengths):
                    position = round(pts * 1000 / fps)
                    capture = position if camera else 0
                    if from_file and generation == self.generation:
                        self.file_position = start + max(0, position)
                    stamp = time_ns() // 1_000_000
                    key = bool(IDR.search(frame))
                    queue.put(frame, key, stamp, capture)
                    self._preview(decoder, frame, key, stamp, capture, generation)
        except (ValueError, OSError) as exc:
            self.log("errors", str(exc), "error")

    def _read_radio_frames(self, stream, generation):
        decoder = self._decoder()
        with stream:
            while header := stream.read(FRAME_HEADER.size):
                if len(header) != FRAME_HEADER.size:
                    return
                size, _, key, stamp, capture = FRAME_HEADER.unpack(header)
                if not 0 < size <= MAX_FRAME:
                    return
                frame = stream.read(size)
                if len(frame) != size:
                    return
                self._preview(decoder, frame, key, stamp, capture, generation)

    def _preview(self, decoder, data, key, stamp, capture, generation):
        for picture in decoder.decode(av.Packet(data)):
            image = BytesIO()
            picture.to_image().save(image, "JPEG", quality=78)
            now = monotonic()
            age = time_ns() // 1_000_000 - stamp
            with self.frames:
                if generation != self.generation:
                    return
                self._trim_timestamps(now)
                self.timestamps.append(now)
                self.frame_id += 1
                self.frame = image.getvalue()
                self.history.append(dict(id=self.frame_id, size=len(data), key=bool(key),
                                         ageMs=age, timestampMs=stamp, captureMs=capture or None))
                self.frames.notify_all()

    def _watch(self, generation, finite_file=False):
        while True:
            with self.lock:
                if generation != self.generation:
                    return
                processes = self.processes
                if self.queue and not self.encoder_thread.is_alive():
                    self.queue.close()
                codes = [p.poll() for p in processes]
                if finite_file and all(code == 0 for code in codes):
                    self.log("tx", "Передача файла завершена")
                    self._stop()
                    return
                exited = next((p for p, code in zip(processes, codes)
                               if code is not None and (code != 0 or not finite_file)), None)
                if exited is not None:
                    self.log("errors", f"{self.mode.upper()}: {exited.args[0]} завершился ({exited.returncode}).", "error")
                    self._stop()
                    return
            # A condition wait allows teardown to wake the monitor immediately.
            with self.frames:
                self.frames.wait(timeout=0.25)

    def stop(self):
        with self.lock:
            if self.processes:
                self._stop()
                self.log(self.mode, "Сеанс остановлен")
            return self._status()

    def _stop(self):
        with self.frames:
            self.generation += 1
            self.frame = None
            self.frames.notify_all()
        processes, self.processes = self.processes, []
        for process in reversed(processes):
            with suppress(ProcessLookupError):
                process.terminate()
        if self.queue:
            self.queue.close()
        for process in processes:
            process_stop(process)

    def stream(self, write):
        with self.lock:
            generation = self.generation
        last = 0
        last_write = monotonic()
        boundary = b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
        while True:
            with self.frames:
                self.frames.wait_for(lambda: self.generation != generation or
                                     (self.frame is not None and self.frame_id != last), timeout=1)
                if self.generation != generation:
                    return
                if self.frame is None or self.frame_id == last:
                    if monotonic() - last_write >= 5:
                        return
                    continue
                frame, last = self.frame, self.frame_id
                capture = self.history[-1]["captureMs"] or 0
            last_write = monotonic()
            write(boundary + str(len(frame)).encode() + f"\r\nX-Capture-Ms: {capture}\r\n\r\n".encode() + frame + b"\r\n")
