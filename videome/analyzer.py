"""Phase 4 input analyzer: article or kids-book brief -> content_brief.json."""

from __future__ import annotations

import json
import re
from pathlib import Path

from videome.openrouter_client import OpenRouterClient, image_data_payload
from videome.settings import PROJECT_ROOT, load_settings

ALLOWED_STYLES = ("kids_book", "explainer", "marketing")
FENCE_PATTERN = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


class AnalyzerError(ValueError):
    """Raised when input or a Content Brief is invalid."""


def analyze_input(
    text: str,
    image_paths: list[str] | None = None,
    *,
    output_path: str | Path | None = None,
) -> str:
    """Analyze input and write content_brief.json. Returns the written path."""
    return Analyzer().analyze_input(text, image_paths, output_path=output_path)


class Analyzer:
    def __init__(
        self,
        root: Path | None = None,
        settings: dict | None = None,
        client: OpenRouterClient | None = None,
    ):
        self.root = Path(root) if root else PROJECT_ROOT
        self.briefs_dir = self.root / "briefs"
        self.settings = settings if settings is not None else load_settings(
            self.root / "config" / "settings.yaml"
        )
        self.client = client or OpenRouterClient(
            settings=self.settings,
            log_path=self.root / "logs" / "generations.jsonl",
        )

    def analyze_input(
        self,
        text: str,
        image_paths: list[str] | None = None,
        *,
        output_path: str | Path | None = None,
        video_format: str = "auto",
        cast: list[dict] | None = None,
        model: str | None = None,
    ) -> str:
        source_text = (text or "").strip()
        if not source_text:
            raise AnalyzerError("analyze_input needs article text or a marketing brief")

        images = _normalize_image_paths(image_paths or [])
        self.client.api_key()

        models_cfg = self.settings.get("models") or {}
        chosen_model = model or models_cfg.get("llm_strong") or models_cfg.get("llm")

        messages = build_analyzer_messages(
            source_text,
            images,
            video_format=video_format,
            cast=cast,
        )
        result = self.client.complete_chat(
            messages,
            model=chosen_model,
            response_format={"type": "json_object"},
            purpose="content_brief",
            extra_log={"image_count": len(images), "video_format": video_format},
        )
        raw_brief = parse_brief_json(result["text"])
        brief = normalize_content_brief(
            raw_brief,
            source_text=source_text,
            image_paths=images,
            model=result["model"],
            cost_usd=result["cost_usd"],
        )
        destination = Path(output_path) if output_path else self.briefs_dir / "content_brief.json"
        return write_content_brief(brief, destination)


FORMAT_GUIDANCE = {
    "auto": "Match the exact structure and total length implied by the input script. Never merge distinct sections or cap at 4 shots.",
    "short_reel": "Short vertical 9:16 reel (roughly 15–30 seconds, 3–6+ distinct shots matching the script).",
    "reel": "Full vertical 9:16 reel / Short (roughly 30–60 seconds, 6–12+ distinct shots matching every beat in the script).",
    "long_video": "Longer multi-scene video (60+ seconds, 10–25+ distinct shots covering every section and transition cleanly).",
}


def build_analyzer_messages(
    text: str,
    image_paths: list[str],
    *,
    video_format: str = "auto",
    cast: list[dict] | None = None,
) -> list[dict]:
    image_list = "\n".join(f"- {path}" for path in image_paths) or "- (none)"
    cast_lines = []
    for entry in cast or []:
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        kind = str(entry.get("kind") or "character")
        notes = str(entry.get("style_notes") or "").strip()
        cast_lines.append(f"- {name} ({kind})" + (f": {notes}" if notes else ""))
    cast_block = "\n".join(cast_lines) or "- (none selected)"
    format_hint = FORMAT_GUIDANCE.get(video_format, FORMAT_GUIDANCE["auto"])

    instruction = (
        "Think carefully through the user's script and plan a structured Content Brief JSON for video production.\n"
        f"Format target: {format_hint}\n"
        "IMPORTANT rules:\n"
        "- Preserve EVERY distinct section, scene, or timed segment from the script as its own beat. Do NOT limit to 4 shots.\n"
        "- If the script includes timestamps or durations (e.g. '0-4s', '5-10s', '[6s]', 'Section 1 (5 seconds)'), "
        "calculate the exact integer duration_seconds for each beat and set target_duration_seconds to their sum.\n"
        "- If a section is longer than 10 seconds, break it into consecutive 5–8 second visual beats with distinct actions/angles whose duration_seconds sum to that section's length.\n"
        "- Assign only the characters from the saved library who actually appear in each beat.\n"
        "- Keep visual summaries concrete and action-focused so a video model can generate each shot cleanly.\n"
        "Return one JSON object with these keys:\n"
        "- input_type: article or marketing_brief\n"
        "- main_message: string\n"
        "- key_points: array of strings\n"
        "- beats: array of {index, summary, duration_seconds, characters, image_paths}\n"
        "- character_anchor_images: array of image paths that should become character anchors\n"
        "- animate_images: array of image paths that should be animated directly\n"
        "- style: kids_book, explainer, or marketing\n"
        "- target_shot_count: integer (must equal the number of beats)\n"
        "- target_duration_seconds: integer (sum of beat duration_seconds)\n"
        "Use only the provided image paths in image_paths. Do not invent file paths.\n"
        f"Saved library cast & anchors:\n{cast_block}\n\n"
        f"Available uploaded images:\n{image_list}\n\n"
        f"Input script / text:\n{text}"
    )
    content: list[dict] | str
    if image_paths:
        content = [{"type": "text", "text": instruction}]
        for path in image_paths:
            # Downscale & flatten PNGs for LLM analysis to avoid oversized multimodal requests.
            payload = image_data_payload(Path(path), max_edge=1024, flatten_to_jpeg=True)
            content.append(
                {
                    "type": "image_url",
                    "image_url": payload["image_url"],
                }
            )
    else:
        content = instruction
    return [
        {
            "role": "system",
            "content": "Return only valid JSON for the Content Brief. No markdown or extra commentary.",
        },
        {"role": "user", "content": content},
    ]


