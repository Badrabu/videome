import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from videome import server
from videome.planner import ShotPlanner
from videome.settings import DEFAULT_SETTINGS_PATH, OVERRIDES_PATH, load_settings
from videome.shots import existing_shot_file


class OrchestratorTests(unittest.TestCase):
    def setUp(self):
        server._stop.clear()
        server._run.update(state="running", log=[], current=None)
        server._jobs.clear()
        self.approved = set()
        shots = [{"shot_id": f"s{i}", "kind": "video"} for i in (1, 2)]

        def gen(shot, prompt, regen):
            server._jobs[shot["shot_id"]] = {"state": "done"}

        gate = mock.Mock()
        gate.approve_shot.side_effect = lambda sid: self.approved.add(sid)
        gate.get_approved_sequence.side_effect = lambda: list(self.approved)
        patches = [
            mock.patch.object(server, "_plan_shots", return_value=shots),
            mock.patch.object(server, "_shot_meta", side_effect=lambda sid: {"approval_status": "approved"} if sid in self.approved else None),
            mock.patch.object(server, "_generate", side_effect=gen),
            mock.patch.object(server, "ReviewGate", return_value=gate),
            mock.patch.object(server, "_export", return_value={"reel_path": "r.mp4"}),
            mock.patch.object(server, "_spent", return_value=0.0),
            mock.patch.object(server, "load_settings", return_value={"cost": {"max_per_project_usd": 5}}),
        ]
        for p in patches:
            p.start(); self.addCleanup(p.stop)

    def test_auto_approve_runs_all_and_exports(self):
        server._orchestrate({"auto_approve": True})
        self.assertEqual(server._run["state"], "done")
        self.assertEqual(self.approved, {"s1", "s2"})

    def test_cost_limit_stops_run(self):
        with mock.patch.object(server, "_spent", return_value=9.0):
            server._orchestrate({"auto_approve": True})
        self.assertEqual(server._run["state"], "error")
        self.assertEqual(self.approved, set())

    def test_stop_flag(self):
        server._stop.set()
        server._orchestrate({"auto_approve": True})
        self.assertEqual(server._run["state"], "stopped")

    def test_video_models_exclude_upscalers(self):
        server._model_cache.clear()
        data = {"data": [{"id": "a/wan"}, {"id": "b/video-upscale"}]}
        with mock.patch.object(server, "_fetch", return_value=data):
            ids = [m["id"] for m in server.list_models("video")]
        self.assertEqual(ids, ["a/wan"])
        server._model_cache.clear()

    def test_project_settings_path_applies_ui_overrides(self):
        original = OVERRIDES_PATH.read_text(encoding="utf-8") if OVERRIDES_PATH.is_file() else None
        try:
            OVERRIDES_PATH.write_text(
                json.dumps({"models": {"video": "test/override-video"}}),
                encoding="utf-8",
            )
            self.assertEqual(load_settings()["models"]["video"], "test/override-video")
            self.assertEqual(
                load_settings(DEFAULT_SETTINGS_PATH)["models"]["video"],
                "test/override-video",
            )
            self.assertEqual(ShotPlanner().settings["models"]["video"], "test/override-video")
        finally:
            if original is None:
                OVERRIDES_PATH.unlink(missing_ok=True)
            else:
                OVERRIDES_PATH.write_text(original, encoding="utf-8")

    def test_new_plan_clears_previous_shot_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            shots = root / "shots"
            marker = shots / "shot-temp-clear"
            marker.mkdir(parents=True)
            (marker / "clip.mp4").write_bytes(b"old")
            (shots / ".gitkeep").touch()
            server._jobs["shot-temp-clear"] = {"state": "done"}
            with mock.patch.object(server, "PROJECT_ROOT", root):
                server._clear_generated_shots()
            self.assertFalse(marker.exists())
            self.assertTrue((shots / ".gitkeep").is_file())
            self.assertEqual(server._jobs, {})

    def test_existing_shot_file_falls_back_to_local_clip(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            clip = root / "shots" / "shot-01" / "clip.mp4"
            clip.parent.mkdir(parents=True)
            clip.write_bytes(b"local-clip")
            found = existing_shot_file(
                root,
                "shot-01",
                "/old-machine/videome/shots/shot-01/clip.mp4",
                "clip.mp4",
            )
            self.assertEqual(found, clip)


if __name__ == "__main__":
    unittest.main()
