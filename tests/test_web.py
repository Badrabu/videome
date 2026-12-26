"""Local web UI tests. These do not make a live OpenRouter call."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from videome.web import VideomeApp, make_handler, parse_multipart, redact_secrets

PNG_1X1 = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000a49444154789c63000100000500010d0a2db40000000049454e44ae426082"
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _ffmpeg_clip(path: Path, color: str) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise unittest.SkipTest("ffmpeg is required for web export tests")
    path.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        [
            ffmpeg,
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s=720x1280:d=0.6",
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
        raise RuntimeError(result.stderr)


class WebUITests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = Path(tempfile.mkdtemp(prefix="videome-web-"))
        for name in ("characters", "assets", "briefs", "shots", "exports", "logs", "config"):
            (self.temp / name).mkdir()
        shutil.copy(REPO_ROOT / "config" / "settings.yaml", self.temp / "config" / "settings.yaml")
        self._old_key = os.environ.pop("OPENROUTER_API_KEY", None)
        self.app = VideomeApp(root=self.temp)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        if self._old_key is not None:
            os.environ["OPENROUTER_API_KEY"] = self._old_key
        shutil.rmtree(self.temp, ignore_errors=True)

    def test_homepage_and_state(self) -> None:
        html = urllib.request.urlopen(self.base + "/").read().decode("utf-8")
        self.assertIn("Videome", html)
        self.assertIn("Analyze input", html)
        state = self._json("GET", "/api/state")
        self.assertFalse(state["api_key_present"])
        self.assertEqual(state["api_key_env"], "OPENROUTER_API_KEY")
        self.assertEqual(state["assets"], [])

    def test_register_and_approve_character(self) -> None:
        image = self.temp / "assets" / "mina.png"
        image.write_bytes(PNG_1X1)
        registered = self._json(
            "POST",
            "/api/characters/register",
            {
                "name": "Mina",
                "kind": "character",
                "style_notes": "orange fox",
                "images": [str(image)],
                "views": ["front"],
            },
        )
        self.assertEqual(registered["character"]["name"], "Mina")
        self.assertFalse(registered["character"]["approved"])
        approved = self._json("POST", "/api/characters/approve", {"name": "Mina"})
        self.assertTrue(approved["character"]["approved"])
        listed = self._json("GET", "/api/state")
        self.assertEqual(listed["characters"][0]["name"], "Mina")
        self.assertTrue(listed["characters"][0]["approved"])

    def test_analyze_without_key_does_not_invent_a_brief(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as raised:
            self._json("POST", "/api/analyze", {"text": "Mina finds a lost star."})
        self.assertEqual(raised.exception.code, 400)
        body = json.loads(raised.exception.read().decode("utf-8"))
        self.assertIn("OPENROUTER_API_KEY", body["error"])
        self.assertTrue(body.get("needs_key"))
        self.assertFalse((self.temp / "briefs" / "content_brief.json").exists())

    def test_plan_review_and_export_without_live_calls(self) -> None:
        brief = {
            "input_type": "marketing_brief",
            "main_message": "Mina finds a lost star.",
            "key_points": ["kindness"],
            "beats": [
                {"index": 1, "summary": "Mina sees the star fall", "image_paths": []},
                {"index": 2, "summary": "Mina returns the star", "image_paths": []},
            ],
            "character_anchor_images": [],
            "animate_images": [],
            "style": "kids_book",
            "target_shot_count": 2,
            "target_duration_seconds": 10,
            "source_text": "Mina finds a lost star.",
            "image_paths": [],
        }
        (self.temp / "briefs" / "content_brief.json").write_text(
            json.dumps(brief, indent=2) + "\n", encoding="utf-8"
        )
        planned = self._json("POST", "/api/plan", {})
        self.assertGreaterEqual(len(planned["plan"]["shots"]), 2)

        for shot_id, color in (("shot-01", "red"), ("shot-02", "blue")):
            clip = self.temp / "shots" / shot_id / "clip.mp4"
            _ffmpeg_clip(clip, color)
            metadata = {
                "shot_id": shot_id,
                "prompt": shot_id,
                "model": "test-model",
                "cost_usd": 0.12,
                "clip_path": str(clip.resolve()),
                "approval_status": "pending",
                "locked": False,
            }
            (clip.parent / "metadata.json").write_text(
                json.dumps(metadata, indent=2) + "\n", encoding="utf-8"
            )

        self._json("POST", "/api/shots/approve", {"shot_id": "shot-01"})
        self._json("POST", "/api/shots/reject", {"shot_id": "shot-02", "regenerate": False})
        state = self._json("GET", "/api/state")
        statuses = {item["shot_id"]: item["approval_status"] for item in state["shots"]}
        self.assertEqual(statuses["shot-01"], "approved")
        self.assertEqual(statuses["shot-02"], "rejected")
        self.assertEqual([item["shot_id"] for item in state["sequence"]], ["shot-01"])
        self.assertTrue(state["costs"]["known"])

        exported = self._json("POST", "/api/export", {"crossfade": False})
        self.assertTrue((self.temp / "exports" / "reel.mp4").is_file())
        self.assertEqual(exported["summary"]["aspect_ratio"], "9:16")
        self.assertTrue(exported["state"]["reel_url"])

    def test_media_path_cannot_escape_project(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(self.base + "/media/../config/settings.yaml")
        self.assertEqual(raised.exception.code, 404)

    def test_redact_secrets_hides_key_and_bearer_tokens(self) -> None:
        os.environ["OPENROUTER_API_KEY"] = "sk-or-secret-value"
        try:
            cleaned = redact_secrets("failed with sk-or-secret-value and Bearer abc.def")
        finally:
            os.environ.pop("OPENROUTER_API_KEY", None)
        self.assertNotIn("sk-or-secret-value", cleaned)
        self.assertNotIn("abc.def", cleaned)
        self.assertIn("[redacted]", cleaned)

    def test_multipart_parser_reads_image_bytes(self) -> None:
        boundary = "----videome"
        body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="images"; filename="mina.png"\r\n'
            "Content-Type: image/png\r\n\r\n"
        ).encode("utf-8") + PNG_1X1 + f"\r\n--{boundary}--\r\n".encode("utf-8")
        files = parse_multipart(f"multipart/form-data; boundary={boundary}", body)
        self.assertEqual(files[0][0], "mina.png")
        self.assertEqual(files[0][1], PNG_1X1)

    def _json(self, method: str, path: str, payload: dict | None = None) -> dict:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json"} if payload is not None else {},
        )
        with urllib.request.urlopen(request) as response:
            return json.loads(response.read().decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
