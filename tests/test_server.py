import unittest
from unittest import mock

from videome import server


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

    def test_put_settings_rejects_bad_cost_limit(self):
        from fastapi import HTTPException

        with self.assertRaises(HTTPException):
            server.put_settings({"cost": {"max_per_project_usd": -5}})
        with self.assertRaises(HTTPException):
            server.put_settings({"cost": {"max_per_project_usd": "abc"}})

    def test_upload_music_rejects_empty_filename(self):
        from fastapi import HTTPException

        fake = mock.Mock(filename="")
        with self.assertRaises(HTTPException):
            server.upload_music(fake)


if __name__ == "__main__":
    unittest.main()
