"""Phase 5 shot planner and model router."""

from __future__ import annotations

import json
import math
import re
from pathlib import Path

from videome.analyzer import ALLOWED_STYLES, AnalyzerError, load_content_brief
from videome.settings import PROJECT_ROOT, load_settings
from videome.vault import FILL_VIEWS, Vault, VaultError, slugify

SPLIT_CAMERA_MOVES = (
    "establishing wide shot",
    "medium action shot",
    "tight reaction close-up",
    "dynamic side-angle shot",
    "slow push-in detail shot",
    "dramatic over-the-shoulder angle",
)

HIGH_MOTION_PATTERN = re.compile(
    r"\b("
    r"run|runs|running|chase|chases|chasing|jump|jumps|jumping|"
    r"leap|leaps|fly|flies|flying|race|races|racing|spin|spins|spinning|"
    r"dash|sprint|explode|explosion|fight|fighting|crash|tumble|rush|zoom"
    r")\b",
    re.IGNORECASE,
)


class PlannerError(ValueError):
    """Raised when a Content Brief cannot be turned into a shot plan."""


def plan_shots(
    content_brief: dict | str | Path,
    *,
    style: str | None = None,
    output_path: str | Path | None = None,
) -> list[dict]:
    """Plan ordered shot specs from a Content Brief. Returns the shot list."""
    return ShotPlanner().plan_shots(content_brief, style=style, output_path=output_path)


class ShotPlanner:
    def __init__(
        self,
        root: Path | None = None,
        settings: dict | None = None,
        vault: Vault | None = None,
    ):
        self.root = Path(root) if root else PROJECT_ROOT
        self.briefs_dir = self.root / "briefs"
        self.settings = settings if settings is not None else load_settings(
            self.root / "config" / "settings.yaml"
        )
        self.vault = vault or Vault(root=self.root, settings=self.settings)

    def plan_shots(
        self,
        content_brief: dict | str | Path,
        *,
        style: str | None = None,
        output_path: str | Path | None = None,
        selected_characters: list[str] | None = None,
    ) -> list[dict]:
        brief = _load_brief(content_brief, self.root)
        chosen_style = (style or brief.get("style") or "").strip()
        if chosen_style not in ALLOWED_STYLES:
            raise PlannerError("style must be kids_book, explainer, or marketing")

        preset = (self.settings.get("style_presets") or {}).get(chosen_style) or {}
        video = self.settings.get("video") or {}
        beats = brief.get("beats") or []
        if not isinstance(beats, list) or not beats:
            raise PlannerError("Content Brief needs at least one beat")

        characters = _select_characters(self.vault, brief, selected=selected_characters)
        shots: list[dict] = []
        shots.extend(_missing_view_shots(characters, self.settings, preset))

        default_duration = _shot_duration(brief, len(beats), preset, video)
        animate_images = [_resolved(path) for path in (brief.get("animate_images") or [])]
        unused_animate = list(animate_images)
        video_shots: list[dict] = []

        for beat_index, beat in enumerate(beats, start=1):
            summary = str(beat.get("summary") or "").strip()
            if not summary:
                raise PlannerError("each beat needs a summary")
            beat_images = [str(path) for path in (beat.get("image_paths") or [])]
            animate_path = _animate_path(beat_images, set(animate_images))
            if animate_path is None and unused_animate and not beat_images:
                animate_path = unused_animate.pop(0)
            elif animate_path in unused_animate:
                unused_animate.remove(animate_path)

            beat_characters = _beat_characters(characters, beat.get("characters"))
            sub_durations = _split_durations(beat.get("duration_seconds"), default_duration, video)
            high_motion = bool(HIGH_MOTION_PATTERN.search(summary))
            needs_consistency = bool(beat_characters) and animate_path is None
            route = route_model(
                missing_view=False,
                animate_image=animate_path is not None,
                needs_consistency=needs_consistency,
                high_motion=high_motion,
                settings=self.settings,
            )
            references = []
            character_names = []
            if needs_consistency:
                for entry in beat_characters:
                    character_names.append(entry["name"])
                    references.extend(entry["references"])

            sub_count = len(sub_durations)
            base_camera = str(preset.get("camera") or "simple motivated camera move")
            source_total = sum(sub_durations)

            for sub_idx, sub_dur in enumerate(sub_durations, start=1):
                shot_num = len(video_shots) + 1
                is_split = sub_count > 1
                camera = (
                    SPLIT_CAMERA_MOVES[(sub_idx - 1) % len(SPLIT_CAMERA_MOVES)]
                    if is_split
                    else base_camera
                )
                sub_action = (
                    f"{summary} (Part {sub_idx}/{sub_count}: {camera})"
                    if is_split
                    else summary
                )
                # Only use first_frame animate_path on part 1; subsequent parts chain or reuse character refs.
                first_frame = animate_path if sub_idx == 1 else None
                chain_from_previous = (
                    shot_num > 1 and not references and first_frame is None
                )
                prompt = _video_prompt(
                    action=sub_action,
                    camera=camera,
                    preset=preset,
                    characters=beat_characters if needs_consistency else [],
                    main_message=str(brief.get("main_message") or ""),
                )
                entry_shot = {
                    "shot_id": f"shot-{shot_num:02d}",
                    "kind": "video",
                    "route": route["route"],
                    "mode": route["mode"] if not (is_split and sub_idx > 1 and animate_path and not references) else "image-to-video",
                    "model": route["model"],
                    "prompt": prompt,
                    "duration": sub_dur,
                    "resolution": str(video.get("default_resolution") or "720p"),
                    "aspect_ratio": str(video.get("default_aspect_ratio") or "9:16"),
                    "camera": camera,
                    "action": sub_action,
                    "character_references": list(character_names),
                    "reference_images": list(references),
                    "first_frame": first_frame,
                    "last_frame": None,
                    "chain_from_previous": chain_from_previous,
                    "chain_to_next": False,
                    "high_motion": high_motion,
                    "style": chosen_style,
                    "beat_index": beat_index,
                }
                if is_split:
                    entry_shot["sub_shot_index"] = sub_idx
                    entry_shot["sub_shot_count"] = sub_count
                    entry_shot["source_duration_seconds"] = source_total
                video_shots.append(entry_shot)

        total_video_shots = len(video_shots)
        for i, shot_entry in enumerate(video_shots):
            shot_entry["chain_to_next"] = (
                i + 1 < total_video_shots and not shot_entry["reference_images"]
            )
        shots.extend(video_shots)

        destination = (
            Path(output_path) if output_path else self.briefs_dir / "shot_plan.json"
        )
        write_shot_plan(
            shots,
            destination,
            brief=brief,
            style=chosen_style,
            selected_characters=[c["slug"] for c in characters],
        )
        return shots


