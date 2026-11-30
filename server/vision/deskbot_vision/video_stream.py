"""PC-side real-time frame gate and key-frame semantic analysis.

The first video implementation deliberately keeps the robot's existing single
photo HTTP contract unchanged.  A long-lived PC camera is sampled, reduced to
small grayscale frames for a cheap motion gate, and only the first/peak/last
frames of an event are sent to the existing single-image analyzer.

OpenCV is an optional dependency of the package.  It is imported only when the
stream runner is started, so the existing standard-library image tests still
run on a clean Python installation.
"""

from __future__ import annotations

import argparse
import json
import queue
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Deque, Iterable, Optional, Sequence

from .analyzer import VisionError
from .providers import build_analyzer


DEFAULT_PROMPT = "请描述画面中发生的变化，说明主要人物或物体，并给出适合桌面陪伴机器人使用的简短结果。"


@dataclass(frozen=True)
class VideoStreamConfig:
    camera_index: int = 0
    width: int = 320
    height: int = 240
    capture_fps: float = 15.0
    gate_fps: float = 5.0
    gray_width: int = 160
    gray_height: int = 120
    pixel_threshold: int = 25
    trigger_ratio: float = 0.015
    trigger_samples: int = 2
    trigger_window: int = 3
    quiet_ratio: float = 0.005
    quiet_seconds: float = 2.0
    max_event_seconds: float = 6.0
    jpeg_quality: int = 80
    fallback_quality: int = 75
    max_jpeg_bytes: int = 512 * 1024
    output_dir: str = "build/video-frames"
    event_log: str = "build/video-events.jsonl"
    provider: str = "auto"
    env_file: Optional[str] = None
    prompt: str = DEFAULT_PROMPT


@dataclass(frozen=True)
class FramePacket:
    frame_id: int
    frame: Any
    source_id: str
    captured_at_ms: int
    captured_mono_ms: int


@dataclass(frozen=True)
class GateDecision:
    state: str
    motion_ratio: float
    event_id: Optional[str]


@dataclass(frozen=True)
class SemanticEventJob:
    event_id: str
    source_id: str
    device_id: str
    session_id: str
    frames: tuple[FramePacket, ...]
    started_at_ms: int
    ended_at_ms: int


class LatestFrameSlot:
    """A capacity-one frame slot. New frames replace stale frames."""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._latest: Optional[FramePacket] = None
        self.replaced_count = 0

    def put(self, packet: FramePacket) -> None:
        with self._condition:
            if self._latest is not None:
                self.replaced_count += 1
            self._latest = packet
            self._condition.notify()

    def get_latest(self) -> Optional[FramePacket]:
        with self._condition:
            return self._latest

    def wait_latest(self, timeout: float) -> Optional[FramePacket]:
        with self._condition:
            if self._latest is None:
                self._condition.wait(timeout)
            return self._latest


class LatestEventJobQueue:
    """A capacity-one event queue with latest-wins replacement semantics."""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._latest: Optional[SemanticEventJob] = None
        self.replaced_count = 0
        self.closed = False

    def put(self, job: SemanticEventJob) -> bool:
        with self._condition:
            if self.closed:
                return False
            if self._latest is not None:
                self.replaced_count += 1
            self._latest = job
            self._condition.notify()
            return True

    def get(self, timeout: float = 0.5) -> Optional[SemanticEventJob]:
        with self._condition:
            if self._latest is None and not self.closed:
                self._condition.wait(timeout)
            job = self._latest
            self._latest = None
            return job

    def close(self) -> None:
        with self._condition:
            self.closed = True
            self._condition.notify_all()


