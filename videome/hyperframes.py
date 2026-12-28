"""Optional HyperFrames packaging and export layer alongside FFmpeg."""

from __future__ import annotations

import html
import json
import shutil
import subprocess
from pathlib import Path

from videome.assembler import _clip_path, _duration
from videome.review import ReviewGate
from videome.settings import PROJECT_ROOT, load_settings


class HyperFramesError(ValueError):
    """Raised when a HyperFrames composition cannot be generated."""


THEMES = {
    "clean": {
        "accent": "#5554ec",
        "card_bg": "rgba(17, 24, 39, 0.72)",
        "title_bg": "linear-gradient(180deg, rgba(17,24,39,0.72) 0%, rgba(17,24,39,0.18) 60%, transparent 100%)",
        "outro_bg": "linear-gradient(180deg, rgba(17,24,39,0.55) 0%, rgba(17,24,39,0.92) 100%)",
        "font": "-apple-system, BlinkMacSystemFont, 'Inter', 'Segoe UI', system-ui, sans-serif",
        "radius": "18px",
        "pill_bg": "#ffffff",
        "pill_ink": "#111827",
    },
    "playful": {
        "accent": "#f97316",
        "card_bg": "rgba(255, 251, 235, 0.94)",
        "title_bg": "linear-gradient(180deg, rgba(249,115,22,0.55) 0%, rgba(251,191,36,0.12) 60%, transparent 100%)",
        "outro_bg": "linear-gradient(180deg, rgba(124,45,18,0.45) 0%, rgba(234,88,12,0.92) 100%)",
        "font": "'Nunito', 'Rounded Mplus 1c', 'Trebuchet MS', system-ui, sans-serif",
        "radius": "26px",
        "pill_bg": "#fff7ed",
        "pill_ink": "#7c2d12",
    },
    "bold": {
        "accent": "#facc15",
        "card_bg": "rgba(0, 0, 0, 0.86)",
        "title_bg": "linear-gradient(180deg, rgba(0,0,0,0.82) 0%, rgba(0,0,0,0.25) 60%, transparent 100%)",
        "outro_bg": "linear-gradient(180deg, rgba(0,0,0,0.55) 0%, rgba(0,0,0,0.95) 100%)",
        "font": "'Inter', 'Arial Black', system-ui, sans-serif",
        "radius": "10px",
        "pill_bg": "#facc15",
        "pill_ink": "#000000",
    },
}


def _cmd_version(binary: str, flag: str = "-version") -> str | None:
    path = shutil.which(binary)
    if not path:
        return None
    try:
        out = subprocess.run([path, flag], capture_output=True, text=True, timeout=5)
        line = (out.stdout or out.stderr or "").strip().splitlines()[0]
        return line[:80] if line else "installed"
    except Exception:
        return "installed"


def check_engines() -> dict:
    """Report availability of FFmpeg, ffprobe, Node.js, and the HyperFrames CLI."""
    ffmpeg_ver = _cmd_version("ffmpeg", "-version")
    ffprobe_ver = _cmd_version("ffprobe", "-version")
    node_ver = _cmd_version("node", "--version")
    hf_path = shutil.which("hyperframes")
    return {
        "ffmpeg": {"available": bool(ffmpeg_ver), "version": ffmpeg_ver},
        "ffprobe": {"available": bool(ffprobe_ver), "version": ffprobe_ver},
        "node": {"available": bool(node_ver), "version": node_ver},
        "hyperframes": {
            "cli_installed": bool(hf_path),
            "binary": hf_path,
            "install_hint": "npm install -g hyperframes",
        },
    }


def _brief_data(root: Path, brief_path: str | Path | None) -> dict:
    path = Path(brief_path) if brief_path else root / "briefs" / "content_brief.json"
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            return {}
    return {}


def _caption_for_shot(index: int, shot: dict, beats: list[dict]) -> str:
    if index < len(beats):
        summary = str(beats[index].get("summary") or "").strip()
        if summary:
            return summary
    action = str(shot.get("action") or "").strip()
    if action:
        return action
    prompt = str(shot.get("prompt") or "").strip()
    return prompt.split("Camera:")[0].strip()[:120]


def _safe_duration(clip: Path, fallback: object) -> float:
    try:
        dur = _duration(clip)
        if dur > 0:
            return round(dur, 2)
    except Exception:
        pass
    try:
        val = float(fallback or 4.0)
        return round(val if val > 0 else 4.0, 2)
    except (TypeError, ValueError):
        return 4.0


