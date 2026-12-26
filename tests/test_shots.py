"""Phase 2 tests that do not need a live OpenRouter key."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from videome.openrouter_client import MissingAPIKeyError, OpenRouterHTTPError
from videome.settings import load_settings
from videome.shots import ShotError, ShotRunner, build_video_payload, normalize_shot_spec

PNG_1X1 = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000a49444154789c63000100000500010d0a2db40000000049454e44ae426082"
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_tiny_mp4(path: Path) -> bytes:
    command = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=64x64:d=0.4",
        "-pix_fmt",
        "yuv420p",
        str(path),
    ]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(result.stderr)
    return path.read_bytes()


class FakeVideoClient:
    def __init__(self, clip_bytes: bytes):
        self.clip_bytes = clip_bytes
        self.submit_calls: list[tuple[dict, str]] = []
        self.submit_errors: list[Exception] = []
        self.poll_results: list[dict] = []
        self.logs: list[dict] = []
        self.key = "test-key"

    def api_key(self) -> str:
        if not self.key:
            raise MissingAPIKeyError("OpenRouter API key is not set. Generation was not attempted.")
        return self.key

    def submit_video(self, payload: dict, idempotency_key: str) -> dict:
        self.submit_calls.append((payload, idempotency_key))
        if self.submit_errors:
            raise self.submit_errors.pop(0)
        return {
            "id": "job-1",
            "polling_url": "https://openrouter.ai/api/v1/videos/job-1",
            "status": "pending",
        }

    def poll_video(self, polling_url: str) -> dict:
        if self.poll_results:
            return self.poll_results.pop(0)
        return {
            "id": "job-1",
            "status": "completed",
            "unsigned_urls": ["https://openrouter.ai/api/v1/videos/job-1/content?index=0"],
            "usage": {"cost": 0.12},
        }

    def download_video(self, content_url: str) -> bytes:
        return self.clip_bytes

    def log_video_generation(self, record: dict) -> None:
        self.logs.append(record)


class ShotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = Path(tempfile.mkdtemp(prefix="videome-shots-"))
        (self.temp / "shots").mkdir()
        (self.temp / "config").mkdir()
        (self.temp / "logs").mkdir()
        shutil.copy(REPO_ROOT / "config" / "settings.yaml", self.temp / "config" / "settings.yaml")
        self.image = self.temp / "frame.png"
        self.image.write_bytes(PNG_1X1)
        self.clip_bytes = _make_tiny_mp4(self.temp / "source.mp4")
        self.settings = load_settings(self.temp / "config" / "settings.yaml")
        self.client = FakeVideoClient(self.clip_bytes)
        self.runner = ShotRunner(
            root=self.temp,
            settings=self.settings,
            client=self.client,
            sleeper=lambda _seconds: None,
        )
        self._old_key = os.environ.pop("OPENROUTER_API_KEY", None)

    def tearDown(self) -> None:
        if self._old_key is not None:
            os.environ["OPENROUTER_API_KEY"] = self._old_key
        shutil.rmtree(self.temp, ignore_errors=True)

    def test_text_payload_uses_settings_defaults(self) -> None:
        spec = normalize_shot_spec({"prompt": "a fox walks", "shot_id": "s1"}, self.settings)
        payload = build_video_payload(spec)
        self.assertEqual(payload["model"], "alibaba/wan-3.0")
        self.assertEqual(payload["aspect_ratio"], "9:16")
        self.assertEqual(payload["resolution"], "720p")
        self.assertNotIn("input_references", payload)
        self.assertNotIn("frame_images", payload)
        self.assertEqual(spec["mode"], "text-to-video")

    def test_image_to_video_uses_frame_images(self) -> None:
        spec = normalize_shot_spec(
            {
                "prompt": "the fox turns",
                "first_frame": str(self.image),
                "last_frame": str(self.image),
            },
            self.settings,
        )
        payload = build_video_payload(spec)
        self.assertEqual(spec["mode"], "image-to-video")
        self.assertEqual(
            [item["frame_type"] for item in payload["frame_images"]],
            ["first_frame", "last_frame"],
        )
        self.assertNotIn("input_references", payload)

    def test_reference_payload_uses_input_references(self) -> None:
        spec = normalize_shot_spec(
            {"prompt": "the fox waves", "reference_images": [str(self.image)]},
            self.settings,
        )
        payload = build_video_payload(spec)
        self.assertEqual(spec["mode"], "reference-to-video")
        self.assertEqual(len(payload["input_references"]), 1)
        self.assertNotIn("frame_images", payload)

    def test_rejects_mixed_references_and_frames(self) -> None:
        with self.assertRaises(ShotError) as raised:
            normalize_shot_spec(
                {
                    "prompt": "mixed",
                    "reference_images": [str(self.image)],
                    "first_frame": str(self.image),
                },
                self.settings,
            )
        self.assertIn("Never mix reference images and frame images", str(raised.exception))

    def test_missing_key_does_not_submit_or_write_a_clip(self) -> None:
        runner = ShotRunner(root=self.temp, settings=self.settings, sleeper=lambda _s: None)
        with self.assertRaises(MissingAPIKeyError) as raised:
            runner.generate_shot({"prompt": "a fox walks", "shot_id": "no-key"})
        self.assertIn("OPENROUTER_API_KEY", str(raised.exception))
        self.assertIn("Generation was not attempted", str(raised.exception))
        self.assertFalse((self.temp / "shots" / "no-key" / "clip.mp4").exists())

    def test_mocked_success_saves_clip_metadata_and_last_frame(self) -> None:
        clip_path, metadata = self.runner.generate_shot(
            {"prompt": "a fox walks", "shot_id": "shot-ok"}
        )
        self.assertTrue(Path(clip_path).is_file())
        self.assertEqual(metadata["prompt"], "a fox walks")
        self.assertEqual(metadata["model"], "alibaba/wan-3.0")
        self.assertEqual(metadata["cost_usd"], 0.12)
        self.assertEqual(metadata["duration"], 5)
        self.assertEqual(metadata["resolution"], "720p")
        self.assertTrue(Path(metadata["last_frame_path"]).is_file())
        self.assertEqual(len(self.client.submit_calls), 1)
        self.assertTrue(self.client.submit_calls[0][1])
        self.assertEqual(self.client.logs[0]["cost_usd"], 0.12)
        saved = json.loads((self.temp / "shots" / "shot-ok" / "metadata.json").read_text())
        self.assertEqual(saved["job_id"], "job-1")
        self.assertEqual(saved["approval_status"], "pending")
        self.assertFalse(saved["locked"])

    def test_503_retries_with_the_same_idempotency_key(self) -> None:
        self.client.submit_errors.append(
            OpenRouterHTTPError(503, "OpenRouter HTTP 503: unavailable")
        )
        self.runner.generate_shot(
            {
                "prompt": "a fox walks",
                "shot_id": "shot-503",
                "idempotency_key": "same-key",
            }
        )
        self.assertEqual(len(self.client.submit_calls), 2)
        self.assertEqual(self.client.submit_calls[0][1], "same-key")
        self.assertEqual(self.client.submit_calls[1][1], "same-key")

    def test_402_without_retry_after_fails(self) -> None:
        self.client.submit_errors.append(
            OpenRouterHTTPError(402, "OpenRouter HTTP 402: Payment Required")
        )
        with self.assertRaises(Exception) as raised:
            self.runner.generate_shot({"prompt": "a fox walks", "shot_id": "shot-402"})
        self.assertIn("402", str(raised.exception))
        self.assertFalse((self.temp / "shots" / "shot-402" / "clip.mp4").exists())

    def test_429_retries_submit(self) -> None:
        self.client.submit_errors.append(
            OpenRouterHTTPError(429, "OpenRouter HTTP 429: rate limited", retry_after=0)
        )
        self.runner.generate_shot({"prompt": "a fox walks", "shot_id": "shot-429"})
        self.assertEqual(len(self.client.submit_calls), 2)


if __name__ == "__main__":
    unittest.main()