class MotionGate:
    """State machine for a small, fixed-camera motion gate."""

    def __init__(
        self,
        *,
        trigger_ratio: float = 0.015,
        trigger_samples: int = 2,
        trigger_window: int = 3,
        quiet_ratio: float = 0.005,
        quiet_seconds: float = 2.0,
        max_event_seconds: float = 6.0,
    ) -> None:
        self.trigger_ratio = trigger_ratio
        self.trigger_samples = trigger_samples
        self.quiet_ratio = quiet_ratio
        self.quiet_seconds = quiet_seconds
        self.max_event_seconds = max_event_seconds
        self._history: Deque[float] = deque(maxlen=max(1, trigger_window))
        self._active = False
        self._event_id: Optional[str] = None
        self._event_started_mono: Optional[float] = None
        self._quiet_since_mono: Optional[float] = None

    @property
    def active(self) -> bool:
        return self._active

    @property
    def event_id(self) -> Optional[str]:
        return self._event_id

    def observe(self, motion_ratio: float, *, now_mono: Optional[float] = None) -> GateDecision:
        now = time.monotonic() if now_mono is None else now_mono
        self._history.append(motion_ratio)

        if not self._active:
            trigger = sum(value >= self.trigger_ratio for value in self._history) >= self.trigger_samples
            if trigger:
                self._active = True
                self._event_id = f"event-{uuid.uuid4().hex[:12]}"
                self._event_started_mono = now
                self._quiet_since_mono = None
                return GateDecision("start", motion_ratio, self._event_id)
            return GateDecision("idle", motion_ratio, None)

        assert self._event_started_mono is not None
        if now - self._event_started_mono >= self.max_event_seconds:
            return self._close("end")
        if motion_ratio < self.quiet_ratio:
            self._quiet_since_mono = self._quiet_since_mono or now
            if now - self._quiet_since_mono >= self.quiet_seconds:
                return self._close("end")
        else:
            self._quiet_since_mono = None
        return GateDecision("active", motion_ratio, self._event_id)

    def force_close(self) -> Optional[GateDecision]:
        if not self._active:
            return None
        return self._close("end")

    def _close(self, state: str) -> GateDecision:
        decision = GateDecision(state, 0.0, self._event_id)
        self._active = False
        self._event_id = None
        self._event_started_mono = None
        self._quiet_since_mono = None
        self._history.clear()
        return decision


def motion_ratio(previous: Optional[bytes], current: bytes, *, threshold: int = 25) -> float:
    """Return the proportion of changed grayscale pixels.

    The gate receives bytes instead of NumPy arrays, keeping the state machine
    unit-testable without installing OpenCV.  The runner creates these bytes
    with ``cv2.cvtColor`` and ``cv2.resize``.
    """

    if not current:
        return 0.0
    if previous is None or len(previous) != len(current):
        return 1.0
    changed = sum(abs(left - right) >= threshold for left, right in zip(previous, current))
    return changed / len(current)


