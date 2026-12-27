"""Phase 3 review-gate tests. These do not call OpenRouter."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from videome.openrouter_client import MissingAPIKeyError
from videome.review import ReviewError, ReviewGate
from videome.settings import load_settings
from videome.shots import ShotRunner

REPO_ROOT = Path(__file__).resolve().parent.parent


class FakeVideoClient:
    def __init__(self, clip_bytes: bytes):
        self.clip_bytes = clip_bytes
        self.submit_calls = []
        self.key = "test-key"

    def api_key(self) -> str:
        if not self.key:
            raise MissingAPIKeyError(
                "OpenRouter API key is not set. Generation was not attempted."
            )
        return self.key

    def submit_video(self, payload: dict, idempotency_key: str) -> dict:
        self.submit_calls.append((payload, idempotency_key))
        return {
            "id": "job-regen",
            "polling_url": "https://openrouter.ai/api/v1/videos/job-regen",
            "status": "pending",
        }

    def poll_video(self, polling_url: str) -> dict:
        return {
            "id": "job-regen",
            "status": "completed",
            "unsigned_urls": [
                "https://openrouter.ai/api/v1/videos/job-regen/content?index=0"
            ],
            "usage": {"cost": 0.2},
        }

    def download_video(self, content_url: str) -> bytes:
        return self.clip_bytes

    def log_video_generation(self, record: dict) -> None:
        return None


class ReviewTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = Path(tempfile.mkdtemp(prefix="videome-review-"))
        (self.temp / "shots").mkdir()
        (self.temp / "config").mkdir()
        shutil.copy(REPO_ROOT / "config" / "settings.yaml", self.temp / "config" / "settings.yaml")
        self.settings = load_settings(self.temp / "config" / "settings.yaml")
        self._old_key = os.environ.pop("OPENROUTER_API_KEY", None)
        self.output: list[str] = []

    def tearDown(self) -> None:
        if self._old_key is not None:
            os.environ["OPENROUTER_API_KEY"] = self._old_key
        shutil.rmtree(self.temp, ignore_errors=True)

    def test_show_approve_and_lock_sequence(self) -> None:
        self._write_fixture_shot("shot-a", prompt="fox walks", cost=0.11)
        gate = self._gate()
        shown = gate.show_shot("shot-a")
        self.assertEqual(shown["approval_status"], "pending")
        self.assertTrue(any(line.startswith("Clip:") for line in self.output))
        self.assertTrue(any(line == "Prompt: fox walks" for line in self.output))
        self.assertTrue(any(line == "Cost: 0.11" for line in self.output))

        approved = gate.approve_shot("shot-a")
        self.assertEqual(approved["approval_status"], "approved")
        self.assertTrue(approved["locked"])
        sequence = gate.get_approved_sequence()
        self.assertEqual([item["shot_id"] for item in sequence], ["shot-a"])

    def test_reject_does_not_lock_into_sequence(self) -> None:
        self._write_fixture_shot("shot-b", prompt="fox sits", cost=0.09)
        gate = self._gate()
        rejected = gate.reject_shot("shot-b")
        self.assertEqual(rejected["approval_status"], "rejected")
        self.assertFalse(rejected["locked"])
        self.assertEqual(gate.get_approved_sequence(), [])

    def test_pending_shot_is_not_in_sequence(self) -> None:
        self._write_fixture_shot("shot-c", prompt="fox waits", cost=0.05)
        gate = self._gate()
        gate.approve_shot("shot-c")
        gate.reject_shot("shot-c")
        self.assertEqual(gate.get_approved_sequence(), [])

    def test_interactive_approve(self) -> None:
        self._write_fixture_shot("shot-d", prompt="fox looks", cost=0.07)
        answers = iter(["a"])
        gate = self._gate(reader=lambda _prompt: next(answers))
        result = gate.review_shot("shot-d")
        self.assertEqual(result["approval_status"], "approved")
        self.assertEqual(gate.get_approved_sequence()[0]["shot_id"], "shot-d")

    def test_reject_regenerate_without_key_does_not_fake_a_clip(self) -> None:
        self._write_fixture_shot("shot-e", prompt="fox runs", cost=0.08)
        original = (self.temp / "shots" / "shot-e" / "clip.mp4").read_bytes()
        gate = ReviewGate(root=self.temp, writer=self.output.append)
        with self.assertRaises(MissingAPIKeyError) as raised:
            gate.reject_shot("shot-e", prompt="fox runs faster", regenerate=True)
        self.assertIn("OPENROUTER_API_KEY", str(raised.exception))
        self.assertIn("Generation was not attempted", str(raised.exception))
        self.assertEqual(
            (self.temp / "shots" / "shot-e" / "clip.mp4").read_bytes(),
            original,
        )
        metadata = json.loads(
            (self.temp / "shots" / "shot-e" / "metadata.json").read_text(encoding="utf-8")
        )
        self.assertEqual(metadata["approval_status"], "rejected")
        self.assertFalse((self.temp / "shots" / "shot-e" / "attempts").exists())

    def test_reject_regenerate_with_mocked_runner_keeps_anchors(self) -> None:
        anchor = self.temp / "mina-front.png"
        anchor.write_bytes(
            bytes.fromhex(
                "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
                "0000000a49444154789c63000100000500010d0a2db40000000049454e44ae426082"
            )
        )
        self._write_fixture_shot(
            "shot-f",
            prompt="fox waves",
            cost=0.08,
            references=[str(anchor)],
        )
        clip_bytes = b"mocked-regenerated-clip"
        # Last-frame extraction needs a real mp4; reuse the fixture clip bytes.
        fixture_clip = (self.temp / "shots" / "shot-f" / "clip.mp4").read_bytes()
        client = FakeVideoClient(fixture_clip)
        runner = ShotRunner(
            root=self.temp,
            settings=self.settings,
            client=client,
            sleeper=lambda _s: None,
        )
        gate = ReviewGate(root=self.temp, runner=runner, writer=self.output.append)
        result = gate.reject_shot(
            "shot-f",
            prompt="fox waves slowly",
            regenerate=True,
        )
        self.assertEqual(result["approval_status"], "pending")
        self.assertFalse(result["locked"])
        self.assertEqual(result["prompt"], "fox waves slowly")
        self.assertEqual(result["references_used"], [str(anchor)])
        self.assertEqual(client.submit_calls[0][0]["prompt"], "fox waves slowly")
        self.assertTrue((self.temp / "shots" / "shot-f" / "attempts" / "01" / "clip.mp4").is_file())
        self.assertEqual(gate.get_approved_sequence(), [])
        # clip_bytes is unused except to show this path is a mock, not a live call.
        self.assertTrue(clip_bytes)

    def test_missing_shot(self) -> None:
        with self.assertRaises(ReviewError):
            self._gate().approve_shot("missing")

    def test_approve_uses_local_clip_when_metadata_path_is_stale(self) -> None:
        self._write_fixture_shot("shot-stale", prompt="fox walks", cost=0.11)
        meta_path = self.temp / "shots" / "shot-stale" / "metadata.json"
        metadata = json.loads(meta_path.read_text(encoding="utf-8"))
        metadata["clip_path"] = "/old-machine/videome/shots/shot-stale/clip.mp4"
        meta_path.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
        approved = self._gate().approve_shot("shot-stale")
        self.assertEqual(approved["approval_status"], "approved")
        self.assertTrue(Path(approved["clip_path"]).is_file())

    def _gate(self, reader=input) -> ReviewGate:
        return ReviewGate(root=self.temp, reader=reader, writer=self.output.append)

    def _write_fixture_shot(
        self,
        shot_id: str,
        *,
        prompt: str,
        cost: float,
        references: list[str] | None = None,
    ) -> None:
        shot_dir = self.temp / "shots" / shot_id
        shot_dir.mkdir(parents=True)
        clip_path = shot_dir / "clip.mp4"
        self._write_tiny_mp4(clip_path)
        metadata = {
            "shot_id": shot_id,
            "prompt": prompt,
            "model": "alibaba/wan-3.0",
            "cost_usd": cost,
            "references_used": references or [],
            "first_frame": None,
            "last_frame_input": None,
            "duration": 5,
            "resolution": "720p",
            "aspect_ratio": "9:16",
            "generate_audio": False,
            "clip_path": str(clip_path.resolve()),
            "approval_status": "pending",
            "locked": False,
        }
        (shot_dir / "metadata.json").write_text(
            json.dumps(metadata, indent=2) + "\n", encoding="utf-8"
        )

    def _write_tiny_mp4(self, path: Path) -> None:
        import subprocess

        result = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:s=64x64:d=0.4",
                "-pix_fmt",
                "yuv420p",
                str(path),
            ],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise RuntimeError(result.stderr)


if __name__ == "__main__":
    unittest.main()