def build_hyperframes_html(
    *,
    width: int,
    height: int,
    fps: int,
    total_duration: float,
    clips: list[dict],
    title: str,
    outro: str,
    show_captions: bool,
    theme_name: str,
    audio_rel: str | None = None,
    music_rel: str | None = None,
    music_volume: float = 0.18,
) -> str:
    """Return a self-contained HyperFrames HTML composition with a seekable timeline."""
    theme = THEMES.get(theme_name, THEMES["clean"])
    esc = html.escape

    video_els = [
        f'    <video id="vid-{i}" class="clip shot-video" src="{esc(c["src"])}" '
        f'data-start="{c["start"]:.2f}" data-duration="{c["duration"]:.2f}" '
        f'data-track-index="1" muted playsinline preload="auto"></video>'
        for i, c in enumerate(clips)
    ]
    audio_els = []
    if audio_rel:
        audio_els.append(
            f'    <audio id="voiceover" class="clip" src="{esc(audio_rel)}" '
            f'data-start="0.00" data-duration="{total_duration:.2f}" data-track-index="4"></audio>'
        )
    if music_rel:
        audio_els.append(
            f'    <audio id="music" class="clip" src="{esc(music_rel)}" '
            f'data-start="0.00" data-duration="{total_duration:.2f}" data-track-index="5" '
            f'data-volume="{music_volume:.2f}"></audio>'
        )

    intro_html = ""
    intro_dur = min(2.4, total_duration)
    if title.strip():
        intro_html = (
            f'    <div id="intro-card" class="clip intro-overlay" '
            f'data-start="0.00" data-duration="{intro_dur:.2f}" data-track-index="2">'
            f'<div class="intro-badge">HOOK</div>'
            f'<h1 class="intro-title">{esc(title.strip())}</h1>'
            f'</div>'
        )

    outro_html = ""
    outro_dur = min(1.8, round(total_duration * 0.4, 2)) if outro.strip() else 0.0
    outro_start = max(0.0, round(total_duration - outro_dur, 2))
    if outro.strip():
        outro_html = (
            f'    <div id="outro-card" class="clip outro-overlay" '
            f'data-start="{outro_start:.2f}" data-duration="{outro_dur:.2f}" data-track-index="6">'
            f'<div class="outro-pill">{esc(outro.strip())}</div>'
            f'</div>'
        )

    caption_els = []
    if show_captions:
        for i, c in enumerate(clips):
            if not c.get("caption"):
                continue
            cap_end = c["start"] + c["duration"] - 0.15
            if outro.strip():
                cap_end = min(cap_end, outro_start - 0.1)
            cap_dur = round(cap_end - c["start"], 2)
            if cap_dur >= 0.4:
                caption_els.append(
                    f'    <div id="cap-{i}" class="clip caption-wrap" '
                    f'data-start="{c["start"]:.2f}" data-duration="{cap_dur:.2f}" '
                    f'data-track-index="3"><div class="caption-box">{esc(c["caption"])}</div></div>'
                )

    cap_ink = "#7c2d12" if theme_name == "playful" else "#ffffff"
    caption_size = 28 if width <= 720 else 38
    intro_size = 44 if width <= 720 else 62

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{esc(title.strip() or "Videome Reel")}</title>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    width: {width}px;
    height: {height}px;
    overflow: hidden;
    background: #0d1016;
    font-family: {theme["font"]};
  }}
  #main {{
    position: relative;
    width: {width}px;
    height: {height}px;
    overflow: hidden;
    background: #0d1016;
  }}
  .clip {{
    position: absolute;
    inset: 0;
  }}
  .shot-video {{
    width: 100%;
    height: 100%;
    object-fit: cover;
  }}
  .intro-overlay {{
    display: flex;
    flex-direction: column;
    justify-content: flex-start;
    padding: 96px 48px 48px;
    background: {theme["title_bg"]};
    pointer-events: none;
  }}
  .intro-badge {{
    align-self: flex-start;
    background: {theme["accent"]};
    color: { "#000" if theme_name == "bold" else "#fff" };
    font-size: 15px;
    font-weight: 800;
    letter-spacing: 0.12em;
    padding: 6px 14px;
    border-radius: 99px;
    margin-bottom: 16px;
  }}
  .intro-title {{
    color: #fff;
    font-size: {intro_size}px;
    line-height: 1.12;
    font-weight: 800;
    letter-spacing: -0.02em;
    text-shadow: 0 4px 20px rgba(0,0,0,0.45);
    max-width: 92%;
  }}
  .caption-wrap {{
    display: flex;
    align-items: flex-end;
    justify-content: center;
    padding: 0 36px 92px;
    pointer-events: none;
  }}
  .caption-box {{
    background: {theme["card_bg"]};
    color: {cap_ink};
    font-size: {caption_size}px;
    line-height: 1.3;
    font-weight: 700;
    text-align: center;
    padding: 14px 22px;
    border-radius: {theme["radius"]};
    backdrop-filter: blur(8px);
    box-shadow: 0 10px 28px rgba(0,0,0,0.32);
    max-width: 94%;
  }}
  .outro-overlay {{
    display: flex;
    align-items: flex-end;
    justify-content: center;
    padding: 64px 40px 140px;
    background: {theme["outro_bg"]};
    pointer-events: none;
  }}
  .outro-pill {{
    background: {theme["pill_bg"]};
    color: {theme["pill_ink"]};
    font-size: 32px;
    font-weight: 800;
    text-align: center;
    padding: 18px 34px;
    border-radius: 99px;
    box-shadow: 0 12px 30px rgba(0,0,0,0.38);
  }}
