import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from videome.hyperframes import (
    HyperFramesError,
    build_hyperframes_html,
    check_engines,
    export_hyperframes,
)
from videome.review import ReviewGate
from videome import server


class HyperFramesTests(unittest.TestCase):
    def test_build_html_has_contract_and_escapes_text(self):
        doc = build_hyperframes_html(
            width=720,
            height=1280,
            fps=24,
            total_duration=8.0,
            clips=[
                {"src": "assets/00-s1.mp4", "start": 0.0, "duration": 4.0, "caption": "A < B"},
                {"src": "assets/01-s2.mp4", "start": 4.0, "duration": 4.0, "caption": "C & D"},
            ],
            title='Hello "World"',
            outro="Follow us",
            show_captions=True,
            theme_name="playful",
        )
        self.assertIn('data-composition-id="main"', doc)
        self.assertIn('data-width="720"', doc)
        self.assertIn('data-height="1280"', doc)
        self.assertIn('data-duration="8.00"', doc)
        self.assertIn('window.__timelines["main"]', doc)
        self.assertIn("A &lt; B", doc)
        self.assertIn("C &amp; D", doc)
        self.assertIn("Hello &quot;World&quot;", doc)
        self.assertIn("Follow us", doc)
        self.assertIn('id="cap-0" class="clip caption-wrap" data-start="0.00" data-duration="3.85" data-track-index="3" data-track-kind="captions"', doc)
        self.assertIn('id="cap-1" class="clip caption-wrap" data-start="4.00" data-duration="2.10" data-track-index="3" data-track-kind="captions"', doc)
        self.assertIn('id="outro-card" class="clip outro-overlay" data-start="6.20" data-duration="1.80"', doc)
        self.assertIn("window.addEventListener(\"resize\", fit)", doc)
        self.assertNotIn("requestAnimationFrame", doc)
        self.assertNotIn("performance.now", doc)

    def test_export_packages_approved_shots_and_reports_missing_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            (root / "config" / "settings.yaml").write_text(
                "\n".join(
                    [
                        "openrouter:",
                        "  api_key_env: OPENROUTER_API_KEY",
                        "  base_url: https://openrouter.ai/api/v1",
                        "models:",
                        "  llm: m1",
                        "  image: m2",
                        "  video: m3",
                        "assembly:",
                        "  width: 720",
                        "  height: 1280",
                        "  fps: 24",
                    ]
                ),
                encoding="utf-8",
            )
            (root / "briefs").mkdir()
            (root / "briefs" / "content_brief.json").write_text(
                json.dumps(
                    {
                        "main_message": "Fox bakes bread",
                        "beats": [{"index": 1, "summary": "Mixing dough"}],
                    }
                ),
                encoding="utf-8",
            )
            shot_dir = root / "shots" / "shot-01"
            shot_dir.mkdir(parents=True)
            clip = shot_dir / "clip.mp4"
            clip.write_bytes(b"fake-mp4")
            (shot_dir / "metadata.json").write_text(
                json.dumps(
                    {
                        "shot_id": "shot-01",
                        "clip_path": str(clip),
                        "duration": 4,
                        "approval_status": "approved",
                        "locked": True,
                    }
                ),
                encoding="utf-8",
            )
            (root / "shots" / "sequence.json").write_text(
                json.dumps(["shot-01"]), encoding="utf-8"
            )

            with mock.patch("videome.hyperframes.shutil.which", return_value=None):
                result = export_hyperframes(
                    root=root,
                    outro="Subscribe!",
                    render=True,
                    review=ReviewGate(root=root),
                )

            self.assertFalse(result["rendered"])
            self.assertIn("not installed", result["render_error"])
            index_path = Path(result["index_html"])
            self.assertTrue(index_path.is_file())
            html_text = index_path.read_text(encoding="utf-8")
            self.assertIn("Fox bakes bread", html_text)
            self.assertIn("Mixing dough", html_text)
            self.assertIn("Subscribe!", html_text)
            self.assertTrue((root / "exports" / "hyperframes" / "assets" / "00-shot-01.mp4").is_file())

    def test_export_errors_without_approved_shots(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            (root / "config" / "settings.yaml").write_text(
                "openrouter:\n  api_key_env: K\n  base_url: https://openrouter.ai/api/v1\n"
                "models:\n  llm: a\n  image: b\n  video: c\n",
                encoding="utf-8",
            )
            (root / "shots").mkdir()
            with self.assertRaises(HyperFramesError):
                export_hyperframes(root=root, review=ReviewGate(root=root))

    def test_check_engines_and_server_endpoints(self):
        st = check_engines()
        self.assertIn("ffmpeg", st)
        self.assertIn("node", st)
        self.assertIn("hyperframes", st)
        self.assertEqual(server.engines_status().keys(), st.keys())
        export_st = server.export_status()
        self.assertIn("ffmpeg_reel_url", export_st)
        self.assertIn("hyperframes_html_url", export_st)


if __name__ == "__main__":
    unittest.main()