def route_model(
    *,
    missing_view: bool,
    animate_image: bool,
    needs_consistency: bool,
    high_motion: bool,
    settings: dict,
) -> dict:
    """Choose the model and generation mode for one planned item."""
    models = settings.get("models") or {}
    if missing_view:
        return {
            "route": "missing_view",
            "mode": "image",
            "model": str(models.get("image")),
        }

    video_model = str(models.get("video"))
    strong_model = str(models.get("video_strong") or video_model)
    model = strong_model if high_motion else video_model

    if animate_image:
        return {"route": "animate_image", "mode": "image-to-video", "model": model}
    if needs_consistency:
        return {
            "route": "consistent_scene",
            "mode": "reference-to-video",
            "model": model,
        }
    if high_motion:
        return {"route": "high_motion", "mode": "text-to-video", "model": model}
    return {"route": "text_scene", "mode": "text-to-video", "model": model}


def write_shot_plan(
    shots: list[dict],
    path: Path,
    *,
    brief: dict,
    style: str,
    selected_characters: list[str] | None = None,
) -> str:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "style": style,
        "main_message": brief.get("main_message"),
        "shot_count": len(shots),
        "selected_characters": list(selected_characters or []),
        "shots": shots,
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return str(path.resolve())


def _load_brief(content_brief: dict | str | Path, root: Path) -> dict:
    if isinstance(content_brief, dict):
        brief = content_brief
    else:
        path = Path(content_brief)
        if not path.is_file():
            candidate = root / path
            path = candidate if candidate.is_file() else path
        try:
            brief = load_content_brief(path)
        except AnalyzerError as error:
            raise PlannerError(str(error)) from error
    if not isinstance(brief, dict):
        raise PlannerError("content_brief must be a mapping or a JSON path")
    if not str(brief.get("main_message") or "").strip():
        raise PlannerError("Content Brief needs a main_message")
    return brief


