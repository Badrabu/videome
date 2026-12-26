"""Local web UI that wraps the existing Videome pipeline."""

from __future__ import annotations

import json
import mimetypes
import os
import re
import shutil
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

from videome.analyzer import Analyzer, AnalyzerError, load_content_brief
from videome.assembler import Assembler, AssemblerError
from videome.openrouter_client import MissingAPIKeyError, OpenRouterError
from videome.planner import PlannerError, ShotPlanner
from videome.review import ReviewError, ReviewGate
from videome.settings import PROJECT_ROOT, load_settings, read_api_key
from videome.shots import ShotError, ShotRunner
from videome.vault import IMAGE_SUFFIXES, Vault, VaultError, slugify

STATIC_DIR = Path(__file__).resolve().parent / "static"
MEDIA_PREFIXES = ("assets", "characters", "shots", "exports", "briefs")
SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")
KEY_PATTERN = re.compile(r"(sk-or-[A-Za-z0-9_-]+|Bearer\s+\S+)", re.IGNORECASE)


class WebError(ValueError):
    """Raised when a UI request cannot be completed."""


def redact_secrets(text: str, extra: str | None = None) -> str:
    cleaned = str(text or "")
    key = (extra or os.environ.get("OPENROUTER_API_KEY") or "").strip()
    if key:
        cleaned = cleaned.replace(key, "[redacted]")
    return KEY_PATTERN.sub("[redacted]", cleaned)


