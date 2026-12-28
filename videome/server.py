"""Web UI backend. Run: python -m videome.server  (then open the printed URL)."""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
import urllib.request
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from videome.analyzer import Analyzer
from videome.assembler import Assembler
from videome.hyperframes import HyperFramesError, check_engines, export_hyperframes
from videome.planner import ShotPlanner
from videome.review import ReviewGate
from videome.settings import OVERRIDES_PATH, PROJECT_ROOT, load_settings
from videome.shots import ShotRunner
from videome.vault import Vault

STATIC = Path(__file__).parent / "static"
PLAN_PATH = PROJECT_ROOT / "briefs" / "shot_plan.json"
BRIEF_PATH = PROJECT_ROOT / "briefs" / "content_brief.json"
LOG_PATH = PROJECT_ROOT / "logs" / "generations.jsonl"
API = "https://openrouter.ai/api/v1"

app = FastAPI(title="Videome")
_jobs: dict[str, dict] = {}  # shot_id -> {"state": running|done|error, "error": str}
_lock = threading.Lock()
_model_cache: dict[str, list] = {}


# ---------- helpers ----------
def _read_json(path: Path, default=None):
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return default


def _plan_shots() -> list[dict]:
    return (_read_json(PLAN_PATH, {}) or {}).get("shots", [])


def _save_plan(shots: list[dict]) -> None:
    data = _read_json(PLAN_PATH, {}) or {}
    data["shots"] = shots
    data["shot_count"] = len(shots)
    PLAN_PATH.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _shot_meta(shot_id: str) -> dict | None:
    return _read_json(PROJECT_ROOT / "shots" / shot_id / "metadata.json")


def _fetch(url: str, auth: bool = False) -> dict:
    headers = {"Accept": "application/json"}
    key = os.environ.get(load_settings()["openrouter"]["api_key_env"], "")
    if auth and key:
        headers["Authorization"] = f"Bearer {key}"
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as r:
        return json.loads(r.read())


# ---------- models ----------
@app.get("/api/models/{kind}")
def list_models(kind: str):
    """kind: llm | image | video | tts. Pulled live from OpenRouter."""
    if kind in _model_cache:
        return _model_cache[kind]
    try:
        if kind == "video":
            raw = _fetch(f"{API}/videos/models", auth=True)["data"]
        elif kind == "llm":
            raw = _fetch(f"{API}/models?output_modalities=text")["data"]
        elif kind == "image":
            raw = _fetch(f"{API}/models?output_modalities=image")["data"]
        elif kind == "tts":
            raw = _fetch(f"{API}/models?output_modalities=audio")["data"]
        else:
            raise HTTPException(404, "kind must be llm, image, video or tts")
    except HTTPException:
        raise
    except Exception as error:  # network or API failure
        raise HTTPException(502, f"Could not load models from OpenRouter: {error}")
    if kind == "video":
        raw = [m for m in raw if "upscale" not in m["id"]]
    out = []
    for m in raw:
        pricing = m.get("pricing") or {}
        out.append(
            {
                "id": m["id"],
                "name": m.get("name") or m["id"],
                "description": (m.get("description") or "")[:240],
                "pricing": pricing,
                "durations": m.get("supported_durations"),
                "resolutions": m.get("supported_resolutions"),
                "aspect_ratios": m.get("supported_aspect_ratios"),
                "frame_images": m.get("supported_frame_images"),
                "tasks": m.get("supported_tasks"),
            }
        )
    _model_cache[kind] = out
    return out


@app.get("/api/settings")
def get_settings():
    s = load_settings()
    return {
        "models": s["models"],
        "cost": s.get("cost", {}),
        "style_presets": list((s.get("style_presets") or {}).keys()),
        "api_key_set": bool(os.environ.get(s["openrouter"]["api_key_env"])),
    }


@app.put("/api/settings")
def put_settings(body: dict):
    current = _read_json(OVERRIDES_PATH, {}) or {}
    if isinstance(body.get("models"), dict):
        current.setdefault("models", {}).update(body["models"])
    if isinstance(body.get("cost"), dict):
        cost_in = dict(body["cost"])
        if "max_per_project_usd" in cost_in and cost_in["max_per_project_usd"] is not None:
            try:
                val = float(cost_in["max_per_project_usd"])
            except (TypeError, ValueError):
                raise HTTPException(400, "Cost limit must be a number")
            if val < 0:
                raise HTTPException(400, "Cost limit cannot be negative")
            cost_in["max_per_project_usd"] = val
        current.setdefault("cost", {}).update(cost_in)
    OVERRIDES_PATH.write_text(json.dumps(current, indent=2), encoding="utf-8")
    return get_settings()