def _select_characters(
    vault: Vault,
    brief: dict,
    *,
    selected: list[str] | None = None,
) -> list[dict]:
    entries = vault.list_entries()
    if not entries:
        return []

    explicit_keys = None
    if selected is not None:
        explicit_keys = {slugify(item) for item in selected if str(item).strip()}
        if not explicit_keys:
            return []

    anchor_images = {_resolved(path) for path in (brief.get("character_anchor_images") or [])}
    anchor_names = {Path(path).name for path in (brief.get("character_anchor_images") or [])}
    text_blob = " ".join(
        [
            str(brief.get("main_message") or ""),
            " ".join(str(item) for item in (brief.get("key_points") or [])),
            " ".join(str(beat.get("summary") or "") for beat in (brief.get("beats") or [])),
        ]
    ).lower()

    chosen = []
    for manifest in entries:
        name = str(manifest.get("name") or "")
        slug = str(manifest.get("slug") or slugify(name))
        if explicit_keys is not None:
            matched = slug in explicit_keys or slugify(name) in explicit_keys
        else:
            try:
                references = vault.get_character_references(name or slug)
            except VaultError as error:
                raise PlannerError(str(error)) from error
            known_paths = _vault_paths(vault, manifest, references)
            known_names = {Path(path).name for path in known_paths}
            matched_image = bool(anchor_images & known_paths) or bool(anchor_names & known_names)
            matched_name = bool(name) and name.lower() in text_blob
            matched = matched_image or matched_name
        if matched:
            try:
                references = vault.get_character_references(name or slug)
            except VaultError as error:
                raise PlannerError(str(error)) from error
            chosen.append(
                {
                    "name": name,
                    "slug": slug,
                    "kind": manifest.get("kind") or "character",
                    "style_notes": manifest.get("style_notes") or "",
                    "references": references,
                    "views": [
                        item.get("view")
                        for item in (manifest.get("images") or [])
                    ],
                    "image_count": len(manifest.get("images") or []),
                }
            )
    return chosen


def _vault_paths(vault: Vault, manifest: dict, references: list[str]) -> set[str]:
    paths = {_resolved(path) for path in references}
    folder = vault.characters_dir / str(manifest.get("slug") or "")
    for item in manifest.get("images") or []:
        stored = folder / str(item.get("path") or "")
        if stored.is_file():
            paths.add(_resolved(stored))
        original = item.get("original")
        if original:
            original_path = Path(original)
            if not original_path.is_absolute():
                original_path = vault.root / original_path
            if original_path.is_file():
                paths.add(_resolved(original_path))
    return paths


def _missing_view_shots(characters: list[dict], settings: dict, preset: dict) -> list[dict]:
    shots = []
    for entry in characters:
        if entry["kind"] != "character":
            continue
        if entry["image_count"] > 2:
            continue
        present = set(entry["views"])
        missing = [view for view in FILL_VIEWS if view not in present]
        for view in missing:
            route = route_model(
                missing_view=True,
                animate_image=False,
                needs_consistency=True,
                high_motion=False,
                settings=settings,
            )
            prompt = (
                f"Generate a {view.replace('_', ' ')} of {entry['name']}. "
                "Keep identity, colors, clothing, and drawing style identical."
            )
            if entry["style_notes"]:
                prompt += f" Style notes: {entry['style_notes']}."
            suffix = str(preset.get("prompt_suffix") or "").strip()
            if suffix:
                prompt += f" {suffix}."
            shots.append(
                {
                    "shot_id": f"view-{entry['slug']}-{view}",
                    "kind": "image",
                    "route": route["route"],
                    "mode": route["mode"],
                    "model": route["model"],
                    "prompt": prompt,
                    "duration": None,
                    "resolution": None,
                    "aspect_ratio": "1:1",
                    "camera": "character sheet, plain background",
                    "action": f"Generate missing {view} view of {entry['name']}",
                    "character_references": [entry["name"]],
                    "reference_images": list(entry["references"]),
                    "first_frame": None,
                    "last_frame": None,
                    "chain_from_previous": False,
                    "chain_to_next": False,
                    "high_motion": False,
                    "character": entry["name"],
                    "view": view,
                }
            )
    return shots