class VideomeApp:
    def __init__(self, root: Path | None = None):
        self.root = Path(root) if root else PROJECT_ROOT
        self.settings = load_settings(self.root / "config" / "settings.yaml")
        self.vault = Vault(root=self.root, settings=self.settings)
        self.analyzer = Analyzer(root=self.root, settings=self.settings)
        self.planner = ShotPlanner(root=self.root, settings=self.settings, vault=self.vault)
        self.runner = ShotRunner(root=self.root, settings=self.settings)
        self.review = ReviewGate(root=self.root, runner=self.runner)
        self.assembler = Assembler(
            root=self.root,
            settings=self.settings,
            review=self.review,
        )
        self.assets_dir = self.root / "assets"
        self.briefs_dir = self.root / "briefs"
        self.shots_dir = self.root / "shots"
        self.exports_dir = self.root / "exports"
        self.lock = threading.Lock()
        self.busy = False
        self.busy_action = None

    def state(self) -> dict:
        brief = self._read_json(self.briefs_dir / "content_brief.json")
        plan = self._read_json(self.briefs_dir / "shot_plan.json")
        summary = self._read_json(self.exports_dir / "project_summary.json")
        characters = []
        for manifest in self.vault.list_entries():
            characters.append(self._character_payload(manifest))
        shots = self._list_generated_shots()
        sequence = []
        try:
            sequence = [
                {
                    "shot_id": item.get("shot_id"),
                    "prompt": item.get("prompt"),
                    "cost_usd": item.get("cost_usd"),
                    "clip_url": self._media_url(item.get("clip_path")),
                }
                for item in self.review.get_approved_sequence()
            ]
        except ReviewError:
            sequence = []
        reel_path = self.exports_dir / "reel.mp4"
        return {
            "api_key_present": bool(read_api_key(self.settings)),
            "api_key_env": self.settings["openrouter"]["api_key_env"],
            "ffmpeg_present": bool(shutil.which("ffmpeg")),
            "busy": self.busy,
            "busy_action": self.busy_action,
            "assets": self._list_assets(),
            "characters": characters,
            "brief": brief,
            "plan": plan,
            "shots": shots,
            "sequence": sequence,
            "summary": summary,
            "reel_url": self._media_url(reel_path) if reel_path.is_file() else None,
            "costs": self._cost_summary(brief, shots, summary),
            "styles": ["kids_book", "explainer", "marketing"],
        }

    def upload_images(self, files: list[tuple[str, bytes]]) -> list[dict]:
        if not files:
            raise WebError("Choose at least one image")
        self.assets_dir.mkdir(parents=True, exist_ok=True)
        saved = []
        for filename, data in files:
            suffix = Path(filename).suffix.lower()
            if suffix not in IMAGE_SUFFIXES:
                raise WebError(f"Unsupported image type: {suffix or filename}")
            if not data:
                raise WebError(f"Empty image: {filename}")
            destination = _unique_path(self.assets_dir / _safe_filename(filename))
            destination.write_bytes(data)
            saved.append(self._asset_payload(destination))
        return saved

    def register_character(self, payload: dict) -> dict:
        name = str(payload.get("name") or "").strip()
        images = payload.get("images") or []
        if not name:
            raise WebError("Character name is required")
        if not images:
            raise WebError("Choose at least one image")
        views = payload.get("views")
        manifest = self.vault.register(
            name,
            images,
            kind=str(payload.get("kind") or "character"),
            style_notes=str(payload.get("style_notes") or ""),
            views=views if views else None,
        )
        manifest = self.vault.set_approved(manifest["name"], False)
        return self._character_payload(manifest)

    def approve_character(self, name: str) -> dict:
        return self._character_payload(self.vault.approve(name))

    def fill_views(self, name: str) -> dict:
        result = self.vault.fill_missing_views(name)
        result["character"] = self._character_payload(result["manifest"])
        return result

    def analyze(self, text: str, image_paths: list[str] | None = None) -> dict:
        paths = image_paths if image_paths is not None else [
            item["path"] for item in self._list_assets()
        ]
        written = self.analyzer.analyze_input(text, paths)
        return load_content_brief(Path(written))

    def plan(self, style: str | None = None) -> dict:
        brief_path = self.briefs_dir / "content_brief.json"
        shots = self.planner.plan_shots(brief_path, style=style or None)
        plan = self._read_json(self.briefs_dir / "shot_plan.json") or {}
        plan["shots"] = shots
        return plan

    def generate_shot(self, shot_id: str) -> dict:
        planned = self._planned_shot(shot_id)
        if planned.get("kind") == "image":
            character = planned.get("character") or (planned.get("character_references") or [None])[0]
            if not character:
                raise WebError(f"{shot_id} is missing a character name")
            result = self.vault.fill_missing_views(character)
            return {
                "kind": "image",
                "shot_id": shot_id,
                "generated": result.get("generated") or [],
                "skipped": result.get("skipped"),
                "character": self._character_payload(result["manifest"]),
            }

        spec = self._video_spec(planned)
        clip_path, metadata = self.runner.generate_shot(spec)
        return {
            "kind": "video",
            "shot_id": metadata.get("shot_id"),
            "clip_path": clip_path,
            "clip_url": self._media_url(clip_path),
            "metadata": metadata,
        }

    def approve_shot(self, shot_id: str) -> dict:
        return self.review.approve_shot(shot_id)

    def reject_shot(
        self,
        shot_id: str,
        *,
        prompt: str | None = None,
        regenerate: bool = False,
    ) -> dict:
        metadata = self.review.reject_shot(
            shot_id,
            prompt=prompt,
            regenerate=regenerate,
        )
        if metadata.get("clip_path"):
            metadata = dict(metadata)
            metadata["clip_url"] = self._media_url(metadata.get("clip_path"))
        return metadata

    def export_reel(self, payload: dict) -> dict:
        music_path = payload.get("music_path")
        summary = self.assembler.assemble_reel(
            crossfade=bool(payload.get("crossfade")),
            chain_frames=not bool(payload.get("no_chain")),
            voiceover=bool(payload.get("voiceover")),
            voiceover_text=payload.get("voiceover_text"),
            music_path=music_path,
            long_version=bool(payload.get("long_version")),
        )
        summary["reel_url"] = self._media_url(summary.get("reel_path"))
        if summary.get("long_path"):
            summary["long_url"] = self._media_url(summary.get("long_path"))
        return summary

    def media_file(self, relative: str) -> Path:
        cleaned = unquote(relative).lstrip("/")
        if not cleaned or ".." in Path(cleaned).parts:
            raise WebError("Invalid media path")
        prefix = Path(cleaned).parts[0] if Path(cleaned).parts else ""
        if prefix not in MEDIA_PREFIXES:
            raise WebError("Media path is not allowed")
        path = (self.root / cleaned).resolve()
        try:
            path.relative_to(self.root.resolve())
        except ValueError as error:
            raise WebError("Invalid media path") from error
        if not path.is_file():
            raise WebError("File not found")
        return path

    def run_locked(self, action: str, callback):
        with self.lock:
            if self.busy:
                raise WebError(f"Already running: {self.busy_action}")
            self.busy = True
            self.busy_action = action
        try:
            return callback()
        finally:
            with self.lock:
                self.busy = False
                self.busy_action = None

    def _video_spec(self, planned: dict) -> dict:
        spec = {
            "shot_id": planned.get("shot_id"),
            "prompt": planned.get("prompt"),
            "model": planned.get("model"),
            "duration": planned.get("duration"),
            "resolution": planned.get("resolution"),
            "aspect_ratio": planned.get("aspect_ratio") or "9:16",
        }
        references = list(planned.get("reference_images") or [])
        first_frame = planned.get("first_frame")
        last_frame = planned.get("last_frame")
        if planned.get("chain_from_previous") and not references and not first_frame:
            previous = self._previous_last_frame(planned.get("shot_id"))
            if previous:
                first_frame = previous
        if references:
            spec["reference_images"] = references
        if first_frame:
            spec["first_frame"] = first_frame
        if last_frame:
            spec["last_frame"] = last_frame
        return spec

    def _previous_last_frame(self, shot_id: str | None) -> str | None:
        plan = self._read_json(self.briefs_dir / "shot_plan.json") or {}
        video_ids = [
            item.get("shot_id")
            for item in (plan.get("shots") or [])
            if item.get("kind") != "image"
        ]
        if not shot_id or shot_id not in video_ids:
            return None
        index = video_ids.index(shot_id)
        if index == 0:
            return None
        previous_id = video_ids[index - 1]
        last_frame = self.shots_dir / str(previous_id) / "last_frame.png"
        if last_frame.is_file():
            return str(last_frame.resolve())
        return None

    def _planned_shot(self, shot_id: str) -> dict:
        plan = self._read_json(self.briefs_dir / "shot_plan.json")
        if not plan:
            raise WebError("Plan shots before generating")
        for item in plan.get("shots") or []:
            if item.get("shot_id") == shot_id:
                return item
        raise WebError(f"No planned shot named '{shot_id}'")

    def _list_assets(self) -> list[dict]:
        if not self.assets_dir.is_dir():
            return []
        items = []
        for path in sorted(self.assets_dir.iterdir()):
            if path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES:
                items.append(self._asset_payload(path))
        return items

    def _asset_payload(self, path: Path) -> dict:
        return {
            "name": path.name,
            "path": str(path.resolve()),
            "url": self._media_url(path),
        }

    def _character_payload(self, manifest: dict) -> dict:
        slug = manifest.get("slug") or slugify(str(manifest.get("name") or "character"))
        folder = self.vault.characters_dir / slug
        images = []
        for item in manifest.get("images") or []:
            image_path = folder / str(item.get("path") or "")
            images.append(
                {
                    **item,
                    "url": self._media_url(image_path) if image_path.is_file() else None,
                    "cost_usd": item.get("cost_usd"),
                }
            )
        payload = dict(manifest)
        payload["images"] = images
        payload["approved"] = bool(manifest.get("approved"))
        return payload

    def _list_generated_shots(self) -> list[dict]:
        shots = []
        if not self.shots_dir.is_dir():
            return shots
        for folder in sorted(self.shots_dir.iterdir()):
            metadata_path = folder / "metadata.json"
            if not folder.is_dir() or not metadata_path.is_file():
                continue
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            clip = folder / "clip.mp4"
            shots.append(
                {
                    "shot_id": metadata.get("shot_id") or folder.name,
                    "prompt": metadata.get("prompt"),
                    "model": metadata.get("model"),
                    "cost_usd": metadata.get("cost_usd"),
                    "approval_status": metadata.get("approval_status") or "pending",
                    "locked": bool(metadata.get("locked")),
                    "duration": metadata.get("duration"),
                    "clip_url": self._media_url(clip) if clip.is_file() else None,
                    "last_frame_url": self._media_url(folder / "last_frame.png")
                    if (folder / "last_frame.png").is_file()
                    else None,
                }
            )
        return shots

    def _cost_summary(self, brief: dict | None, shots: list[dict], summary: dict | None) -> dict:
        items = []
        total = 0.0
        known = False
        if brief and brief.get("cost_usd") is not None:
            items.append({"label": "Analyze", "cost_usd": brief.get("cost_usd")})
            added, known = _add_cost(total, known, brief.get("cost_usd"))
            total = added
        for character in self.vault.list_entries():
            for image in character.get("images") or []:
                if image.get("cost_usd") is not None:
                    items.append(
                        {
                            "label": f"{character.get('name')} {image.get('view')}",
                            "cost_usd": image.get("cost_usd"),
                        }
                    )
                    added, known = _add_cost(total, known, image.get("cost_usd"))
                    total = added
        for shot in shots:
            if shot.get("cost_usd") is not None:
                items.append({"label": shot.get("shot_id"), "cost_usd": shot.get("cost_usd")})
                added, known = _add_cost(total, known, shot.get("cost_usd"))
                total = added
        log_total, log_known = self._log_total()
        if log_known:
            total = log_total
            known = True
        if summary and summary.get("total_cost_usd") is not None:
            items.append({"label": "Export summary", "cost_usd": summary.get("total_cost_usd")})
        return {
            "known": known,
            "total_usd": round(total, 6) if known else None,
            "items": items,
        }

    def _log_total(self) -> tuple[float, bool]:
        path = self.root / "logs" / "generations.jsonl"
        if not path.is_file():
            return 0.0, False
        total = 0.0
        known = False
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if record.get("cost_usd") is None:
                continue
            try:
                total += float(record["cost_usd"])
                known = True
            except (TypeError, ValueError):
                continue
        return total, known

    def _media_url(self, path: str | Path | None) -> str | None:
        if not path:
            return None
        file_path = Path(path)
        if not file_path.is_absolute():
            file_path = (self.root / file_path).resolve()
        else:
            file_path = file_path.resolve()
        try:
            relative = file_path.relative_to(self.root.resolve())
        except ValueError:
            return None
        if not file_path.is_file():
            return None
        return "/media/" + relative.as_posix()

    def _read_json(self, path: Path) -> dict | None:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None


