"""End-to-end orchestration: input -> brief -> views -> plan -> shots -> review -> reel."""

from __future__ import annotations

import json
from pathlib import Path

from videome.analyzer import Analyzer
from videome.assembler import Assembler
from videome.review import ReviewGate
from videome.settings import load_settings
from videome.shots import ShotRunner, existing_shot_file
from videome.planner import ShotPlanner
from videome.vault import Vault


class PipelineError(RuntimeError):
    pass


def run_pipeline(
    text: str,
    image_paths: list[str] | None = None,
    *,
    style: str | None = None,
    auto_approve: bool = False,
    dry_run: bool = False,
    max_shots: int | None = None,
    max_cost_usd: float | None = None,
    export_options: dict | None = None,
    analyzer: Analyzer | None = None,
    planner: ShotPlanner | None = None,
    runner: ShotRunner | None = None,
    gate: ReviewGate | None = None,
    vault: Vault | None = None,
    assembler: Assembler | None = None,
    log=print,
) -> dict:
    """Run every phase. Stops before spending money when ``dry_run`` is set.

    Manual review is the default; ``auto_approve`` skips the prompt.
    A hard project cost cap is enforced between shots.
    """
    settings = load_settings()
    cost_cfg = settings.get("cost") or {}
    cap = max_cost_usd
    if cap is None and cost_cfg.get("max_per_project_usd") is not None:
        cap = float(cost_cfg["max_per_project_usd"])

    analyzer = analyzer or Analyzer()
    vault = vault or Vault()
    planner = planner or ShotPlanner()

    log("[1/5] Analyzing input")
    brief_path = analyzer.analyze_input(text, image_paths or [])

    if not dry_run:
        for entry in vault.list_entries():
            if (
                entry.get("kind") == "character"
                and 0 < len(entry.get("images") or []) <= 2
            ):
                log(f"[2/5] Filling missing views for {entry['name']}")
                vault.fill_missing_views(entry["name"])

    log("[3/5] Planning shots")
    plan = planner.plan_shots(brief_path, style=style)
    video_shots = [s for s in plan if s.get("kind") == "video"]
    if max_shots:
        video_shots = video_shots[:max_shots]

    result: dict = {
        "brief_path": str(brief_path),
        "planned_shots": len(video_shots),
        "dry_run": dry_run,
    }
    if dry_run:
        result["plan"] = video_shots
        return result

    runner = runner or ShotRunner()
    gate = gate or ReviewGate()

    log(f"[4/5] Generating {len(video_shots)} shots")
    total_cost = 0.0
    approved: list[str] = []
    previous_last_frame: str | None = None
    for shot in video_shots:
        if cap is not None and total_cost >= cap:
            raise PipelineError(
                f"Project cost cap ${cap:.2f} reached (spent ${total_cost:.2f}); "
                f"stopped before {shot['shot_id']}."
            )
        spec = _to_spec(shot, previous_last_frame)
        _clip, metadata = runner.generate_shot(spec)
        total_cost += _cost(metadata)
        shot_id = metadata["shot_id"]
        log(f"  {shot_id}: generated, running total ${total_cost:.4f}")

        reviewed = (
            gate.approve_shot(shot_id)
            if auto_approve
            else gate.review_shot(shot_id)
        )
        if reviewed.get("job_id") != metadata.get("job_id"):
            total_cost += _cost(reviewed)  # a regeneration happened during review
        if reviewed.get("approval_status") == "approved":
            approved.append(shot_id)
            previous_last_frame = _existing_last_frame(
                getattr(runner, "root", None),
                shot_id,
                reviewed.get("last_frame_path") or metadata.get("last_frame_path"),
            )
        else:
            log(f"  {shot_id}: not approved; chain broken")
            previous_last_frame = None

    result["approved_shots"] = approved
    result["total_cost_usd"] = round(total_cost, 6)
    if not approved:
        raise PipelineError("No shots were approved; nothing to assemble.")

    log("[5/5] Assembling reel")
    assembler = assembler or Assembler()
    result["summary"] = assembler.assemble_reel(**(export_options or {}))
    return result


def _to_spec(shot: dict, previous_last_frame: str | None) -> dict:
    keys = (
        "shot_id", "model", "prompt", "duration", "resolution", "aspect_ratio",
        "first_frame", "last_frame", "reference_images",
    )
    spec = {k: shot[k] for k in keys if shot.get(k)}
    if (
        shot.get("chain_from_previous")
        and previous_last_frame
        and not spec.get("first_frame")
        and not spec.get("reference_images")
    ):
        spec["first_frame"] = previous_last_frame
    return spec


def _existing_last_frame(root: object, shot_id: str, stored: str | None) -> str | None:
    if isinstance(root, (str, Path)):
        found = existing_shot_file(Path(root), shot_id, stored, "last_frame.png")
        if found:
            return str(found)
    return stored


def _cost(metadata: dict) -> float:
    try:
        return float(metadata.get("cost_usd") or 0.0)
    except (TypeError, ValueError):
        return 0.0
