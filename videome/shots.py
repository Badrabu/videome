"""Phase 2 job runner: submit, poll, download, and save one shot."""

from __future__ import annotations

import json
import shutil
import subprocess
import time
import uuid
from pathlib import Path

from videome.openrouter_client import (
    OpenRouterClient,
    OpenRouterError,
    OpenRouterHTTPError,
    image_data_payload,
)
from videome.settings import PROJECT_ROOT, load_settings

TERMINAL_FAILURES = {"failed", "cancelled", "expired"}


class ShotError(ValueError):
    """Raised when a shot spec or local save step is invalid."""


def generate_shot(shot_spec: dict) -> tuple[str, dict]:
    """Generate one clip. Returns (clip_path, metadata)."""
    return ShotRunner().generate_shot(shot_spec)


def existing_shot_file(
    root: Path,
    shot_id: str,
    stored: str | Path | None,
    filename: str,
) -> Path | None:
    """Return a usable shot file, even if metadata still has another machine's path."""
    if stored:
        path = Path(stored)
        if path.is_file():
            return path
    local = Path(root) / "shots" / str(shot_id) / filename
    if local.is_file():
        return local
    return None


class ShotRunner:
    def __init__(
        self,
        root: Path | None = None,
        settings: dict | None = None,
        client: OpenRouterClient | None = None,
        sleeper=time.sleep,
    ):
        self.root = Path(root) if root else PROJECT_ROOT
        self.shots_dir = self.root / "shots"
        self.settings = settings if settings is not None else load_settings(
            self.root / "config" / "settings.yaml"
        )
        self.client = client or OpenRouterClient(
            settings=self.settings,
            log_path=self.root / "logs" / "generations.jsonl",
        )
        self.sleeper = sleeper

    def generate_shot(self, shot_spec: dict) -> tuple[str, dict]:
        spec = normalize_shot_spec(shot_spec, self.settings)
        self.client.api_key()

        shot_dir = self.shots_dir / spec["shot_id"]
        shot_dir.mkdir(parents=True, exist_ok=True)
        clip_path = shot_dir / "clip.mp4"
        metadata_path = shot_dir / "metadata.json"
        job_path = shot_dir / "job.json"

        if clip_path.is_file() and metadata_path.is_file():
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            return str(clip_path.resolve()), metadata

        job = self._load_job(job_path)
        if job and job.get("polling_url"):
            spec["idempotency_key"] = job.get("idempotency_key") or spec["idempotency_key"]
        else:
            if job and job.get("idempotency_key"):
                spec["idempotency_key"] = job["idempotency_key"]
            payload = (job or {}).get("payload") or build_video_payload(spec)
            pending = {
                "idempotency_key": spec["idempotency_key"],
                "payload": payload,
            }
            job_path.write_text(json.dumps(pending, indent=2) + "\n", encoding="utf-8")
            receipt = self._submit_with_retries(payload, spec["idempotency_key"])
            job = {
                "id": receipt.get("id"),
                "polling_url": receipt.get("polling_url"),
                "idempotency_key": spec["idempotency_key"],
                "payload": payload,
            }
            if not job["id"] or not job["polling_url"]:
                raise OpenRouterError("Video submit response was missing id or polling_url")
            job_path.write_text(json.dumps(job, indent=2) + "\n", encoding="utf-8")

        status = self._poll_until_done(job["polling_url"])
        video_bytes = self._download_when_ready(status)
        clip_path.write_bytes(video_bytes)

        last_frame_path = shot_dir / "last_frame.png"
        extract_last_frame(clip_path, last_frame_path)

        usage = status.get("usage") or {}
        cost = usage.get("cost")
        metadata = {
            "shot_id": spec["shot_id"],
            "prompt": spec["prompt"],
            "model": spec["model"],
            "cost_usd": cost,
            "references_used": spec["reference_images"],
            "first_frame": spec["first_frame"],
            "last_frame_input": spec["last_frame"],
            "duration": spec["duration"],
            "resolution": spec["resolution"],
            "aspect_ratio": spec["aspect_ratio"],
            "generate_audio": spec["generate_audio"],
            "idempotency_key": spec["idempotency_key"],
            "job_id": job["id"],
            "clip_path": str(clip_path.resolve()),
            "last_frame_path": str(last_frame_path.resolve()),
            "mode": spec["mode"],
            "approval_status": "pending",
            "locked": False,
        }
        metadata_path.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
        self.client.log_video_generation(
            {
                "purpose": "shot",
                "shot_id": spec["shot_id"],
                "model": spec["model"],
                "cost_usd": cost,
                "prompt": spec["prompt"],
                "references_used": spec["reference_images"],
                "duration": spec["duration"],
                "resolution": spec["resolution"],
                "job_id": job["id"],
            }
        )
        _warn_if_costly(cost, self.settings)
        return str(clip_path.resolve()), metadata

    def _submit_with_retries(self, payload: dict, idempotency_key: str) -> dict:
        video = self.settings.get("video") or {}
        attempts = int(video.get("submit_retries") or 5)
        delay = float(video.get("poll_initial_seconds") or 2)
        max_delay = float(video.get("poll_max_seconds") or 30)
        last_error: Exception | None = None

        for attempt in range(1, attempts + 1):
            try:
                return self.client.submit_video(payload, idempotency_key)
            except OpenRouterHTTPError as error:
                last_error = error
                if error.status_code == 402:
                    if error.retry_after is None:
                        raise OpenRouterError(
                            "OpenRouter returned 402 Payment Required. "
                            "Add credits or raise the key limit. "
                            f"{error}"
                        ) from error
                    self.sleeper(error.retry_after)
                    continue
                if error.status_code == 429:
                    self.sleeper(error.retry_after if error.retry_after is not None else delay)
                    delay = min(delay * 2, max_delay)
                    continue
                if error.status_code in {409, 503}:
                    # Same Idempotency-Key: a retry recovers the original job
                    # if it already started, instead of creating a second one.
                    self.sleeper(error.retry_after if error.retry_after is not None else delay)
                    delay = min(delay * 2, max_delay)
                    continue
                raise
        raise OpenRouterError(
            f"Video submit failed after {attempts} attempts: {last_error}"
        )

    def _poll_until_done(self, polling_url: str) -> dict:
        video = self.settings.get("video") or {}
        delay = float(video.get("poll_initial_seconds") or 2)
        max_delay = float(video.get("poll_max_seconds") or 30)
        timeout = float(video.get("poll_timeout_seconds") or 900)
        started = time.monotonic()

        while True:
            try:
                status = self.client.poll_video(polling_url)
            except OpenRouterHTTPError as error:
                if error.status_code == 429:
                    self.sleeper(error.retry_after if error.retry_after is not None else delay)
                    delay = min(delay * 2, max_delay)
                    continue
                if error.status_code >= 500:
                    self.sleeper(delay)
                    delay = min(delay * 2, max_delay)
                    if time.monotonic() - started > timeout:
                        raise
                    continue
                raise

            state = status.get("status")
            if state == "completed":
                return status
            if state in TERMINAL_FAILURES:
                raise OpenRouterError(
                    f"Video job {state}: {status.get('error') or 'unknown error'}"
                )
            if time.monotonic() - started > timeout:
                raise OpenRouterError(f"Video job timed out after {timeout:.0f}s")
            self.sleeper(delay)
            delay = min(delay * 2, max_delay)

    def _download_when_ready(self, status: dict) -> bytes:
        urls = status.get("unsigned_urls") or []
        if not urls:
            raise OpenRouterError("Completed video job had no unsigned_urls")
        delay = 2.0
        last_error: Exception | None = None
        for _ in range(5):
            try:
                return self.client.download_video(urls[0])
            except OpenRouterHTTPError as error:
                last_error = error
                if error.status_code in {409, 429} or error.status_code >= 500:
                    self.sleeper(error.retry_after if error.retry_after is not None else delay)
                    delay = min(delay * 2, 30)
                    continue
                raise
        raise OpenRouterError(f"Could not download completed clip: {last_error}")

    def _load_job(self, job_path: Path) -> dict | None:
        if not job_path.is_file():
            return None
        data = json.loads(job_path.read_text(encoding="utf-8"))
        if data.get("polling_url") or data.get("idempotency_key"):
            return data
        return None


