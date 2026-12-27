"""Phase 6 assembler tests. Sample clips are made locally with FFmpeg."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from videome.assembler import Assembler, AssemblerError
from videome.openrouter_client import MissingAPIKeyError
from videome.review import ReviewGate
from videome.settings import load_settings

REPO_ROOT = Path(__file__).resolve().parent.parent


def _ffmpeg_clip(path: Path, color: str, seconds: float = 1.0) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise unittest.SkipTest("ffmpeg is required for assembler tests")
    path.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        [
            ffmpeg,
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s=720x1280:d={seconds}",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr)


def _ffmpeg_tone(path: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    result = subprocess.run(
        [
            ffmpeg,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr)


def _probe(path: Path) -> dict:
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-show_entries",
            "format=duration",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout)


class FakeSpeechClient:
    def __init__(self, audio_bytes: bytes):
        self.audio_bytes = audio_bytes
        self.calls = []
        self.key = "test-key"

    def api_key(self) -> str:
        if not self.key:
            raise MissingAPIKeyError(
                "OpenRouter API key is not set. Generation was not attempted."
            )
        return self.key

    def synthesize_speech(self, text, **kwargs):
        self.calls.append(text)
        return {
            "audio_bytes": self.audio_bytes,
            "model": "mistralai/voxtral-mini-tts-2603",
            "cost_usd": 0.01,
            "voice": "en_paul_neutral",
        }


class AssemblerTests(unittest.TestCase):
    def setUp(self) -> None:
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("ffmpeg and ffprobe are required")
        self.temp = Path(tempfile.mkdtemp(prefix="videome-assembler-"))
        (self.temp / "shots").mkdir()
        (self.temp / "exports").mkdir()
        (self.temp / "briefs").mkdir()
        (self.temp / "config").mkdir()
        shutil.copy(REPO_ROOT / "config" / "settings.yaml", self.temp / "config" / "settings.yaml")
        self.settings = load_settings(self.temp / "config" / "settings.yaml")
        self.review = ReviewGate(root=self.temp)
        self.assembler = Assembler(
            root=self.temp,
            settings=self.settings,
            review=self.review,
        )
        self._old_key = os.environ.pop("OPENROUTER_API_KEY", None)
        self._write_shot("shot-a", "red", approved=True, cost=0.11, model="alibaba/wan-3.0")
        self._write_shot("shot-b", "blue", approved=True, cost=0.22, model="alibaba/happywan")
        self._write_shot("shot-c", "green", approved=False, cost=0.99, model="alibaba/wan-3.0")

    def tearDown(self) -> None:
        if self._old_key is not None:
            os.environ["OPENROUTER_API_KEY"] = self._old_key
        shutil.rmtree(self.temp, ignore_errors=True)

    def _write_shot(
        self,
        shot_id: str,
        color: str,
        *,
        approved: bool,
        cost: float,
        model: str,
    ) -> None:
        shot_dir = self.temp / "shots" / shot_id
        clip = shot_dir / "clip.mp4"
        _ffmpeg_clip(clip, color)
        last_frame = shot_dir / "last_frame.png"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-sseof",
                "-0.1",
                "-i",
                str(clip),
                "-frames:v",
                "1",
                str(last_frame),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        metadata = {
            "shot_id": shot_id,
            "prompt": f"{color} frame",
            "model": model,
            "cost_usd": cost,
            "duration": 1,
            "clip_path": str(clip.resolve()),
            "last_frame_path": str(last_frame.resolve()),
            "approval_status": "approved" if approved else "rejected",
            "locked": approved,
        }
        (shot_dir / "metadata.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
        if approved:
            self.review.approve_shot(shot_id)

    def test_assembles_only_approved_shots_into_vertical_reel(self) -> None:
        summary = self.assembler.assemble_reel(chain_frames=True)
        reel = Path(summary["reel_path"])
        self.assertTrue(reel.is_file())
        probe = _probe(reel)
        stream = probe["streams"][0]
        self.assertEqual(stream["width"], 720)
        self.assertEqual(stream["height"], 1280)
        self.assertEqual([item["shot_id"] for item in summary["shot_list"]], ["shot-a", "shot-b"])
        self.assertEqual(summary["models_used"], ["alibaba/wan-3.0", "alibaba/happywan"])
        self.assertEqual(summary["total_cost_usd"], 0.33)
        self.assertEqual(len(summary["chained"]), 1)
        self.assertTrue((self.temp / "exports" / "project_summary.json").is_file())
        self.assertFalse((self.temp / "logs" / "generations.jsonl").exists())

    def test_crossfade_and_long_version(self) -> None:
        summary = self.assembler.assemble_reel(crossfade=True, chain_frames=False, long_version=True)
        reel = _probe(Path(summary["reel_path"]))
        long_cut = _probe(Path(summary["long_path"]))
        self.assertLess(float(reel["format"]["duration"]), float(long_cut["format"]["duration"]))
        self.assertEqual(long_cut["streams"][0]["width"], 720)
        self.assertEqual(long_cut["streams"][0]["height"], 1280)

    def test_local_music_is_mixed(self) -> None:
        music = self.temp / "music.wav"
        _ffmpeg_tone(music)
        summary = self.assembler.assemble_reel(chain_frames=False, music_path=music)
        probe = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "a:0",
                "-show_entries",
                "stream=codec_type",
                "-of",
                "csv=p=0",
                summary["reel_path"],
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(probe.stdout.strip(), "audio")
        self.assertEqual(summary["music_path"], str(music.resolve()))

    def test_voiceover_without_key_does_not_fake_audio(self) -> None:
        with self.assertRaises(MissingAPIKeyError) as raised:
            self.assembler.assemble_reel(voiceover=True, chain_frames=False)
        self.assertIn("OPENROUTER_API_KEY", str(raised.exception))
        self.assertFalse((self.temp / "exports" / "voiceover.mp3").exists())
        self.assertFalse((self.temp / "exports" / "reel.mp4").exists())

    def test_mocked_voiceover_uses_brief_text(self) -> None:
        brief = {
            "main_message": "Mina finds a lost star.",
            "key_points": ["kindness"],
        }
        (self.temp / "briefs" / "content_brief.json").write_text(
            json.dumps(brief), encoding="utf-8"
        )
        tone = self.temp / "voice.mp3"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=660:duration=1",
                str(tone),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        client = FakeSpeechClient(tone.read_bytes())
        assembler = Assembler(
            root=self.temp,
            settings=self.settings,
            client=client,
            review=self.review,
        )
        summary = assembler.assemble_reel(voiceover=True, chain_frames=False)
        self.assertEqual(client.calls, ["Mina finds a lost star. kindness"])
        self.assertTrue((self.temp / "exports" / "voiceover.mp3").is_file())
        self.assertIn("mistralai/voxtral-mini-tts-2603", summary["models_used"])
        self.assertEqual(summary["total_cost_usd"], 0.34)

    def test_assembles_when_metadata_clip_path_is_stale(self) -> None:
        for shot_id in ("shot-a", "shot-b"):
            meta_path = self.temp / "shots" / shot_id / "metadata.json"
            metadata = json.loads(meta_path.read_text(encoding="utf-8"))
            metadata["clip_path"] = f"/old-machine/videome/shots/{shot_id}/clip.mp4"
            metadata["last_frame_path"] = f"/old-machine/videome/shots/{shot_id}/last_frame.png"
            meta_path.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
        summary = self.assembler.assemble_reel(chain_frames=True)
        self.assertTrue(Path(summary["reel_path"]).is_file())
        self.assertEqual([item["shot_id"] for item in summary["shot_list"]], ["shot-a", "shot-b"])

    def test_empty_sequence_is_rejected(self) -> None:
        empty = Path(tempfile.mkdtemp(prefix="videome-empty-"))
        try:
            (empty / "shots").mkdir()
            (empty / "config").mkdir()
            shutil.copy(REPO_ROOT / "config" / "settings.yaml", empty / "config" / "settings.yaml")
            assembler = Assembler(root=empty, settings=load_settings(empty / "config" / "settings.yaml"))
            with self.assertRaises(AssemblerError):
                assembler.assemble_reel()
        finally:
            shutil.rmtree(empty, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
