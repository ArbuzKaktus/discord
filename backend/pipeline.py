"""Local FFmpeg and RF24 processes for one Raspberry Pi."""
from collections import deque
from contextlib import suppress
from subprocess import DEVNULL, PIPE, Popen, TimeoutExpired
from threading import Condition, Lock, Thread
from time import monotonic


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

    def status(self):
        with self.lock:
            return self._status()

    def _status(self):
        running = bool(self.processes)
        with self.frames:
            state = {"running": running}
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

    def start(self, channel, video):
        with self.lock:
            if self.processes:
                raise ValueError("Сеанс уже запущен. Сначала остановите его.")
            self.generation += 1
            generation = self.generation
            with self.frames:
                self.frame = None
                self.frame_id = 0
                self.timestamps.clear()
            try:
                radio = self._spawn([self.radio, self.mode, str(channel)],
                                    stdin=PIPE if self.mode == "tx" else DEVNULL,
                                    stdout=PIPE if self.mode == "rx" else DEVNULL)
                decoder = self._spawn([
                    "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                    "-probesize", "32768", "-analyzeduration", "300000",
                    "-f", "mpegts", "-i", "pipe:0", "-an", "-threads:v", "1",
                    "-c:v", "mjpeg", "-q:v", "5", "-f", "mpjpeg", "-flush_packets", "1", "pipe:1",
                ], stdin=PIPE if self.mode == "tx" else radio.stdout, stdout=PIPE)
                if self.mode == "rx":
                    radio.stdout.close()
                else:
                    encoder = self._spawn(self._encode_command(video), stdout=PIPE)
                    self._thread(self._forward_video, encoder.stdout, radio.stdin, decoder.stdin)
                self._thread(self._read_frames, decoder.stdout, generation)
                self._thread(self._watch, tuple(self.processes), generation)
            except OSError:
                self._stop()
                raise
            self.log(self.mode, f"Запуск на канале {channel}")
            return self._status()

    def _encode_command(self, video):
        width, height, fps = (video[key] for key in ("width", "height", "fps"))
        bitrate = video["bitrateKbps"]
        if self.test_pattern:
            capture = ["-re", "-f", "lavfi", "-i", f"testsrc2=size={width}x{height}:rate={fps}"]
        else:
            # Capture the camera's native MJPEG and scale to the requested output.
            capture = ["-f", "v4l2", "-input_format", "mjpeg", "-i", self.camera]
        return [
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", *capture,
            "-an", "-vf", f"fps={fps},scale={width}:{height}", "-pix_fmt", "yuv420p",
            "-c:v", "libx264", "-threads:v", "2", "-preset", "ultrafast", "-tune", "zerolatency",
            "-b:v", f"{bitrate}k", "-maxrate", f"{bitrate}k", "-bufsize", f"{bitrate}k",
            "-g", str(fps), "-sc_threshold", "0", "-x264-params", "repeat-headers=1",
            "-f", "mpegts", "-muxdelay", "0", "-muxpreload", "0",
            "-flush_packets", "1", "pipe:1",
        ]

    def _spawn(self, args, stdin=DEVNULL, stdout=DEVNULL):
        process = Popen(args, stdin=stdin, stdout=stdout, stderr=PIPE)
        self.processes.append(process)
        self._thread(self._stderr, process.stderr)
        return process

    @staticmethod
    def _thread(function, *args):
        Thread(target=function, args=args, daemon=True).start()

    def _stderr(self, stream):
        with stream:
            for raw in stream:
                line = raw.decode("utf-8", errors="replace").strip()
                if line:
                    category = line.split(" ", 1)[0]
                    self.log(category if category in ("radio", "packets") else self.mode, line[:1500],
                             "info" if category in ("radio", "packets") else "warn")

    @staticmethod
    def _forward_video(source, radio, preview):
        with source, radio, preview, suppress(OSError):
            while data := source.read1(188 * 7):
                radio.write(data)
                radio.flush()
                preview.write(data)
                preview.flush()

    def _read_frames(self, stream, generation):
        with stream, suppress(OSError, ValueError):
            while line := stream.readline(4096):
                if not line.startswith(b"--"):
                    continue
                headers = {}
                while (line := stream.readline(4096)) not in (b"\r\n", b"\n", b""):
                    key, _, value = line.partition(b":")
                    headers[key.lower()] = value.strip()
                size = int(headers.get(b"content-length", b"0"))
                if not 0 < size <= 4 * 1024 * 1024:
                    return
                jpeg = stream.read(size)
                if len(jpeg) != size:
                    return
                with self.frames:
                    if generation != self.generation:
                        return
                    now = monotonic()
                    self._trim_timestamps(now)
                    self.timestamps.append(now)
                    self.frame_id += 1
                    self.frame = jpeg
                    self.frames.notify_all()

    def _watch(self, processes, generation):
        while True:
            with self.lock:
                if generation != self.generation:
                    return
                exited = next((p for p in processes if p.poll() is not None), None)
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
        for process in processes:
            try:
                process.wait(timeout=0.6)
            except TimeoutExpired:
                with suppress(ProcessLookupError):
                    process.kill()
                process.wait()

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
            last_write = monotonic()
            write(boundary + str(len(frame)).encode() + b"\r\n\r\n" + frame + b"\r\n")
