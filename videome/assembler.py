"""Phase 6 assembler: approved shots to a vertical reel, optional audio, and summary."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from videome.analyzer import AnalyzerError, load_content_brief
from videome.openrouter_client import OpenRouterClient
from videome.review import ReviewGate
from videome.settings import PROJECT_ROOT, load_settings
from videome.shots import existing_shot_file, extract_last_frame


class AssemblerError(ValueError):
    """Raised when a reel cannot be assembled."""


def assemble_reel(**kwargs) -> dict:
    """Assemble approved shots into exports. Returns the project summary."""
    return Assembler().assemble_reel(**kwargs)


class Assembler:
    def __init__(
        self,
        root: Path | None = None,
        settings: dict | None = None,
        client: OpenRouterClient | None = None,
        review: ReviewGate | None = None,
    ):
        self.root = Path(root) if root else PROJECT_ROOT
        self.exports_dir = self.root / "exports"
        self.settings = settings if settings is not None else load_settings(
            self.root / "config" / "settings.yaml"
        )
        self.client = client or OpenRouterClient(
            settings=self.settings,
            log_path=self.root / "logs" / "generations.jsonl",
        )
        self.review = review or ReviewGate(root=self.root)

    def assemble_reel(
        self,
        *,
        crossfade: bool = False,
        chain_frames: bool = True,
        voiceover: bool = False,
        voiceover_text: str | None = None,
        music_path: str | Path | None = None,
        long_version: bool = False,
        brief_path: str | Path | None = None,
    ) -> dict:
        _require_ffmpeg()
        shots = self.review.get_approved_sequence()
        if not shots:
            raise AssemblerError("No approved shots are locked into the sequence")

        assembly = self.settings.get("assembly") or {}
        width = int(assembly.get("width") or 720)
        height = int(assembly.get("height") or 1280)
        fps = int(assembly.get("fps") or 24)
        fade = float(assembly.get("crossfade_seconds") or 0.4) if crossfade else 0.0
        hold = float(assembly.get("chain_hold_seconds") or 0.12) if chain_frames else 0.0

        work = self.exports_dir / ".work"
        if work.exists():
            shutil.rmtree(work)
        work.mkdir(parents=True, exist_ok=True)
        self.exports_dir.mkdir(parents=True, exist_ok=True)

        prepared = []
        previous_last_frame = None
        chained = []
        for index, metadata in enumerate(shots):
            clip = _clip_path(self.root, metadata)
            if not clip.is_file():
                raise AssemblerError(f"Approved shot {metadata.get('shot_id')} is missing its clip")
            last_frame = _ensure_last_frame(self.root, metadata, clip)
            normalized = work / f"{index:02d}-clip.mp4"
            _normalize_clip(clip, normalized, width, height, fps)
            pieces = [normalized]
            if chain_frames and previous_last_frame is not None:
                bridge = work / f"{index:02d}-chain.mp4"
                _still_clip(previous_last_frame, bridge, hold, width, height, fps)
                pieces = [bridge, normalized]
                chained.append(
                    {
                        "from_shot": shots[index - 1].get("shot_id"),
                        "to_shot": metadata.get("shot_id"),
                        "last_frame": str(previous_last_frame),
                    }
                )
            prepared.append(pieces)
            previous_last_frame = last_frame

        reel_video = work / "reel-video.mp4"
        _join_clips(prepared, reel_video, fade)

        voice_path = None
        tts_cost = None
        tts_model = None
        spoken = None
        if voiceover:
            spoken = (voiceover_text or "").strip() or _voiceover_text(
                self.root, brief_path, shots
            )
            if not spoken:
                raise AssemblerError("Voiceover needs Content Brief text or shot descriptions")
            # Fail before writing a fake voice track when the key is missing.
            self.client.api_key()
            speech = self.client.synthesize_speech(spoken, purpose="voiceover")
            voice_path = self.exports_dir / "voiceover.mp3"
            voice_path.write_bytes(speech["audio_bytes"])
            tts_cost = speech.get("cost_usd")
            tts_model = speech.get("model")

        music = Path(music_path).expanduser() if music_path else None
        if music is not None and not music.is_file():
            raise AssemblerError(f"Music file not found: {music}")

        reel_path = self.exports_dir / "reel.mp4"
        _mux_audio(
            reel_video,
            reel_path,
            voice_path=voice_path,
            music_path=music,
            voice_volume=float(assembly.get("voice_volume") or 1.0),
            music_volume=float(assembly.get("music_volume") or 0.18),
        )

        long_path = None
        if long_version:
            long_video = work / "long-video.mp4"
            _join_clips(prepared, long_video, 0.0)
            long_path = self.exports_dir / "reel-long.mp4"
            _mux_audio(
                long_video,
                long_path,
                voice_path=voice_path,
                music_path=music,
                voice_volume=float(assembly.get("voice_volume") or 1.0),
                music_volume=float(assembly.get("music_volume") or 0.18),
            )

        summary = _project_summary(
            shots,
            reel_path=reel_path,
            long_path=long_path,
            crossfade=crossfade,
            chain_frames=chain_frames,
            chained=chained,
            voiceover=voiceover,
            voiceover_text=spoken,
            tts_model=tts_model,
            tts_cost=tts_cost,
            music_path=music,
        )
        summary_path = self.exports_dir / "project_summary.json"
        summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        summary["summary_path"] = str(summary_path.resolve())
        shutil.rmtree(work, ignore_errors=True)
        return summary


def _clip_path(root: Path, metadata: dict) -> Path:
    shot_id = str(metadata.get("shot_id") or "")
    found = existing_shot_file(root, shot_id, metadata.get("clip_path"), "clip.mp4")
    if found is not None:
        return found
    if metadata.get("clip_path"):
        return Path(metadata["clip_path"])
    return root / "shots" / shot_id / "clip.mp4"


def _ensure_last_frame(root: Path, metadata: dict, clip: Path) -> Path:
    shot_id = str(metadata.get("shot_id") or "")
    found = existing_shot_file(root, shot_id, metadata.get("last_frame_path"), "last_frame.png")
    if found is not None:
        return found
    path = root / "shots" / shot_id / "last_frame.png"
    if not path.is_file():
        extract_last_frame(clip, path)
    return path


def _voiceover_text(root: Path, brief_path: str | Path | None, shots: list[dict]) -> str:
    path = Path(brief_path) if brief_path else root / "briefs" / "content_brief.json"
    if path.is_file():
        try:
            brief = load_content_brief(path)
        except AnalyzerError as error:
            raise AssemblerError(str(error)) from error
        parts = [str(brief.get("main_message") or "").strip()]
        parts.extend(str(item).strip() for item in (brief.get("key_points") or []))
        text = " ".join(part for part in parts if part)
        if text:
            return text
    descriptions = []
    for shot in shots:
        descriptions.append(str(shot.get("action") or shot.get("prompt") or "").strip())
    return " ".join(item for item in descriptions if item)


def _project_summary(
    shots: list[dict],
    *,
    reel_path: Path,
    long_path: Path | None,
    crossfade: bool,
    chain_frames: bool,
    chained: list[dict],
    voiceover: bool,
    voiceover_text: str | None,
    tts_model: str | None,
    tts_cost: object,
    music_path: Path | None,
) -> dict:
    models = []
    total = 0.0
    known_cost = False
    shot_list = []
    for shot in shots:
        model = shot.get("model")
        if model and model not in models:
            models.append(model)
        cost = shot.get("cost_usd")
        if cost is not None:
            try:
                total += float(cost)
                known_cost = True
            except (TypeError, ValueError):
                pass
        shot_list.append(
            {
                "shot_id": shot.get("shot_id"),
                "prompt": shot.get("prompt"),
                "model": model,
                "cost_usd": cost,
                "duration": shot.get("duration"),
                "clip_path": shot.get("clip_path"),
            }
        )
    if tts_model and tts_model not in models:
        models.append(tts_model)
    if tts_cost is not None:
        try:
            total += float(tts_cost)
            known_cost = True
        except (TypeError, ValueError):
            pass
    return {
        "reel_path": str(reel_path.resolve()),
        "long_path": str(long_path.resolve()) if long_path else None,
        "aspect_ratio": "9:16",
        "crossfade": crossfade,
        "chain_frames": chain_frames,
        "chained": chained,
        "voiceover": voiceover,
        "voiceover_text": voiceover_text,
        "music_path": str(music_path.resolve()) if music_path else None,
        "total_cost_usd": round(total, 6) if known_cost else None,
        "models_used": models,
        "shot_list": shot_list,
    }


def _require_ffmpeg() -> str:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise AssemblerError("ffmpeg is required to assemble a reel")
    return ffmpeg


def _run_ffmpeg(command: list[str]) -> None:
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        raise AssemblerError(result.stderr.strip() or "ffmpeg failed")


def _normalize_clip(source: Path, destination: Path, width: int, height: int, fps: int) -> None:
    ffmpeg = _require_ffmpeg()
    _run_ffmpeg(
        [
            ffmpeg,
            "-y",
            "-i",
            str(source),
            "-vf",
            (
                f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps},format=yuv420p"
            ),
            "-an",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(destination),
        ]
    )


def _still_clip(
    image: Path,
    destination: Path,
    seconds: float,
    width: int,
    height: int,
    fps: int,
) -> None:
    ffmpeg = _require_ffmpeg()
    _run_ffmpeg(
        [
            ffmpeg,
            "-y",
            "-loop",
            "1",
            "-i",
            str(image),
            "-t",
            f"{seconds:.3f}",
            "-vf",
            (
                f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps},format=yuv420p"
            ),
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(destination),
        ]
    )


def _join_clips(groups: list[list[Path]], destination: Path, fade: float) -> None:
    clips: list[Path] = []
    for group in groups:
        clips.extend(group)
    if len(clips) == 1 or fade <= 0:
        _concat(clips, destination)
        return
    _crossfade(clips, destination, fade)


def _concat(clips: list[Path], destination: Path) -> None:
    ffmpeg = _require_ffmpeg()
    listing = destination.with_suffix(".txt")
    lines = [f"file '{path.resolve()}'" for path in clips]
    listing.write_text("\n".join(lines) + "\n", encoding="utf-8")
    _run_ffmpeg(
        [
            ffmpeg,
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(listing),
            "-c",
            "copy",
            str(destination),
        ]
    )


def _crossfade(clips: list[Path], destination: Path, fade: float) -> None:
    ffmpeg = _require_ffmpeg()
    durations = [_duration(path) for path in clips]
    if any(duration <= fade for duration in durations):
        _concat(clips, destination)
        return

    inputs: list[str] = []
    for path in clips:
        inputs.extend(["-i", str(path)])

    filters = []
    current = "[0:v]"
    elapsed = durations[0]
    for index in range(1, len(clips)):
        offset = max(0.0, elapsed - fade)
        label = f"[v{index}]"
        filters.append(
            f"{current}[{index}:v]xfade=transition=fade:duration={fade:.3f}:offset={offset:.3f}{label}"
        )
        current = label
        elapsed = elapsed + durations[index] - fade

    _run_ffmpeg(
        [
            ffmpeg,
            "-y",
            *inputs,
            "-filter_complex",
            ";".join(filters),
            "-map",
            current,
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(destination),
        ]
    )


def _mux_audio(
    video: Path,
    destination: Path,
    *,
    voice_path: Path | None,
    music_path: Path | None,
    voice_volume: float,
    music_volume: float,
) -> None:
    ffmpeg = _require_ffmpeg()
    if voice_path is None and music_path is None:
        shutil.copy2(video, destination)
        return

    command = [ffmpeg, "-y", "-i", str(video)]
    filters = []
    mix_inputs = []
    next_index = 1
    if voice_path is not None:
        command.extend(["-i", str(voice_path)])
        filters.append(f"[{next_index}:a]volume={voice_volume}[voice]")
        mix_inputs.append("[voice]")
        next_index += 1
    if music_path is not None:
        command.extend(["-stream_loop", "-1", "-i", str(music_path)])
        filters.append(f"[{next_index}:a]volume={music_volume}[music]")
        mix_inputs.append("[music]")

    if len(mix_inputs) == 1:
        filters.append(f"{mix_inputs[0]}anull[aout]")
    else:
        filters.append(f"{''.join(mix_inputs)}amix=inputs=2:duration=first:dropout_transition=0[aout]")

    command.extend(
        [
            "-filter_complex",
            ";".join(filters),
            "-map",
            "0:v",
            "-map",
            "[aout]",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-shortest",
            str(destination),
        ]
    )
    _run_ffmpeg(command)


def _duration(path: Path) -> float:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise AssemblerError("ffprobe is required to time crossfades")
    result = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise AssemblerError(result.stderr.strip() or "ffprobe failed")
    try:
        return float(result.stdout.strip())
    except ValueError as error:
        raise AssemblerError(f"Could not read duration for {path}") from error