def normalize_shot_spec(shot_spec: dict, settings: dict) -> dict:
    if not isinstance(shot_spec, dict):
        raise ShotError("shot_spec must be a mapping")

    prompt = str(shot_spec.get("prompt") or "").strip()
    if not prompt:
        raise ShotError("shot_spec.prompt is required")

    video = settings.get("video") or {}
    models = settings.get("models") or {}
    references = [str(Path(path)) for path in (shot_spec.get("reference_images") or [])]
    first_frame = shot_spec.get("first_frame") or shot_spec.get("image")
    last_frame = shot_spec.get("last_frame")
    first_frame = str(first_frame) if first_frame else None
    last_frame = str(last_frame) if last_frame else None

    if references and (first_frame or last_frame):
        raise ShotError(
            "Never mix reference images and frame images in the same request"
        )

    for path in [*references, first_frame, last_frame]:
        if path and not Path(path).is_file():
            raise ShotError(f"Image not found: {path}")

    aspect_ratio = str(shot_spec.get("aspect_ratio") or video.get("default_aspect_ratio") or "9:16")
    allowed_ratios = video.get("allowed_aspect_ratios") or [aspect_ratio]
    if aspect_ratio not in allowed_ratios:
        raise ShotError(f"Aspect ratio {aspect_ratio} is not in allowed_aspect_ratios")

    resolution = str(shot_spec.get("resolution") or video.get("default_resolution") or "720p")
    allowed_resolutions = video.get("allowed_resolutions") or [resolution]
    if resolution not in allowed_resolutions:
        raise ShotError(f"Resolution {resolution} is not in allowed_resolutions")

    duration = int(shot_spec.get("duration") or video.get("default_duration_seconds") or 5)
    min_duration = int(video.get("min_duration_seconds") or 2)
    max_duration = int(video.get("max_duration_seconds") or 30)
    if duration < min_duration or duration > max_duration:
        raise ShotError(f"Duration must be between {min_duration} and {max_duration} seconds")

    if references:
        mode = "reference-to-video"
    elif first_frame or last_frame:
        mode = "image-to-video"
    else:
        mode = "text-to-video"

    shot_id = str(shot_spec.get("shot_id") or uuid.uuid4().hex[:12])
    idempotency_key = str(shot_spec.get("idempotency_key") or f"videome-{shot_id}-{uuid.uuid4().hex}")
    if len(idempotency_key) > 255:
        raise ShotError("idempotency_key must be 1-255 characters")

    return {
        "shot_id": shot_id,
        "prompt": prompt,
        "model": str(shot_spec.get("model") or models.get("video")),
        "duration": duration,
        "resolution": resolution,
        "aspect_ratio": aspect_ratio,
        "generate_audio": bool(
            shot_spec["generate_audio"]
            if "generate_audio" in shot_spec
            else video.get("generate_audio", False)
        ),
        "reference_images": references,
        "first_frame": first_frame,
        "last_frame": last_frame,
        "idempotency_key": idempotency_key,
        "mode": mode,
    }