def parse_brief_json(text: str) -> dict:
    cleaned = FENCE_PATTERN.sub("", (text or "").strip()).strip()
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start == -1 or end <= start:
            raise AnalyzerError("LLM response was not valid Content Brief JSON")
        try:
            data = json.loads(cleaned[start : end + 1])
        except json.JSONDecodeError as error:
            raise AnalyzerError("LLM response was not valid Content Brief JSON") from error
    if not isinstance(data, dict):
        raise AnalyzerError("Content Brief JSON must be an object")
    return data


def normalize_content_brief(
    raw: dict,
    *,
    source_text: str,
    image_paths: list[str],
    model: str | None = None,
    cost_usd: object = None,
) -> dict:
    style = str(raw.get("style") or "").strip()
    if style not in ALLOWED_STYLES:
        raise AnalyzerError("style must be kids_book, explainer, or marketing")

    main_message = str(raw.get("main_message") or "").strip()
    if not main_message:
        raise AnalyzerError("Content Brief needs a main_message")

    key_points = _string_list(raw.get("key_points"), "key_points")
    beats = _normalize_beats(raw.get("beats"), image_paths)
    anchors = _known_images(raw.get("character_anchor_images"), image_paths, "character_anchor_images")
    animate = _known_images(raw.get("animate_images"), image_paths, "animate_images")

    try:
        shot_count = int(raw.get("target_shot_count"))
        duration = int(raw.get("target_duration_seconds"))
    except (TypeError, ValueError) as error:
        raise AnalyzerError("target_shot_count and target_duration_seconds must be integers") from error
    if shot_count < 1 or duration < 1:
        raise AnalyzerError("target_shot_count and target_duration_seconds must be positive")

    input_type = str(raw.get("input_type") or "").strip()
    if input_type not in {"article", "marketing_brief"}:
        input_type = "marketing_brief" if style in {"kids_book", "marketing"} else "article"

    brief = {
        "input_type": input_type,
        "main_message": main_message,
        "key_points": key_points,
        "beats": beats,
        "character_anchor_images": anchors,
        "animate_images": animate,
        "style": style,
        "target_shot_count": shot_count,
        "target_duration_seconds": duration,
        "source_text": source_text,
        "image_paths": image_paths,
    }
    if model:
        brief["model"] = model
    if cost_usd is not None:
        brief["cost_usd"] = cost_usd
    return brief


def write_content_brief(brief: dict, path: Path) -> str:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(brief, indent=2) + "\n", encoding="utf-8")
    return str(path.resolve())


def load_content_brief(path: Path) -> dict:
    brief_path = Path(path)
    if not brief_path.is_file():
        raise AnalyzerError(f"Content Brief not found: {brief_path}")
    data = json.loads(brief_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise AnalyzerError("content_brief.json must contain an object")
    return data


def _normalize_image_paths(image_paths: list[str]) -> list[str]:
    normalized = []
    for raw in image_paths:
        path = Path(raw).expanduser()
        if not path.is_file():
            raise AnalyzerError(f"Image not found: {path}")
        normalized.append(str(path.resolve()))
    return normalized


def _string_list(value: object, field: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise AnalyzerError(f"{field} must be an array of strings")
    items = [str(item).strip() for item in value if str(item).strip()]
    return items


def _normalize_beats(value: object, image_paths: list[str]) -> list[dict]:
    if not isinstance(value, list) or not value:
        raise AnalyzerError("beats must be a non-empty array")
    beats = []
    for index, item in enumerate(value, start=1):
        duration_seconds = None
        characters: list[str] = []
        if isinstance(item, str):
            summary = item.strip()
            beat_images: list[str] = []
        elif isinstance(item, dict):
            summary = str(item.get("summary") or "").strip()
            beat_images = _known_images(item.get("image_paths"), image_paths, "beats.image_paths")
            raw_dur = item.get("duration_seconds")
            if raw_dur is not None and raw_dur != "":
                try:
                    parsed_dur = round(float(raw_dur))
                    if parsed_dur > 0:
                        duration_seconds = parsed_dur
                except (TypeError, ValueError):
                    pass
            raw_chars = item.get("characters")
            if isinstance(raw_chars, list):
                characters = [str(c).strip() for c in raw_chars if str(c).strip()]
        else:
            raise AnalyzerError("each beat must be a string or object")
        if not summary:
            raise AnalyzerError("each beat needs a summary")
        beat = {"index": index, "summary": summary, "image_paths": beat_images}
        if duration_seconds is not None:
            beat["duration_seconds"] = duration_seconds
        if characters:
            beat["characters"] = characters
        beats.append(beat)
    return beats


def _known_images(value: object, image_paths: list[str], field: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise AnalyzerError(f"{field} must be an array of image paths")
    allowed = {str(Path(path).resolve()): path for path in image_paths}
    allowed.update({path: path for path in image_paths})
    chosen = []
    for item in value:
        candidate = str(item).strip()
        resolved = str(Path(candidate).expanduser().resolve()) if candidate else ""
        if candidate in allowed:
            chosen.append(allowed[candidate])
        elif resolved in allowed:
            chosen.append(allowed[resolved])
        else:
            raise AnalyzerError(f"{field} contains an unknown image path: {candidate}")
    return chosen