# ---------- plan ----------
@app.post("/api/plan")
def make_plan(
    text: str = Form(...),
    style: str = Form(""),
    video_format: str = Form("auto"),
    cast_mode: str = Form("auto"),
    characters: str = Form(""),
    images: list[UploadFile] = File(default=[]),
):
    saved = []
    for up in images:
        if not up.filename:
            continue
        dest = PROJECT_ROOT / "assets" / Path(up.filename).name
        with dest.open("wb") as handle:
            shutil.copyfileobj(up.file, handle)
        saved.append(str(dest))
    selected_characters: list[str] | None = None
    if cast_mode == "selected":
        raw = characters.strip()
        if not raw:
            selected_characters = []
        else:
            try:
                parsed = json.loads(raw)
                selected_characters = [str(item) for item in parsed] if isinstance(parsed, list) else []
            except ValueError:
                selected_characters = [item.strip() for item in raw.split(",") if item.strip()]
    vault_entries = Vault().list_entries()
    if selected_characters is not None:
        wanted = {c.lower().strip() for c in selected_characters}
        cast_context = [
            e for e in vault_entries
            if str(e.get("slug") or "").lower() in wanted or str(e.get("name") or "").lower() in wanted
        ]
    else:
        cast_context = vault_entries
    try:
        brief = Analyzer().analyze_input(
            text,
            saved,
            video_format=video_format or "auto",
            cast=cast_context,
        )
        ShotPlanner().plan_shots(
            brief,
            style=style or None,
            selected_characters=selected_characters,
        )
    except Exception as error:
        import sys
        print(f"POST /api/plan error: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
        raise HTTPException(400, str(error))
    plan_data = _read_json(PLAN_PATH, {}) or {}
    return {
        "brief": _read_json(BRIEF_PATH),
        "shots": plan_data.get("shots", []),
        "selected_characters": plan_data.get("selected_characters", []),
    }


@app.get("/api/plan")
def get_plan():
    plan_data = _read_json(PLAN_PATH, {}) or {}
    return {
        "brief": _read_json(BRIEF_PATH),
        "shots": plan_data.get("shots", []),
        "selected_characters": plan_data.get("selected_characters", []),
    }


@app.put("/api/plan/shots/{shot_id}")
def edit_shot(shot_id: str, body: dict):
    shots = _plan_shots()
    for shot in shots:
        if shot["shot_id"] == shot_id:
            for key in ("prompt", "model", "duration", "resolution", "action"):
                if key in body:
                    if key == "duration" and body[key] not in (None, ""):
                        try:
                            val = int(body[key])
                        except (TypeError, ValueError):
                            raise HTTPException(400, "Duration must be an integer (seconds)")
                        video_cfg = load_settings().get("video") or {}
                        lo = int(video_cfg.get("min_duration_seconds") or 2)
                        hi = int(video_cfg.get("max_duration_seconds") or 30)
                        shot[key] = max(lo, min(hi, val))
                    else:
                        shot[key] = body[key]
            _save_plan(shots)
            return shot
    raise HTTPException(404, "unknown shot")


# ---------- shots ----------
def _shot_view(shot: dict) -> dict:
    sid = shot["shot_id"]
    meta = _shot_meta(sid) or {}
    job = _jobs.get(sid, {})
    status = "planned"
    if job.get("state") == "running":
        status = "generating"
    elif job.get("state") == "error":
        status = "error"
    elif meta:
        status = meta.get("approval_status", "pending")
    return {
        **shot,
        "status": status,
        "error": job.get("error"),
        "cost_usd": meta.get("cost_usd"),
        "clip_url": f"/files/shots/{sid}/clip.mp4" if meta else None,
    }


@app.get("/api/shots")
def list_shots():
    return [_shot_view(s) for s in _plan_shots() if s.get("kind") == "video"]


def _previous_last_frame(shot_id: str) -> str | None:
    ids = [s["shot_id"] for s in _plan_shots() if s.get("kind") == "video"]
    index = ids.index(shot_id)
    if index == 0:
        return None
    meta = _shot_meta(ids[index - 1]) or {}
    if meta.get("approval_status") == "approved":
        return meta.get("last_frame_path")
    return None


def _generate(shot: dict, prompt_override: str | None, regenerate: bool) -> None:
    sid = shot["shot_id"]
    try:
        keys = ("shot_id", "model", "prompt", "duration", "resolution", "aspect_ratio",
                "first_frame", "last_frame", "reference_images")
        spec = {k: shot[k] for k in keys if shot.get(k)}
        if prompt_override:
            spec["prompt"] = prompt_override
        if shot.get("chain_from_previous") and not spec.get("first_frame") and not spec.get("reference_images"):
            frame = _previous_last_frame(sid)
            if frame:
                spec["first_frame"] = frame
        if regenerate and _shot_meta(sid):
            ReviewGate()._archive_attempt(sid)
        ShotRunner().generate_shot(spec)
        _jobs[sid] = {"state": "done"}
    except Exception as error:
        _jobs[sid] = {"state": "error", "error": str(error)}


@app.post("/api/shots/{shot_id}/generate")
def generate(shot_id: str, body: dict | None = None):
    shot = next((s for s in _plan_shots() if s["shot_id"] == shot_id), None)
    if not shot:
        raise HTTPException(404, "unknown shot")
    with _lock:
        if _jobs.get(shot_id, {}).get("state") == "running":
            raise HTTPException(409, "already generating")
        _jobs[shot_id] = {"state": "running"}
    threading.Thread(
        target=_generate,
        args=(shot, (body or {}).get("prompt"), bool((body or {}).get("regenerate"))),
        daemon=True,
    ).start()
    return {"started": shot_id}


@app.post("/api/shots/{shot_id}/approve")
def approve(shot_id: str):
    try:
        return ReviewGate().approve_shot(shot_id)
    except Exception as error:
        raise HTTPException(400, str(error))


@app.post("/api/shots/{shot_id}/reject")
def reject(shot_id: str):
    try:
        return ReviewGate().reject_shot(shot_id)
    except Exception as error:
        raise HTTPException(400, str(error))


# ---------- export, cost, vault ----------
@app.post("/api/export")
def export(body: dict | None = None):
    try:
        return _export(body or {})
    except Exception as error:
        raise HTTPException(400, str(error))


@app.get("/api/cost")
def cost():
    total, entries = 0.0, 0
    if LOG_PATH.is_file():
        for line in LOG_PATH.read_text(encoding="utf-8").splitlines():
            try:
                total += float(json.loads(line).get("cost_usd") or 0)
                entries += 1
            except ValueError:
                pass
    limits = load_settings().get("cost", {})
    return {"total_usd": round(total, 4), "generations": entries,
            "limit_usd": limits.get("max_per_project_usd")}


@app.get("/api/characters")
def characters():
    return Vault().list_entries()


@app.post("/api/characters")
def add_character(name: str = Form(...), kind: str = Form("character"),
                  style_notes: str = Form(""), images: list[UploadFile] = File(...)):
    paths = []
    for up in images:
        if not up.filename:
            continue
        dest = PROJECT_ROOT / "assets" / Path(up.filename).name
        with dest.open("wb") as handle:
            shutil.copyfileobj(up.file, handle)
        paths.append(str(dest))
    if not paths:
        raise HTTPException(400, "At least one image file is required")
    try:
        return Vault().register(name, paths, kind=kind, style_notes=style_notes)
    except Exception as error:
        raise HTTPException(400, str(error))


@app.delete("/api/characters/{name}")
def remove_character(name: str):
    try:
        return Vault().remove_entry(name)
    except Exception as error:
        raise HTTPException(404, str(error))



# ---------- orchestrator ----------
_run: dict = {"state": "idle", "log": [], "current": None}
_stop = threading.Event()


def _log(message: str) -> None:
    _run["log"].append(message)
    del _run["log"][:-200]


def _spent() -> float:
    return cost()["total_usd"]


def _orchestrate(opts: dict) -> None:
    try:
        shots = [s for s in _plan_shots() if s.get("kind") == "video"]
        limit = load_settings().get("cost", {}).get("max_per_project_usd")
        for shot in shots:
            sid = shot["shot_id"]
            if _stop.is_set():
                _run["state"] = "stopped"; _log("Stopped."); return
            meta = _shot_meta(sid) or {}
            if meta.get("approval_status") == "approved":
                _log(f"{sid}: already approved, skipping"); continue
            if limit and _spent() >= float(limit):
                _run["state"] = "error"; _log(f"Cost limit ${limit} reached. Stopped before {sid}."); return
            _run["current"] = sid
            _log(f"{sid}: generating")
            _jobs[sid] = {"state": "running"}
            _generate(shot, None, bool(meta))
            if _jobs[sid].get("state") == "error":
                _run["state"] = "error"; _log(f"{sid}: {_jobs[sid]['error']}"); return
            if opts.get("auto_approve"):
                ReviewGate().approve_shot(sid); _log(f"{sid}: auto-approved")
            else:
                _run["state"] = "waiting"; _log(f"{sid}: waiting for your approve or reject")
                while not _stop.is_set():
                    status = (_shot_meta(sid) or {}).get("approval_status")
                    if status in ("approved", "rejected"):
                        break
                    time.sleep(2)
                _run["state"] = "running"
                _log(f"{sid}: {(_shot_meta(sid) or {}).get('approval_status')}")
        if _stop.is_set():
            _run["state"] = "stopped"; return
        _run["current"] = None
        if not ReviewGate().get_approved_sequence():
            _run["state"] = "error"; _log("No approved shots, nothing to export."); return
        _log("Exporting reel")
        summary = _export(opts)
        _log(f"Done: {summary.get('reel_path')}")
        _run["state"] = "done"
    except Exception as error:
        _run["state"] = "error"; _log(f"Error: {error}")


@app.post("/api/run")
def start_run(body: dict | None = None):
    if _run["state"] in ("running", "waiting"):
        raise HTTPException(409, "a run is already in progress")
    _stop.clear()
    _run.update(state="running", log=[], current=None)
    threading.Thread(target=_orchestrate, args=(body or {},), daemon=True).start()
    return _run


@app.post("/api/run/stop")
def stop_run():
    _stop.set()
    return _run


@app.get("/api/run")
def run_status():
    return _run


def _export(body: dict) -> dict:
    music = body.get("music_path")
    return Assembler().assemble_reel(
        crossfade=bool(body.get("crossfade")),
        voiceover=bool(body.get("voiceover")),
        long_version=bool(body.get("long")),
        music_path=music or None,
        brief_path=str(BRIEF_PATH) if BRIEF_PATH.is_file() else None,
    )


@app.get("/api/engines")
def engines_status():
    return check_engines()


@app.get("/api/export/status")
def export_status():
    ffmpeg_reel = PROJECT_ROOT / "exports" / "reel.mp4"
    hf_html = PROJECT_ROOT / "exports" / "hyperframes" / "index.html"
    hf_reel = PROJECT_ROOT / "exports" / "reel_hyperframes.mp4"
    return {
        "ffmpeg_reel_url": "/files/exports/reel.mp4" if ffmpeg_reel.is_file() else None,
        "hyperframes_html_url": "/files/exports/hyperframes/index.html" if hf_html.is_file() else None,
        "hyperframes_reel_url": "/files/exports/reel_hyperframes.mp4" if hf_reel.is_file() else None,
    }


@app.post("/api/export/hyperframes")
def export_hf(body: dict | None = None):
    body = body or {}
    try:
        return export_hyperframes(
            root=PROJECT_ROOT,
            title=body.get("hyperframes_title"),
            outro=body.get("hyperframes_outro"),
            show_captions=bool(body.get("hyperframes_captions", True)),
            theme=str(body.get("hyperframes_theme") or "clean"),
            music_path=body.get("music_path") or None,
            brief_path=str(BRIEF_PATH) if BRIEF_PATH.is_file() else None,
            render=bool(body.get("hyperframes_render")),
        )
    except HyperFramesError as error:
        raise HTTPException(400, str(error))
    except Exception as error:
        raise HTTPException(400, str(error))


@app.get("/api/export/latest")
def latest_export():
    reel = PROJECT_ROOT / "exports" / "reel.mp4"
    if not reel.is_file():
        raise HTTPException(404, "no reel yet")
    return "/files/exports/reel.mp4"


@app.post("/api/music")
def upload_music(file: UploadFile = File(...)):
    if not file.filename:
        raise HTTPException(400, "Missing audio filename")
    dest = PROJECT_ROOT / "assets" / Path(file.filename).name
    with dest.open("wb") as handle:
        shutil.copyfileobj(file.file, handle)
    return {"music_path": str(dest)}


@app.post("/api/characters/{name}/fill-views")
def fill_views(name: str):
    try:
        return Vault().fill_missing_views(name)
    except Exception as error:
        raise HTTPException(400, str(error))


@app.post("/api/project/archive")
def archive_project():
    """Move the current brief, plan, shots and exports into projects/<timestamp>/ and start fresh."""
    if _run["state"] in ("running", "waiting"):
        raise HTTPException(409, "stop the run first")
    dest = PROJECT_ROOT / "projects" / time.strftime("%Y%m%d-%H%M%S")
    dest.mkdir(parents=True, exist_ok=True)
    for folder in ("shots", "exports", "briefs"):
        src = PROJECT_ROOT / folder
        if src.is_dir() and any(p.name != ".gitkeep" for p in src.iterdir()):
            shutil.move(str(src), str(dest / folder))
            src.mkdir()
            (src / ".gitkeep").touch()
    _jobs.clear()
    _run.update(state="idle", log=[], current=None)
    return {"archived_to": str(dest)}

# ---------- static ----------
for folder in ("shots", "exports", "characters", "assets"):
    (PROJECT_ROOT / folder).mkdir(exist_ok=True)
    app.mount(f"/files/{folder}", StaticFiles(directory=PROJECT_ROOT / folder), name=folder)


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


def main() -> None:
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))


if __name__ == "__main__":
    main()