def build_video_payload(spec: dict) -> dict:
    payload = {
        "model": spec["model"],
        "prompt": spec["prompt"],
        "duration": spec["duration"],
        "resolution": spec["resolution"],
        "aspect_ratio": spec["aspect_ratio"],
        "generate_audio": spec["generate_audio"],
    }
    if spec["reference_images"]:
        payload["input_references"] = [
            image_data_payload(Path(path)) for path in spec["reference_images"]
        ]
    frames = []
    if spec["first_frame"]:
        frame = image_data_payload(Path(spec["first_frame"]))
        frame["frame_type"] = "first_frame"
        frames.append(frame)
    if spec["last_frame"]:
        frame = image_data_payload(Path(spec["last_frame"]))
        frame["frame_type"] = "last_frame"
        frames.append(frame)
    if frames:
        payload["frame_images"] = frames
    if "input_references" in payload and "frame_images" in payload:
        raise ShotError(
            "Never mix reference images and frame images in the same request"
        )
    return payload


def extract_last_frame(clip_path: Path, output_path: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise ShotError("ffmpeg is required to save the last frame of a clip")
    command = [
        ffmpeg,
        "-y",
        "-sseof",
        "-0.1",
        "-i",
        str(clip_path),
        "-frames:v",
        "1",
        str(output_path),
    ]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0 or not output_path.is_file():
        raise ShotError(
            "Could not save the last frame: "
            + (result.stderr.strip() or "ffmpeg failed")
        )


def _warn_if_costly(cost: object, settings: dict) -> None:
    if cost is None:
        return
    try:
        amount = float(cost)
    except (TypeError, ValueError):
        return
    limits = settings.get("cost") or {}
    warn_at = limits.get("warn_per_shot_usd")
    max_at = limits.get("max_per_shot_usd")
    if warn_at is not None and amount >= float(warn_at):
        print(f"Cost warning: generation cost ${amount:.4f} (warn at ${float(warn_at):.2f})")
    if max_at is not None and amount > float(max_at):
        print(f"Cost limit: generation cost ${amount:.4f} exceeds max ${float(max_at):.2f}")
