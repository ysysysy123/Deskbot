import threading
import json
import tempfile
import unittest
from pathlib import Path

from deskbot_vision.video_stream import (
    FramePacket,
    LatestEventJobQueue,
    LatestFrameSlot,
    MotionGate,
    SemanticEventJob,
    SemanticEventWorker,
    JsonlEventSink,
    VideoStreamConfig,
    motion_ratio,
)
from deskbot_vision.analyzer import ImageInfo, VisionResult


class VideoStreamStateTest(unittest.TestCase):
    def test_motion_ratio_uses_pixel_change_ratio(self):
        self.assertEqual(motion_ratio(bytes([0, 0, 0, 0]), bytes([0, 30, 0, 40]), threshold=25), 0.5)
        self.assertEqual(motion_ratio(None, bytes([1, 2])), 1.0)

    def test_gate_requires_two_hits_and_closes_after_quiet_period(self):
        gate = MotionGate(trigger_ratio=0.1, trigger_samples=2, trigger_window=3, quiet_ratio=0.02, quiet_seconds=2.0, max_event_seconds=6.0)
        self.assertEqual(gate.observe(0.0, now_mono=0.0).state, "idle")
        self.assertEqual(gate.observe(0.2, now_mono=0.2).state, "idle")
        started = gate.observe(0.2, now_mono=0.4)
        self.assertEqual(started.state, "start")
        self.assertIsNotNone(started.event_id)
        self.assertEqual(gate.observe(0.0, now_mono=1.0).state, "active")
        self.assertEqual(gate.observe(0.0, now_mono=2.9).state, "active")
        self.assertEqual(gate.observe(0.0, now_mono=3.1).state, "end")

    def test_gate_has_maximum_event_duration(self):
        gate = MotionGate(trigger_ratio=0.1, trigger_samples=1, max_event_seconds=2.0)
        self.assertEqual(gate.observe(0.2, now_mono=0.0).state, "start")
        self.assertEqual(gate.observe(0.2, now_mono=2.1).state, "end")

    def test_latest_frame_slot_replaces_old_frame(self):
        slot = LatestFrameSlot()
        first = FramePacket(1, object(), "pc-camera:0", 1, 1)
        second = FramePacket(2, object(), "pc-camera:0", 2, 2)
        slot.put(first)
        slot.put(second)
        self.assertEqual(slot.get_latest().frame_id, 2)
        self.assertEqual(slot.replaced_count, 1)

    def test_latest_event_queue_replaces_waiting_job(self):
        jobs = LatestEventJobQueue()
        frame = FramePacket(1, object(), "pc-camera:0", 1, 1)
        first = SemanticEventJob("e1", "pc-camera:0", "pc-camera", "s", (frame,), 1, 2)
        second = SemanticEventJob("e2", "pc-camera:0", "pc-camera", "s", (frame,), 2, 3)
        self.assertTrue(jobs.put(first))
        self.assertTrue(jobs.put(second))
        self.assertEqual(jobs.get(timeout=0).event_id, "e2")
        self.assertEqual(jobs.replaced_count, 1)

    def test_latest_event_queue_rejects_after_close(self):
        jobs = LatestEventJobQueue()
        jobs.close()
        frame = FramePacket(1, object(), "pc-camera:0", 1, 1)
        job = SemanticEventJob("e1", "pc-camera:0", "pc-camera", "s", (frame,), 1, 2)
        self.assertFalse(jobs.put(job))

    def test_semantic_worker_writes_event_and_cleans_frame(self):
        class FakeAnalyzer:
            def analyze(self, image_path, prompt):
                return VisionResult(
                    schema_version="deskbot.vision.result.v0",
                    adapter="fake",
                    source_path=str(image_path),
                    prompt=prompt,
                    image=ImageInfo("JPEG", "image/jpeg", 2, 2, 4),
                    summary="synthetic frame",
                    tags=["synthetic"],
                    findings=[],
                    errors=[],
                )

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            sink = JsonlEventSink(str(root / "events.jsonl"))
            worker = SemanticEventWorker(
                analyzer=FakeAnalyzer(),
                output_dir=str(root / "frames"),
                event_sink=sink,
                prompt="test prompt",
                device_id="pc-camera",
                session_id="session-1",
                encode=lambda frame: (b"jpeg", 2, 2),
            )
            worker.start()
            packet = FramePacket(1, object(), "pc-camera:0", 100, 10)
            self.assertTrue(worker.submit(SemanticEventJob("event-1", "pc-camera:0", "pc-camera", "session-1", (packet,), 100, 200)))
            worker.close()
            event = json.loads((root / "events.jsonl").read_text(encoding="utf-8"))
            self.assertEqual(event["type"], "vision.event")
            self.assertEqual(event["payload"]["name"], "vision.analysis.completed")
            self.assertEqual(event["payload"]["video"]["frames"][0]["frame_id"], 1)
            self.assertEqual(list((root / "frames").glob("*")), [])


if __name__ == "__main__":
    unittest.main()
