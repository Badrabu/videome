"""Phase 3 review gate. Only approved shots lock into the sequence."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from videome.openrouter_client import MissingAPIKeyError
from videome.settings import PROJECT_ROOT
from videome.shots import ShotError, ShotRunner, existing_shot_file

PENDING = "pending"
APPROVED = "approved"
REJECTED = "rejected"


class ReviewError(ValueError):
    """Raised when a review action cannot be completed."""


def review_shot(shot_id: str, **kwargs) -> dict:
    return ReviewGate().review_shot(shot_id, **kwargs)


def approve_shot(shot_id: str) -> dict:
    return ReviewGate().approve_shot(shot_id)


def reject_shot(shot_id: str, **kwargs) -> dict:
    return ReviewGate().reject_shot(shot_id, **kwargs)


def get_approved_sequence() -> list[dict]:
    return ReviewGate().get_approved_sequence()


class ReviewGate:
    def __init__(
        self,
        root: Path | None = None,
        runner: ShotRunner | None = None,
        reader=input,
        writer=print,
    ):
        self.root = Path(root) if root else PROJECT_ROOT
        self.shots_dir = self.root / "shots"
        self.sequence_path = self.shots_dir / "sequence.json"
        self.runner = runner or ShotRunner(root=self.root)
        self.reader = reader
        self.writer = writer

    def review_shot(
        self,
        shot_id: str,
        *,
        decision: str | None = None,
        prompt: str | None = None,
        regenerate: bool = False,
    ) -> dict:
        metadata = self.load_metadata(shot_id)
        self.show_shot(shot_id, metadata)

        choice = (decision or "").strip().lower()
        if not choice:
            choice = self.reader("Approve or reject? [a/r]: ").strip().lower()

        if choice in {"a", "approve", "approved"}:
            return self.approve_shot(shot_id)
        if choice in {"r", "reject", "rejected"}:
            new_prompt = prompt
            should_regenerate = regenerate
            if decision is None:
                again = self.reader(
                    "Regenerate with the same anchors? [y/N]: "
                ).strip().lower()
                should_regenerate = again in {"y", "yes"}
                if should_regenerate and new_prompt is None:
                    typed = self.reader(
                        "Slight prompt adjustment (blank keeps the current prompt): "
                    ).strip()
                    new_prompt = typed or None
            return self.reject_shot(
                shot_id,
                prompt=new_prompt,
                regenerate=should_regenerate,
            )
        raise ReviewError("Decision must be approve or reject")

    def show_shot(self, shot_id: str, metadata: dict | None = None) -> dict:
        metadata = metadata or self.load_metadata(shot_id)
        clip_path = metadata.get("clip_path") or str(
            (self._shot_dir(shot_id) / "clip.mp4").resolve()
        )
        self.writer(f"Shot: {shot_id}")
        self.writer(f"Clip: {clip_path}")
        self.writer(f"Prompt: {metadata.get('prompt')}")
        self.writer(f"Cost: {metadata.get('cost_usd')}")
        self.writer(f"Status: {metadata.get('approval_status') or PENDING}")
        return metadata

    def approve_shot(self, shot_id: str) -> dict:
        metadata = self.load_metadata(shot_id)
        clip_path = existing_shot_file(
            self.root, shot_id, metadata.get("clip_path"), "clip.mp4"
        )
        if clip_path is None:
            raise ReviewError(f"Cannot approve {shot_id}: clip is missing")
        metadata["clip_path"] = str(clip_path.resolve())

        metadata["approval_status"] = APPROVED
        metadata["locked"] = True
        self._write_metadata(shot_id, metadata)
        self._lock_into_sequence(shot_id)
        return metadata

    def reject_shot(
        self,
        shot_id: str,
        *,
        prompt: str | None = None,
        regenerate: bool = False,
    ) -> dict:
        metadata = self.load_metadata(shot_id)
        metadata["approval_status"] = REJECTED
        metadata["locked"] = False
        self._write_metadata(shot_id, metadata)
        self._unlock_from_sequence(shot_id)

        if not regenerate:
            return metadata

        # Check the key before moving the rejected clip, so a missing key
        # cannot look like a successful regeneration.
        self.runner.client.api_key()
        spec = self._regen_spec(shot_id, metadata, prompt)
        self._archive_attempt(shot_id)
        _clip_path, new_metadata = self.runner.generate_shot(spec)
        return new_metadata

    def get_approved_sequence(self) -> list[dict]:
        locked = []
        for shot_id in self._read_sequence():
            metadata = self.load_metadata(shot_id)
            if metadata.get("approval_status") == APPROVED and metadata.get("locked"):
                locked.append(metadata)
        return locked

    def load_metadata(self, shot_id: str) -> dict:
        path = self._shot_dir(shot_id) / "metadata.json"
        if not path.is_file():
            raise ReviewError(f"No shot metadata for '{shot_id}'")
        metadata = json.loads(path.read_text(encoding="utf-8"))
        metadata.setdefault("approval_status", PENDING)
        metadata.setdefault("locked", False)
        return metadata

    def _regen_spec(self, shot_id: str, metadata: dict, prompt: str | None) -> dict:
        spec = {
            "shot_id": shot_id,
            "prompt": (prompt or metadata.get("prompt") or "").strip(),
            "model": metadata.get("model"),
            "duration": metadata.get("duration"),
            "resolution": metadata.get("resolution"),
            "aspect_ratio": metadata.get("aspect_ratio"),
            "generate_audio": metadata.get("generate_audio", False),
        }
        references = metadata.get("references_used") or []
        if references:
            spec["reference_images"] = references
        if metadata.get("first_frame"):
            spec["first_frame"] = metadata["first_frame"]
        if metadata.get("last_frame_input"):
            spec["last_frame"] = metadata["last_frame_input"]
        if not spec["prompt"]:
            raise ReviewError("Cannot regenerate without a prompt")
        return spec

    def _archive_attempt(self, shot_id: str) -> None:
        shot_dir = self._shot_dir(shot_id)
        attempts = shot_dir / "attempts"
        attempts.mkdir(parents=True, exist_ok=True)
        index = 1
        while (attempts / f"{index:02d}").exists():
            index += 1
        archive = attempts / f"{index:02d}"
        archive.mkdir()
        for name in ("clip.mp4", "last_frame.png", "metadata.json", "job.json"):
            source = shot_dir / name
            if source.exists():
                shutil.move(str(source), str(archive / name))

    def _lock_into_sequence(self, shot_id: str) -> None:
        sequence = self._read_sequence()
        if shot_id not in sequence:
            sequence.append(shot_id)
        self._write_sequence(sequence)

    def _unlock_from_sequence(self, shot_id: str) -> None:
        sequence = [item for item in self._read_sequence() if item != shot_id]
        self._write_sequence(sequence)

    def _read_sequence(self) -> list[str]:
        if not self.sequence_path.is_file():
            return []
        data = json.loads(self.sequence_path.read_text(encoding="utf-8"))
        shots = data.get("shots") if isinstance(data, dict) else data
        if not isinstance(shots, list):
            raise ReviewError("shots/sequence.json is invalid")
        return [str(item) for item in shots]

    def _write_sequence(self, shot_ids: list[str]) -> None:
        self.shots_dir.mkdir(parents=True, exist_ok=True)
        payload = {"shots": shot_ids}
        self.sequence_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    def _write_metadata(self, shot_id: str, metadata: dict) -> None:
        path = self._shot_dir(shot_id) / "metadata.json"
        path.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")

    def _shot_dir(self, shot_id: str) -> Path:
        if not shot_id or "/" in shot_id or shot_id in {".", ".."}:
            raise ReviewError("Invalid shot id")
        return self.shots_dir / shot_id


# Re-export for CLI handlers that catch generation failures after reject.
__all__ = [
    "ReviewError",
    "ReviewGate",
    "approve_shot",
    "get_approved_sequence",
    "reject_shot",
    "review_shot",
    "MissingAPIKeyError",
    "ShotError",
]
