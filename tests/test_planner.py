"""Phase 5 planner tests. These do not make a live OpenRouter call."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from videome.planner import PlannerError, ShotPlanner, route_model
from videome.settings import load_settings
from videome.vault import Vault

PNG_1X1 = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000a49444154789c63000100000500010d0a2db40000000049454e44ae426082"
)

REPO_ROOT = Path(__file__).resolve().parent.parent


class PlannerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = Path(tempfile.mkdtemp(prefix="videome-planner-"))
        (self.temp / "characters").mkdir()
        (self.temp / "assets").mkdir()
        (self.temp / "briefs").mkdir()
        (self.temp / "shots").mkdir()
        (self.temp / "config").mkdir()
        shutil.copy(REPO_ROOT / "config" / "settings.yaml", self.temp / "config" / "settings.yaml")
        self.settings = load_settings(self.temp / "config" / "settings.yaml")
        self.mina = self.temp / "mina.png"
        self.mina_side = self.temp / "mina-side.png"
        self.mina_three = self.temp / "mina-three.png"
        self.garden = self.temp / "garden.png"
        for path in (self.mina, self.mina_side, self.mina_three, self.garden):
            path.write_bytes(PNG_1X1)
        self.vault = Vault(root=self.temp, settings=self.settings)
        self.planner = ShotPlanner(root=self.temp, settings=self.settings, vault=self.vault)
        self._old_key = os.environ.pop("OPENROUTER_API_KEY", None)

    def tearDown(self) -> None:
        if self._old_key is not None:
            os.environ["OPENROUTER_API_KEY"] = self._old_key
        shutil.rmtree(self.temp, ignore_errors=True)

    def _brief(self, **overrides) -> dict:
        brief = {
            "input_type": "marketing_brief",
            "main_message": "Mina finds a lost star.",
            "key_points": ["kindness"],
            "beats": [
                {
                    "index": 1,
                    "summary": "Mina sees the star fall",
                    "image_paths": [str(self.garden.resolve())],
                },
                {
                    "index": 2,
                    "summary": "Mina returns the star",
                    "image_paths": [],
                },
            ],
            "character_anchor_images": [str(self.mina.resolve())],
            "animate_images": [str(self.garden.resolve())],
            "style": "kids_book",
            "target_shot_count": 2,
            "target_duration_seconds": 10,
            "image_paths": [str(self.mina.resolve()), str(self.garden.resolve())],
        }
        brief.update(overrides)
        return brief

    def test_router_rules(self) -> None:
        missing = route_model(
            missing_view=True,
            animate_image=False,
            needs_consistency=True,
            high_motion=False,
            settings=self.settings,
        )
        self.assertEqual(missing["model"], self.settings["models"]["image"])
        self.assertEqual(missing["mode"], "image")

        animate = route_model(
            missing_view=False,
            animate_image=True,
            needs_consistency=False,
            high_motion=False,
            settings=self.settings,
        )
        self.assertEqual(animate["mode"], "image-to-video")
        self.assertEqual(animate["model"], self.settings["models"]["video"])

        consistent = route_model(
            missing_view=False,
            animate_image=False,
            needs_consistency=True,
            high_motion=False,
            settings=self.settings,
        )
        self.assertEqual(consistent["mode"], "reference-to-video")
        self.assertEqual(consistent["model"], self.settings["models"]["video"])

        motion = route_model(
            missing_view=False,
            animate_image=False,
            needs_consistency=True,
            high_motion=True,
            settings=self.settings,
        )
        self.assertEqual(motion["model"], self.settings["models"]["video_strong"])

    def test_plan_injects_vault_anchors_and_routes_beats(self) -> None:
        self.vault.register(
            "Mina",
            [self.mina],
            style_notes="orange fox, green scarf",
            views=["front"],
        )
        shots = self.planner.plan_shots(self._brief())
        image_shots = [shot for shot in shots if shot["kind"] == "image"]
        video_shots = [shot for shot in shots if shot["kind"] == "video"]

        self.assertEqual([shot["view"] for shot in image_shots], ["side", "three_quarter"])
        for shot in image_shots:
            self.assertEqual(shot["model"], self.settings["models"]["image"])
            self.assertEqual(shot["route"], "missing_view")
            self.assertTrue(shot["reference_images"])

        self.assertEqual(len(video_shots), 2)
        animate = video_shots[0]
        self.assertEqual(animate["route"], "animate_image")
        self.assertEqual(animate["mode"], "image-to-video")
        self.assertEqual(animate["first_frame"], str(self.garden.resolve()))
        self.assertEqual(animate["reference_images"], [])
        self.assertEqual(animate["aspect_ratio"], "9:16")
        self.assertEqual(animate["resolution"], "720p")
        self.assertEqual(animate["duration"], 5)
        self.assertIn("Camera:", animate["prompt"])

        consistent = video_shots[1]
        self.assertEqual(consistent["route"], "consistent_scene")
        self.assertEqual(consistent["character_references"], ["Mina"])
        self.assertEqual(
            consistent["reference_images"],
            self.vault.get_character_references("Mina"),
        )
        self.assertIsNone(consistent["first_frame"])
        self.assertFalse(consistent["chain_from_previous"])
        self.assertFalse(
            bool(consistent["reference_images"]) and bool(consistent["first_frame"])
        )

        plan_path = self.temp / "briefs" / "shot_plan.json"
        saved = json.loads(plan_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["style"], "kids_book")
        self.assertEqual(len(saved["shots"]), len(shots))
        self.assertEqual(list((self.temp / "shots").iterdir()), [])

    def test_high_motion_uses_stronger_model(self) -> None:
        self.vault.register(
            "Mina",
            [self.mina, self.mina_side, self.mina_three],
            views=["front", "side", "three_quarter"],
        )
        brief = self._brief(
            beats=[
                {"summary": "Mina runs across the garden", "image_paths": []},
            ],
            animate_images=[],
            target_duration_seconds=6,
        )
        shots = self.planner.plan_shots(brief)
        video = [shot for shot in shots if shot["kind"] == "video"][0]
        self.assertTrue(video["high_motion"])
        self.assertEqual(video["model"], self.settings["models"]["video_strong"])
        self.assertEqual(video["reference_images"], self.vault.get_character_references("Mina"))

    def test_style_override_changes_camera(self) -> None:
        shots = self.planner.plan_shots(self._brief(character_anchor_images=[]), style="explainer")
        video = [shot for shot in shots if shot["kind"] == "video"][0]
        self.assertEqual(video["style"], "explainer")
        self.assertEqual(
            video["camera"],
            self.settings["style_presets"]["explainer"]["camera"],
        )

    def test_plan_without_key_does_not_generate(self) -> None:
        shots = self.planner.plan_shots(self._brief(character_anchor_images=[]))
        self.assertTrue(shots)
        self.assertFalse((self.temp / "logs" / "generations.jsonl").exists())
        self.assertEqual(list((self.temp / "shots").glob("**/*")), [])

    def test_text_shots_chain_when_references_are_absent(self) -> None:
        brief = self._brief(
            character_anchor_images=[],
            animate_images=[],
            beats=[
                {"summary": "A quiet garden at dusk", "image_paths": []},
                {"summary": "The star rests in the grass", "image_paths": []},
            ],
        )
        shots = self.planner.plan_shots(brief)
        video = [shot for shot in shots if shot["kind"] == "video"]
        self.assertFalse(video[0]["chain_from_previous"])
        self.assertTrue(video[1]["chain_from_previous"])
        self.assertEqual(video[1]["reference_images"], [])
        self.assertIsNone(video[1]["first_frame"])

    def test_missing_brief_is_rejected(self) -> None:
        with self.assertRaises(PlannerError):
            self.planner.plan_shots(self.temp / "briefs" / "missing.json")

    def test_module_interface_writes_default_plan(self) -> None:
        brief_path = self.temp / "briefs" / "content_brief.json"
        brief_path.write_text(json.dumps(self._brief(character_anchor_images=[])), encoding="utf-8")
        shots = ShotPlanner(root=self.temp, settings=self.settings).plan_shots(brief_path)
        self.assertGreaterEqual(len(shots), 2)
        self.assertTrue((self.temp / "briefs" / "shot_plan.json").is_file())

    def test_explicit_cast_empty_skips_auto_matched_characters(self) -> None:
        self.vault.register("Mina", [self.mina], views=["front"])
        brief = self._brief(
            main_message="Mina bakes bread",
            character_anchor_images=[],
            animate_images=[],
            beats=[{"summary": "Mina waves in the kitchen", "image_paths": []}],
        )
        shots = self.planner.plan_shots(brief, selected_characters=[])
        video = [shot for shot in shots if shot["kind"] == "video"]
        self.assertEqual(video[0]["character_references"], [])
        self.assertEqual(video[0]["reference_images"], [])

    def test_explicit_cast_picks_only_selected_library_entries(self) -> None:
        self.vault.register("Mina", [self.mina], views=["front"])
        self.vault.register("Kitchen", [self.garden], kind="anchor")
        brief = self._brief(
            main_message="Mina bakes bread",
            character_anchor_images=[],
            animate_images=[],
            beats=[{"summary": "A quiet pan across the room", "image_paths": []}],
        )
        shots = self.planner.plan_shots(brief, selected_characters=["kitchen"])
        video = [shot for shot in shots if shot["kind"] == "video"]
        self.assertEqual(video[0]["character_references"], ["Kitchen"])
        plan_json = json.loads((self.temp / "briefs" / "shot_plan.json").read_text())
        self.assertEqual(plan_json["selected_characters"], ["kitchen"])

    def test_per_beat_duration_and_characters_with_six_shots(self) -> None:
        self.vault.register("Mina", [self.mina], views=["front"])
        self.vault.register("Kitchen", [self.garden], kind="anchor")
        brief = self._brief(
            main_message="Six-part story",
            character_anchor_images=[],
            animate_images=[],
            beats=[
                {"summary": f"Scene {i}", "duration_seconds": 3 + (i % 4), "characters": ["Mina"] if i % 2 else ["Kitchen"], "image_paths": []}
                for i in range(1, 7)
            ],
            target_shot_count=6,
            target_duration_seconds=27,
        )
        shots = self.planner.plan_shots(brief, selected_characters=["mina", "kitchen"])
        video = [shot for shot in shots if shot["kind"] == "video"]
        self.assertEqual(len(video), 6)
        self.assertEqual([s["duration"] for s in video], [4, 5, 6, 3, 4, 5])
        self.assertEqual(video[0]["character_references"], ["Mina"])
        self.assertEqual(video[1]["character_references"], ["Kitchen"])

    def test_long_beats_auto_split_into_short_subshots(self) -> None:
        self.vault.register("Mina", [self.mina], views=["front"])
        brief = self._brief(
            main_message="Long explainer",
            character_anchor_images=[],
            animate_images=[],
            beats=[
                {"summary": "Intro hook", "duration_seconds": 25, "characters": ["Mina"], "image_paths": []},
                {"summary": "Deep dive", "duration_seconds": 50, "characters": [], "image_paths": []},
                {"summary": "Quick punchline", "duration_seconds": 8, "characters": [], "image_paths": []},
            ],
            target_shot_count=3,
            target_duration_seconds=83,
        )
        shots = self.planner.plan_shots(brief, selected_characters=["mina"])
        video = [s for s in shots if s["kind"] == "video"]
        # 25s -> 4 shots (sum 25), 50s -> 7 shots (sum 50), 8s -> 1 shot (unsplit)
        self.assertEqual(len(video), 12)
        self.assertEqual(sum(s["duration"] for s in video), 83)
        self.assertTrue(all(s["duration"] <= 8 for s in video))
        self.assertEqual(video[0]["sub_shot_index"], 1)
        self.assertEqual(video[0]["sub_shot_count"], 4)
        self.assertEqual(video[0]["character_references"], ["Mina"])
        self.assertEqual(video[3]["character_references"], ["Mina"])
        self.assertNotEqual(video[0]["camera"], video[1]["camera"])
        self.assertNotIn("sub_shot_index", video[-1])
        self.assertFalse(video[-1]["chain_to_next"])
        self.assertEqual(video[5]["character_references"], ["Mina"])
        self.assertFalse(video[5]["chain_from_previous"])

        # Without selected cast, split sub-shots chain seamlessly via last frame.
        no_cast = [s for s in self.planner.plan_shots(brief, selected_characters=[]) if s["kind"] == "video"]
        self.assertTrue(no_cast[5]["chain_from_previous"])
        self.assertTrue(no_cast[0]["chain_to_next"])


if __name__ == "__main__":
    unittest.main()
