import unittest
from unittest import mock

from videome.pipeline import PipelineError, run_pipeline

PLAN = [
    {"shot_id": "shot-01", "kind": "video", "model": "m", "prompt": "a",
     "duration": 4, "chain_to_next": True},
    {"shot_id": "shot-02", "kind": "video", "model": "m", "prompt": "b",
     "duration": 4, "chain_from_previous": True},
    {"shot_id": "view-x-front", "kind": "image"},
]


class Fakes:
    def __init__(self, cost=1.0):
        self.specs = []
        self.cost = cost
        self.analyzer = mock.Mock()
        self.analyzer.analyze_input.return_value = "briefs/content_brief.json"
        self.planner = mock.Mock()
        self.planner.plan_shots.return_value = PLAN
        self.vault = mock.Mock()
        self.vault.list_entries.return_value = []
        self.runner = mock.Mock()
        self.runner.generate_shot.side_effect = self._gen
        self.gate = mock.Mock()
        self.gate.approve_shot.side_effect = lambda sid: {
            "shot_id": sid, "approval_status": "approved", "job_id": sid,
            "last_frame_path": f"/f/{sid}.png"}
        self.assembler = mock.Mock()
        self.assembler.assemble_reel.return_value = {"reel": "r.mp4"}

    def _gen(self, spec):
        self.specs.append(spec)
        return "c.mp4", {"shot_id": spec["shot_id"], "job_id": spec["shot_id"],
                         "cost_usd": self.cost, "last_frame_path": f"/f/{spec['shot_id']}.png"}

    def kw(self, **extra):
        return dict(analyzer=self.analyzer, planner=self.planner, runner=self.runner,
                    gate=self.gate, vault=self.vault, assembler=self.assembler,
                    log=lambda *_: None, **extra)


class PipelineTests(unittest.TestCase):
    def test_dry_run_spends_nothing(self):
        f = Fakes()
        out = run_pipeline("t", dry_run=True, **f.kw())
        self.assertEqual(out["planned_shots"], 2)
        f.runner.generate_shot.assert_not_called()

    def test_full_run_chains_last_frame_and_skips_image_shots(self):
        f = Fakes()
        out = run_pipeline("t", auto_approve=True, max_cost_usd=10, **f.kw())
        self.assertEqual(out["approved_shots"], ["shot-01", "shot-02"])
        self.assertEqual(f.specs[1]["first_frame"], "/f/shot-01.png")
        self.assertEqual(out["total_cost_usd"], 2.0)
        f.assembler.assemble_reel.assert_called_once()

    def test_cost_cap_stops_run(self):
        f = Fakes(cost=5.0)
        with self.assertRaises(PipelineError):
            run_pipeline("t", auto_approve=True, max_cost_usd=3, **f.kw())
        self.assertEqual(len(f.specs), 1)


if __name__ == "__main__":
    unittest.main()
