"""Phase 4 analyzer tests. These do not make a live OpenRouter call."""

from __future__ import annotations

import copy
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from videome.analyzer import (
    Analyzer,
    AnalyzerError,
    normalize_content_brief,
    parse_brief_json,
    write_content_brief,
)
from videome.openrouter_client import MissingAPIKeyError
from videome.settings import load_settings

PNG_1X1 = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000a49444154789c63000100000500010d0a2db40000000049454e44ae426082"
)

REPO_ROOT = Path(__file__).resolve().parent.parent

VALID_BRIEF = {
    "input_type": "marketing_brief",
    "main_message": "Mina finds a lost star.",
    "key_points": ["kindness", "looking up"],
    "beats": [
        {"summary": "Mina sees the star fall", "image_paths": []},
        {"summary": "Mina returns the star", "image_paths": []},
    ],
    "character_anchor_images": [],
    "animate_images": [],
    "style": "kids_book",
    "target_shot_count": 4,
    "target_duration_seconds": 20,
}


class FakeChatClient:
    def __init__(self, text: str):
        self.text = text
        self.calls = []
        self.key = "test-key"

    def api_key(self) -> str:
        if not self.key:
            raise MissingAPIKeyError(
                "OpenRouter API key is not set. Generation was not attempted."
            )
        return self.key

    def complete_chat(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        return {
            "text": self.text,
            "model": "google/gemini-3.5-flash-lite",
            "cost_usd": 0.002,
        }


class AnalyzerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = Path(tempfile.mkdtemp(prefix="videome-analyzer-"))
        (self.temp / "briefs").mkdir()
        (self.temp / "config").mkdir()
        shutil.copy(REPO_ROOT / "config" / "settings.yaml", self.temp / "config" / "settings.yaml")
        self.settings = load_settings(self.temp / "config" / "settings.yaml")
        self.image = self.temp / "mina.png"
        self.image.write_bytes(PNG_1X1)
        self._old_key = os.environ.pop("OPENROUTER_API_KEY", None)

    def tearDown(self) -> None:
        if self._old_key is not None:
            os.environ["OPENROUTER_API_KEY"] = self._old_key
        shutil.rmtree(self.temp, ignore_errors=True)

    def test_parse_brief_json_strips_fences(self) -> None:
        parsed = parse_brief_json("```json\n" + json.dumps(VALID_BRIEF) + "\n```")
        self.assertEqual(parsed["style"], "kids_book")

    def test_normalize_and_write_brief(self) -> None:
        brief = normalize_content_brief(
            copy.deepcopy(VALID_BRIEF),
            source_text="Mina finds a lost star.",
            image_paths=[str(self.image.resolve())],
        )
        path = write_content_brief(brief, self.temp / "briefs" / "content_brief.json")
        saved = json.loads(Path(path).read_text(encoding="utf-8"))
        self.assertEqual(saved["main_message"], "Mina finds a lost star.")
        self.assertEqual(saved["style"], "kids_book")
        self.assertEqual(saved["target_shot_count"], 4)
        self.assertEqual(len(saved["beats"]), 2)

    def test_rejects_unknown_style(self) -> None:
        bad = copy.deepcopy(VALID_BRIEF)
        bad["style"] = "documentary"
        with self.assertRaises(AnalyzerError):
            normalize_content_brief(bad, source_text="x", image_paths=[])

    def test_rejects_unknown_image_path(self) -> None:
        bad = copy.deepcopy(VALID_BRIEF)
        bad["character_anchor_images"] = ["/tmp/not-provided.png"]
        with self.assertRaises(AnalyzerError):
            normalize_content_brief(
                bad,
                source_text="x",
                image_paths=[str(self.image.resolve())],
            )

    def test_analyze_without_key_does_not_write_a_fake_brief(self) -> None:
        analyzer = Analyzer(root=self.temp, settings=self.settings)
        output = self.temp / "briefs" / "content_brief.json"
        with self.assertRaises(MissingAPIKeyError) as raised:
            analyzer.analyze_input("A long article about foxes.", [str(self.image)])
        self.assertIn("OPENROUTER_API_KEY", str(raised.exception))
        self.assertIn("Generation was not attempted", str(raised.exception))
        self.assertFalse(output.exists())

    def test_mocked_llm_writes_content_brief(self) -> None:
        brief = copy.deepcopy(VALID_BRIEF)
        brief["character_anchor_images"] = [str(self.image.resolve())]
        brief["animate_images"] = [str(self.image.resolve())]
        brief["beats"][0]["image_paths"] = [str(self.image.resolve())]
        client = FakeChatClient(json.dumps(brief))
        analyzer = Analyzer(root=self.temp, settings=self.settings, client=client)
        path = analyzer.analyze_input(
            "Kids book marketing brief: Mina finds a lost star.",
            [str(self.image)],
        )
        saved = json.loads(Path(path).read_text(encoding="utf-8"))
        self.assertEqual(saved["style"], "kids_book")
        self.assertEqual(saved["character_anchor_images"], [str(self.image.resolve())])
        self.assertEqual(saved["model"], "google/gemini-3.5-flash-lite")
        self.assertEqual(saved["cost_usd"], 0.002)
        self.assertEqual(len(client.calls), 1)

    def test_empty_text_is_rejected(self) -> None:
        analyzer = Analyzer(root=self.temp, settings=self.settings)
        with self.assertRaises(AnalyzerError):
            analyzer.analyze_input("   ", [])

    def test_reasoning_text_around_json_and_beat_timing_preserved(self) -> None:
        brief = copy.deepcopy(VALID_BRIEF)
        brief["beats"] = [
            {"index": i, "summary": f"Beat {i}", "duration_seconds": i + 3, "characters": ["Elon"], "image_paths": []}
            for i in range(1, 6)
        ]
        brief["target_shot_count"] = 5
        brief["target_duration_seconds"] = 30
        raw_text = "Thinking through the script...\n" + json.dumps(brief) + "\nDone."
        parsed = parse_brief_json(raw_text)
        normalized = normalize_content_brief(parsed, source_text="5 sections", image_paths=[])
        self.assertEqual(len(normalized["beats"]), 5)
        self.assertEqual(normalized["beats"][0]["duration_seconds"], 4)
        self.assertEqual(normalized["beats"][4]["duration_seconds"], 8)
        self.assertEqual(normalized["beats"][0]["characters"], ["Elon"])

    def test_large_png_compressed_for_llm(self) -> None:
        from PIL import Image
        from videome.openrouter_client import image_data_payload

        big = self.temp / "big.png"
        Image.new("RGBA", (2048, 2048), (200, 120, 60, 255)).save(big, format="PNG")
        payload = image_data_payload(big, max_edge=1024, flatten_to_jpeg=True)
        url = payload["image_url"]["url"]
        self.assertTrue(url.startswith("data:image/jpeg;base64,"))
        self.assertLess(len(url), 250_000)


if __name__ == "__main__":
    unittest.main()