def _animate_path(beat_images: list[str], animate_images: set[str]) -> str | None:
    for path in beat_images:
        resolved = _resolved(path)
        if resolved in animate_images or path in animate_images:
            return resolved if Path(resolved).is_file() else path
    return None


def _shot_duration(brief: dict, video_count: int, preset: dict, video: dict) -> int:
    minimum = int(video.get("min_duration_seconds") or 2)
    maximum = int(video.get("max_duration_seconds") or 30)
    default = int(
        preset.get("default_shot_duration_seconds")
        or video.get("default_duration_seconds")
        or 5
    )
    try:
        target = int(brief.get("target_duration_seconds") or 0)
    except (TypeError, ValueError):
        target = 0
    if target > 0 and video_count > 0:
        duration = max(1, round(target / video_count))
    else:
        duration = default
    return min(maximum, max(minimum, duration))


def _beat_duration(raw_duration: object, fallback: int, video: dict) -> int:
    minimum = int(video.get("min_duration_seconds") or 2)
    maximum = int(video.get("max_duration_seconds") or 30)
    if raw_duration is None or raw_duration == "":
        return fallback
    try:
        duration = round(float(raw_duration))
    except (TypeError, ValueError):
        return fallback
    if duration <= 0:
        return fallback
    return min(maximum, max(minimum, duration))


def _split_durations(raw_duration: object, fallback: int, video: dict) -> list[int]:
    """Split beats longer than max_clip_seconds into even, shorter sub-shots."""
    minimum = int(video.get("min_duration_seconds") or 2)
    maximum = int(video.get("max_duration_seconds") or 30)
    max_clip = int(video.get("max_clip_seconds") or 10)
    target = int(video.get("split_target_seconds") or 8)
    target = max(minimum, min(max_clip, target))

    total = fallback
    if raw_duration is not None and raw_duration != "":
        try:
            parsed = round(float(raw_duration))
            if parsed > 0:
                total = parsed
        except (TypeError, ValueError):
            pass

    if total <= max_clip:
        return [min(maximum, max(minimum, total))]

    parts = max(2, math.ceil(total / target))
    base, rem = divmod(total, parts)
    chunks = [
        min(maximum, max(minimum, base + (1 if i < rem else 0)))
        for i in range(parts)
    ]
    return chunks


def _beat_characters(selected: list[dict], beat_names: object) -> list[dict]:
    if not selected:
        return []
    if not isinstance(beat_names, list) or not beat_names:
        return selected
    wanted = {slugify(str(item)) for item in beat_names if str(item).strip()}
    if not wanted:
        return selected
    matched = [
        entry
        for entry in selected
        if entry["slug"] in wanted or slugify(entry["name"]) in wanted
    ]
    return matched or selected


def _video_prompt(
    *,
    action: str,
    camera: str,
    preset: dict,
    characters: list[dict],
    main_message: str,
) -> str:
    parts = [action.rstrip(".") + ".", f"Camera: {camera}."]
    visual = str(preset.get("visual_style") or "").strip()
    if visual:
        parts.append(visual + ".")
    if main_message:
        parts.append(f"Story: {main_message}")
    for entry in characters:
        note = str(entry.get("style_notes") or "").strip()
        label = entry["name"]
        if note:
            parts.append(f"{label}: {note}.")
        else:
            parts.append(f"Keep {label} consistent with the reference images.")
    suffix = str(preset.get("prompt_suffix") or "").strip()
    if suffix:
        parts.append(suffix + ".")
    return " ".join(parts)


def _resolved(path: str | Path) -> str:
    return str(Path(path).expanduser().resolve())