class JsonlEventSink:
    def __init__(self, path: str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def write(self, event: dict[str, Any]) -> None:
        line = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            with self.path.open("a", encoding="utf-8") as stream:
                stream.write(line + "\n")


class SemanticEventWorker:
    """Runs one event at a time and writes the shared ``vision.event`` shape."""

    def __init__(
        self,
        *,
        analyzer: Any,
        output_dir: str,
        event_sink: JsonlEventSink,
        prompt: str,
        device_id: str,
        session_id: str,
        encode: Callable[[Any], tuple[bytes, int, int]],
    ) -> None:
        self.analyzer = analyzer
        self.output_dir = Path(output_dir)
        self.event_sink = event_sink
        self.prompt = prompt
        self.device_id = device_id
        self.session_id = session_id
        self.encode = encode
        self.jobs = LatestEventJobQueue()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="vision-semantic-worker", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def submit(self, job: SemanticEventJob) -> bool:
        return self.jobs.put(job)

    def close(self) -> None:
        self.jobs.close()
        self._stop.set()
        self._thread.join(timeout=10)

    def _run(self) -> None:
        while not self._stop.is_set() or self.jobs._latest is not None:
            job = self.jobs.get()
            if job is None:
                continue
            self._analyze_job(job)

    def _analyze_job(self, job: SemanticEventJob) -> None:
        results: list[dict[str, Any]] = []
        for packet in job.frames:
            frame_path: Optional[Path] = None
            frame_meta: dict[str, Any] = {
                "frame_id": packet.frame_id,
                "captured_at_ms": packet.captured_at_ms,
                "captured_mono_ms": packet.captured_mono_ms,
            }
            try:
                encoded, width, height = self.encode(packet.frame)
                frame_path = self.output_dir / f"{job.event_id}-frame-{packet.frame_id}.jpg"
                frame_path.parent.mkdir(parents=True, exist_ok=True)
                frame_path.write_bytes(encoded)
                result = self.analyzer.analyze(str(frame_path), prompt=self.prompt).to_dict()
                frame_meta.update({"width": width, "height": height, "jpeg_bytes": len(encoded), "result": result})
            except Exception as exc:  # keep the stream alive after one bad frame/provider error
                frame_meta.update({"status": "error", "error": str(exc)})
            finally:
                if frame_path is not None:
                    try:
                        frame_path.unlink()
                    except OSError:
                        pass
            results.append(frame_meta)

        succeeded = [item for item in results if "result" in item]
        event_name = "vision.analysis.completed" if succeeded else "vision.analysis.failed"
        event: dict[str, Any] = {
            "version": "0.1",
            "type": "vision.event",
            "id": f"vision-{job.event_id}",
            "timestamp_ms": int(time.time() * 1000),
            "correlation_id": job.event_id,
            "payload": {
                "name": event_name,
                "source": "vision-service",
                "target": "dispatcher",
                "device_id": job.device_id,
                "session_id": job.session_id,
                "video": {
                    "source_id": job.source_id,
                    "event_window_id": job.event_id,
                    "started_at_ms": job.started_at_ms,
                    "ended_at_ms": job.ended_at_ms,
                    "frame_count": len(results),
                    "frames": results,
                },
            },
        }
        self.event_sink.write(event)


class PcVideoStreamRunner:
    """Capture a PC camera and submit bounded key-frame event jobs."""

    def __init__(self, config: VideoStreamConfig, *, device_id: str = "pc-camera", session_id: Optional[str] = None) -> None:
        self.config = config
        self.device_id = device_id
        self.session_id = session_id or uuid.uuid4().hex
        self.source_id = f"pc-camera:{config.camera_index}"
        self.slot = LatestFrameSlot()
        self.stop_event = threading.Event()
        self._capture_thread: Optional[threading.Thread] = None
        self._event_thread: Optional[threading.Thread] = None
        self._frame_id = 0
        self._last_seen_frame_id: Optional[int] = None
        self._previous_gray: Optional[bytes] = None
        self._event_frames: dict[str, list[FramePacket]] = {}
        self._event_start_ms: dict[str, int] = {}
        self._event_peak_ratio: dict[str, float] = {}
        self._event_peak: dict[str, FramePacket] = {}
        self._cv2: Any = None
        self.semantic_worker: Optional[SemanticEventWorker] = None

    def run(self, *, max_runtime: Optional[float] = None) -> None:
        self._load_cv2()
        capture = self._open_capture()
        if capture is None:
            raise VisionError(f"Could not open PC camera index {self.config.camera_index}.")
        analyzer = build_analyzer(self.config.provider, self.config.env_file, retries=0, retry_delay=5.0)
        sink = JsonlEventSink(self.config.event_log)
        self.semantic_worker = SemanticEventWorker(
            analyzer=analyzer,
            output_dir=self.config.output_dir,
            event_sink=sink,
            prompt=self.config.prompt,
            device_id=self.device_id,
            session_id=self.session_id,
            encode=self._encode_frame,
        )
        self.semantic_worker.start()
        self._capture_thread = threading.Thread(target=self._capture_loop, args=(capture,), name="vision-capture", daemon=True)
        self._capture_thread.start()
        self._event_thread = threading.Thread(target=self._gate_loop, name="vision-gate", daemon=True)
        self._event_thread.start()
        started = time.monotonic()
        try:
            while not self.stop_event.is_set():
                if max_runtime is not None and time.monotonic() - started >= max_runtime:
                    break
                time.sleep(0.1)
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()
            capture.release()

    def stop(self) -> None:
        self.stop_event.set()
        if self._capture_thread is not None:
            self._capture_thread.join(timeout=3)
        if self._event_thread is not None:
            self._event_thread.join(timeout=3)
        if self.semantic_worker is not None:
            self.semantic_worker.close()

    def _load_cv2(self) -> None:
        try:
            import cv2  # type: ignore[import-not-found]
        except ImportError as exc:
            raise VisionError("PC video streaming requires opencv-python. Install it with: python -m pip install opencv-python") from exc
        self._cv2 = cv2

    def _open_capture(self) -> Any:
        cv2 = self._cv2
        for backend_name in ("CAP_DSHOW", "CAP_MSMF", "CAP_ANY"):
            backend = getattr(cv2, backend_name, None)
            if backend is None:
                continue
            capture = cv2.VideoCapture(self.config.camera_index, backend)
            if capture and capture.isOpened():
                self._configure_capture(capture)
                return capture
            if capture:
                capture.release()
        return None

    def _configure_capture(self, capture: Any) -> None:
        cv2 = self._cv2
        capture.set(cv2.CAP_PROP_FRAME_WIDTH, self.config.width)
        capture.set(cv2.CAP_PROP_FRAME_HEIGHT, self.config.height)
        capture.set(cv2.CAP_PROP_FPS, self.config.capture_fps)
        # This property is best effort; some Windows camera backends ignore it.
        if hasattr(cv2, "CAP_PROP_BUFFERSIZE"):
            capture.set(cv2.CAP_PROP_BUFFERSIZE, 1)

    def _capture_loop(self, capture: Any) -> None:
        while not self.stop_event.is_set():
            ok, frame = capture.read()
            if not ok or frame is None:
                time.sleep(0.02)
                continue
            self._frame_id += 1
            now = time.time_ns() // 1_000_000
            packet = FramePacket(self._frame_id, frame, self.source_id, now, time.monotonic_ns() // 1_000_000)
            self.slot.put(packet)

    def _gate_loop(self) -> None:
        gate = MotionGate(
            trigger_ratio=self.config.trigger_ratio,
            trigger_samples=self.config.trigger_samples,
            trigger_window=self.config.trigger_window,
            quiet_ratio=self.config.quiet_ratio,
            quiet_seconds=self.config.quiet_seconds,
            max_event_seconds=self.config.max_event_seconds,
        )
        interval = 1.0 / max(0.1, self.config.gate_fps)
        while not self.stop_event.is_set():
            started = time.monotonic()
            packet = self.slot.get_latest()
            if packet is not None and packet.frame_id != self._last_seen_frame_id:
                self._last_seen_frame_id = packet.frame_id
                gray = self._small_gray_bytes(packet.frame)
                ratio = motion_ratio(self._previous_gray, gray, threshold=self.config.pixel_threshold)
                self._previous_gray = gray
                decision = gate.observe(ratio)
                if decision.state == "start" and decision.event_id:
                    self._event_frames[decision.event_id] = [packet]
                    self._event_start_ms[decision.event_id] = packet.captured_at_ms
                    self._event_peak_ratio[decision.event_id] = ratio
                    self._event_peak[decision.event_id] = packet
                elif decision.state == "active" and decision.event_id:
                    self._event_frames.setdefault(decision.event_id, []).append(packet)
                    if ratio >= self._event_peak_ratio.get(decision.event_id, -1.0):
                        self._event_peak_ratio[decision.event_id] = ratio
                        self._event_peak[decision.event_id] = packet
                elif decision.state == "end" and decision.event_id:
                    frames = self._event_frames.pop(decision.event_id, [])
                    peak = self._event_peak.pop(decision.event_id, None)
                    start_ms = self._event_start_ms.pop(decision.event_id, packet.captured_at_ms)
                    selected = self._select_keyframes(frames, peak, packet)
                    job = SemanticEventJob(decision.event_id, self.source_id, self.device_id, self.session_id, tuple(selected), start_ms, packet.captured_at_ms)
                    if self.semantic_worker is not None:
                        self.semantic_worker.submit(job)
            time.sleep(max(0.0, interval - (time.monotonic() - started)))

    def _select_keyframes(self, frames: Sequence[FramePacket], peak: Optional[FramePacket], end: FramePacket) -> list[FramePacket]:
        selected: list[FramePacket] = []
        if frames:
            selected.append(frames[0])
        if peak is not None and peak.frame_id not in {item.frame_id for item in selected}:
            selected.append(peak)
        if end.frame_id not in {item.frame_id for item in selected}:
            selected.append(end)
        return selected[:3]

    def _small_gray_bytes(self, frame: Any) -> bytes:
        cv2 = self._cv2
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        small = cv2.resize(gray, (self.config.gray_width, self.config.gray_height), interpolation=cv2.INTER_AREA)
        return small.tobytes()

    def _encode_frame(self, frame: Any) -> tuple[bytes, int, int]:
        cv2 = self._cv2
        params = [int(cv2.IMWRITE_JPEG_QUALITY), self.config.jpeg_quality]
        ok, encoded = cv2.imencode(".jpg", frame, params)
        if not ok:
            raise VisionError("Could not encode a video frame as JPEG.")
        data = encoded.tobytes()
        width = int(frame.shape[1])
        height = int(frame.shape[0])
        if len(data) <= self.config.max_jpeg_bytes:
            return data, width, height
        fallback = cv2.resize(frame, (256, 192), interpolation=cv2.INTER_AREA)
        ok, encoded = cv2.imencode(".jpg", fallback, [int(cv2.IMWRITE_JPEG_QUALITY), self.config.fallback_quality])
        if not ok or len(encoded) > self.config.max_jpeg_bytes:
            raise VisionError("Encoded JPEG exceeds the configured size limit.")
        return encoded.tobytes(), 256, 192


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run PC real-time motion gating and key-frame vision analysis.")
    parser.add_argument("--camera-index", type=int, default=0)
    parser.add_argument("--provider", choices=["local", "zhipu", "auto"], default="auto")
    parser.add_argument("--env-file")
    parser.add_argument("--output-dir", default="build/video-frames")
    parser.add_argument("--event-log", default="build/video-events.jsonl")
    parser.add_argument("--device-id", default="pc-camera")
    parser.add_argument("--session-id")
    parser.add_argument("--prompt", default=DEFAULT_PROMPT)
    parser.add_argument("--max-runtime", type=float, help="Stop after this many seconds; useful for a smoke test.")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    config = VideoStreamConfig(
        camera_index=args.camera_index,
        provider=args.provider,
        env_file=args.env_file,
        output_dir=args.output_dir,
        event_log=args.event_log,
        prompt=args.prompt,
    )
    try:
        PcVideoStreamRunner(config, device_id=args.device_id, session_id=args.session_id).run(max_runtime=args.max_runtime)
    except VisionError as exc:
        print(f"vision error: {exc}")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