def make_handler(app: VideomeApp):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            message = redact_secrets(format % args)
            super().log_message("%s", message)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            try:
                if parsed.path in {"/", "/index.html"}:
                    self._send_file(STATIC_DIR / "index.html", "text/html; charset=utf-8")
                    return
                if parsed.path.startswith("/static/"):
                    relative = parsed.path[len("/static/") :]
                    self._send_static(relative)
                    return
                if parsed.path == "/api/state":
                    self._send_json(200, app.state())
                    return
                if parsed.path.startswith("/media/"):
                    media = app.media_file(parsed.path[len("/media/") :])
                    mime = mimetypes.guess_type(media.name)[0] or "application/octet-stream"
                    self._send_file(media, mime)
                    return
                self._send_json(404, {"error": "Not found"})
            except WebError as error:
                self._send_json(404, {"error": str(error)})
            except Exception as error:
                self._send_json(500, {"error": redact_secrets(str(error))})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            try:
                if parsed.path == "/api/upload":
                    files = self._read_uploads()
                    saved = app.upload_images(files)
                    self._send_json(200, {"assets": saved, "state": app.state()})
                    return

                payload = self._read_json()
                if parsed.path == "/api/characters/register":
                    character = app.register_character(payload)
                    self._send_json(200, {"character": character, "state": app.state()})
                    return
                if parsed.path == "/api/characters/approve":
                    character = app.approve_character(str(payload.get("name") or ""))
                    self._send_json(200, {"character": character, "state": app.state()})
                    return
                if parsed.path == "/api/characters/fill-views":
                    result = app.run_locked(
                        "fill-views",
                        lambda: app.fill_views(str(payload.get("name") or "")),
                    )
                    self._send_json(200, {"result": result, "state": app.state()})
                    return
                if parsed.path == "/api/analyze":
                    brief = app.run_locked(
                        "analyze",
                        lambda: app.analyze(
                            str(payload.get("text") or ""),
                            payload.get("images"),
                        ),
                    )
                    self._send_json(200, {"brief": brief, "state": app.state()})
                    return
                if parsed.path == "/api/plan":
                    plan = app.plan(payload.get("style"))
                    self._send_json(200, {"plan": plan, "state": app.state()})
                    return
                if parsed.path == "/api/shots/generate":
                    result = app.run_locked(
                        "generate-shot",
                        lambda: app.generate_shot(str(payload.get("shot_id") or "")),
                    )
                    self._send_json(200, {"result": result, "state": app.state()})
                    return
                if parsed.path == "/api/shots/approve":
                    metadata = app.approve_shot(str(payload.get("shot_id") or ""))
                    self._send_json(200, {"metadata": metadata, "state": app.state()})
                    return
                if parsed.path == "/api/shots/reject":
                    metadata = app.run_locked(
                        "reject-shot",
                        lambda: app.reject_shot(
                            str(payload.get("shot_id") or ""),
                            prompt=payload.get("prompt"),
                            regenerate=bool(payload.get("regenerate")),
                        ),
                    )
                    self._send_json(200, {"metadata": metadata, "state": app.state()})
                    return
                if parsed.path == "/api/export":
                    summary = app.run_locked("export", lambda: app.export_reel(payload))
                    self._send_json(200, {"summary": summary, "state": app.state()})
                    return
                self._send_json(404, {"error": "Not found"})
            except MissingAPIKeyError as error:
                self._send_json(400, {"error": redact_secrets(str(error)), "needs_key": True})
            except (
                WebError,
                VaultError,
                ShotError,
                ReviewError,
                AnalyzerError,
                PlannerError,
                AssemblerError,
                OpenRouterError,
            ) as error:
                self._send_json(400, {"error": redact_secrets(str(error))})
            except Exception as error:
                traceback.print_exc()
                self._send_json(500, {"error": redact_secrets(str(error))})

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            if not raw:
                return {}
            try:
                data = json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError as error:
                raise WebError("Request body must be JSON") from error
            if not isinstance(data, dict):
                raise WebError("Request body must be a JSON object")
            return data

        def _read_uploads(self) -> list[tuple[str, bytes]]:
            content_type = self.headers.get("Content-Type") or ""
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            if "multipart/form-data" not in content_type:
                raise WebError("Upload must be multipart/form-data")
            return parse_multipart(content_type, body)

        def _send_static(self, relative: str) -> None:
            if not relative or ".." in Path(relative).parts:
                raise WebError("Invalid static path")
            path = (STATIC_DIR / relative).resolve()
            try:
                path.relative_to(STATIC_DIR.resolve())
            except ValueError as error:
                raise WebError("Invalid static path") from error
            if not path.is_file():
                self._send_json(404, {"error": "Not found"})
                return
            mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            self._send_file(path, mime)

        def _send_file(self, path: Path, content_type: str) -> None:
            data = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _send_json(self, status: int, payload: dict) -> None:
            data = json.dumps(payload, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

    return Handler


def serve(host: str = "127.0.0.1", port: int = 8765, root: Path | None = None) -> None:
    app = VideomeApp(root=root)
    server = ThreadingHTTPServer((host, port), make_handler(app))
    print(f"Videome UI: http://{host}:{port}")
    print("Reads OPENROUTER_API_KEY from the environment. The key is never written to a file.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()


def parse_multipart(content_type: str, body: bytes) -> list[tuple[str, bytes]]:
    match = re.search(r"boundary=([^;]+)", content_type)
    if not match:
        raise WebError("Upload is missing a multipart boundary")
    boundary = match.group(1).strip().strip('"').encode("utf-8")
    files = []
    for part in body.split(b"--" + boundary):
        if not part or part in {b"--", b"--\r\n", b"\r\n"}:
            continue
        if part.startswith(b"--"):
            continue
        header_blob, _, data = part.partition(b"\r\n\r\n")
        if not _:
            continue
        headers = header_blob.decode("utf-8", errors="replace")
        if "filename=" not in headers:
            continue
        filename_match = re.search(r'filename="([^"]*)"', headers)
        filename = filename_match.group(1) if filename_match else "upload.png"
        if data.endswith(b"\r\n"):
            data = data[:-2]
        files.append((filename, data))
    return files


def _safe_filename(name: str) -> str:
    base = Path(name).name
    cleaned = SAFE_NAME.sub("-", base).strip(".-")
    return cleaned or "upload.png"


def _unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    stem = path.stem
    suffix = path.suffix
    counter = 2
    while True:
        candidate = path.with_name(f"{stem}-{counter}{suffix}")
        if not candidate.exists():
            return candidate
        counter += 1


def _add_cost(total: float, known: bool, value: object) -> tuple[float, bool]:
    try:
        return total + float(value), True
    except (TypeError, ValueError):
        return total, known


if __name__ == "__main__":
    serve()