</style>
</head>
<body>
  <div id="main"
       data-composition-id="main"
       data-start="0"
       data-width="{width}"
       data-height="{height}"
       data-duration="{total_duration:.2f}"
       data-fps="{fps}">
{chr(10).join(video_els)}
{intro_html}
{chr(10).join(caption_els)}
{outro_html}
{chr(10).join(audio_els)}
  </div>
<script>
// Minimal seekable timeline with zero external dependencies (offline-safe & deterministic).
(function () {{
  const total = {total_duration:.2f};
  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
  const easeOut = t => 1 - Math.pow(1 - clamp(t, 0, 1), 3);

  const animateClip = (el, t, fadeIn, fadeOut, liftPx) => {{
    if (!el) return;
    const s = parseFloat(el.dataset.start || "0");
    const d = parseFloat(el.dataset.duration || "0");
    const e = s + d;
    if (t < s || t > e) {{
      el.style.opacity = "0";
      return;
    }}
    const enter = fadeIn > 0 ? easeOut((t - s) / fadeIn) : 1;
    const exit = fadeOut > 0 ? clamp((e - t) / fadeOut, 0, 1) : 1;
    el.style.opacity = String(Math.min(enter, exit));
    if (liftPx) {{
      el.style.transform = `translateY(${{(1 - enter) * liftPx}}px)`;
    }}
  }};

  const applyAt = (rawTime) => {{
    const t = clamp(Number(rawTime) || 0, 0, total);
    const intro = document.getElementById("intro-card");
    if (intro) animateClip(intro, t, 0.45, 0.45, 22);
    document.querySelectorAll(".caption-wrap").forEach(el => {{
      const inner = el.querySelector(".caption-box") || el;
      animateClip(el, t, 0.25, 0.25, 0);
      if (inner !== el) {{
        const s = parseFloat(el.dataset.start || "0");
        const enter = easeOut((t - s) / 0.28);
        inner.style.transform = `translateY(${{(1 - enter) * 14}}px)`;
      }}
    }});
    const outro = document.getElementById("outro-card");
    if (outro) animateClip(outro, t, 0.4, 0.0, 20);
  }};

  // Register on HyperFrames runtime timeline hook.
  window.__timelines = window.__timelines || {{}};
  window.__timelines["main"] = {{
    duration: () => total,
    seek: (t) => applyAt(t),
    pause: () => {{}},
  }};

  // Preview playback in a normal browser when opened directly.
  if (!window.__hyperframes) {{
    const main = document.getElementById("main");
    const fit = () => {{
      const scale = Math.min(window.innerWidth / {width}, window.innerHeight / {height}, 1);
      document.documentElement.style.width = "100vw";
      document.documentElement.style.height = "100vh";
      document.body.style.width = "100vw";
      document.body.style.height = "100vh";
      document.body.style.display = "flex";
      document.body.style.alignItems = "center";
      document.body.style.justifyContent = "center";
      document.body.style.background = "#090b10";
      main.style.transformOrigin = "center center";
      main.style.transform = `scale(${{scale}})`;
      main.style.boxShadow = "0 20px 60px rgba(0,0,0,0.55)";
    }};
    fit();
    window.addEventListener("resize", fit);

    const videos = [...document.querySelectorAll(".shot-video")];
    const startWall = performance.now();
    const tick = () => {{
      const t = ((performance.now() - startWall) / 1000) % total;
      applyAt(t);
      videos.forEach(v => {{
        const s = parseFloat(v.dataset.start || "0");
        const d = parseFloat(v.dataset.duration || "0");
        const active = t >= s && t < s + d;
        v.style.display = active ? "block" : "none";
        if (active && v.paused) v.play().catch(() => {{}});
        if (!active && !v.paused) v.pause();
      }});
      requestAnimationFrame(tick);
    }};
    applyAt(0);
    requestAnimationFrame(tick);
  }}
}})();
</script>
</body>
</html>
"""


def export_hyperframes(
    *,
    root: Path | None = None,
    title: str | None = None,
    outro: str | None = None,
    show_captions: bool = True,
    theme: str = "clean",
    music_path: str | Path | None = None,
    brief_path: str | Path | None = None,
    render: bool = False,
    review: ReviewGate | None = None,
) -> dict:
    """Package approved shots into exports/hyperframes/ and optionally render an MP4."""
    base = Path(root) if root else PROJECT_ROOT
    settings = load_settings(base / "config" / "settings.yaml")
    assembly = settings.get("assembly") or {}
    width = int(assembly.get("width") or 720)
    height = int(assembly.get("height") or 1280)
    fps = int(assembly.get("fps") or 24)

    gate = review or ReviewGate(root=base)
    shots = gate.get_approved_sequence()
    if not shots:
        raise HyperFramesError("No approved shots are locked into the sequence")

    brief = _brief_data(base, brief_path)
    beats = brief.get("beats") if isinstance(brief.get("beats"), list) else []
    hook_title = (title if title is not None else str(brief.get("main_message") or "")).strip()
    outro_text = (outro or "").strip()
    chosen_theme = theme if theme in THEMES else "clean"

    out_dir = base / "exports" / "hyperframes"
    assets_dir = out_dir / "assets"
    if out_dir.exists():
        shutil.rmtree(out_dir)
    assets_dir.mkdir(parents=True, exist_ok=True)

    clips = []
    cursor = 0.0
    for idx, shot in enumerate(shots):
        src_clip = _clip_path(base, shot)
        if not src_clip.is_file():
            raise HyperFramesError(f"Approved shot {shot.get('shot_id')} is missing its clip")
        dest_name = f"{idx:02d}-{shot.get('shot_id') or 'shot'}.mp4"
        shutil.copy2(src_clip, assets_dir / dest_name)
        dur = _safe_duration(src_clip, shot.get("duration"))
        clips.append(
            {
                "shot_id": shot.get("shot_id"),
                "src": f"assets/{dest_name}",
                "start": round(cursor, 2),
                "duration": dur,
                "caption": _caption_for_shot(idx, shot, beats),
            }
        )
        cursor += dur

    total_duration = round(max(cursor, 0.1), 2)

    audio_rel = None
    vo = base / "exports" / "voiceover.mp3"
    if vo.is_file():
        shutil.copy2(vo, assets_dir / "voiceover.mp3")
        audio_rel = "assets/voiceover.mp3"

    music_rel = None
    if music_path:
        mp = Path(music_path).expanduser()
        if mp.is_file():
            target_name = f"music{mp.suffix or '.mp3'}"
            shutil.copy2(mp, assets_dir / target_name)
            music_rel = f"assets/{target_name}"

    html_doc = build_hyperframes_html(
        width=width,
        height=height,
        fps=fps,
        total_duration=total_duration,
        clips=clips,
        title=hook_title,
        outro=outro_text,
        show_captions=show_captions,
        theme_name=chosen_theme,
        audio_rel=audio_rel,
        music_rel=music_rel,
        music_volume=float(assembly.get("music_volume") or 0.18),
    )
    index_path = out_dir / "index.html"
    index_path.write_text(html_doc, encoding="utf-8")

    output_mp4 = base / "exports" / "reel_hyperframes.mp4"
    engines = check_engines()
    rendered = False
    render_error = None

    if render:
        hf_bin = engines["hyperframes"]["binary"]
        cmd = (
            [hf_bin, "render", str(out_dir), "--output", str(output_mp4), "--fps", str(fps)]
            if hf_bin
            else None
        )
        if not cmd:
            render_error = "HyperFrames CLI is not installed (run: npm install -g hyperframes)."
        else:
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
                if proc.returncode == 0 and output_mp4.is_file():
                    rendered = True
                else:
                    render_error = (proc.stderr or proc.stdout or "hyperframes render failed").strip()[:400]
            except Exception as error:
                render_error = str(error)

    meta = {
        "composition_dir": str(out_dir.resolve()),
        "index_html": str(index_path.resolve()),
        "output_mp4": str(output_mp4.resolve()) if rendered else None,
        "rendered": rendered,
        "render_error": render_error,
        "theme": chosen_theme,
        "title": hook_title,
        "outro": outro_text,
        "show_captions": show_captions,
        "duration_seconds": total_duration,
        "width": width,
        "height": height,
        "fps": fps,
        "clips": clips,
        "cli_command": f"npx hyperframes render {out_dir} --output {output_mp4}",
    }
    (out_dir / "composition.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return meta
