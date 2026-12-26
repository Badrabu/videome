# Videome

Turn an article, a long post, or a kids-book marketing brief — plus images you already have — into short vertical reels. OpenRouter is the only model backend. Nothing large is downloaded locally.

This repository is a new project. It is not Hikaya.

**Current status: Phases 0–6 plus a local web UI.** The folder layout, settings, character vault, video job runner, review gate, input analyzer, shot planner, and assembler are built. A simple local page wraps those same Python modules so you can make a reel without the command line.

## What you need

- Python 3
- PyYAML (`pip install -r requirements.txt`)
- FFmpeg and ffprobe, to save last frames and assemble reels
- An [OpenRouter](https://openrouter.ai/) API key for live image, video, LLM, or TTS calls

Set the key in the environment. Do not paste it into `config/settings.yaml`.

```bash
export OPENROUTER_API_KEY="your-key-here"
```

The settings file names that variable as `openrouter.api_key_env`.

## Folder layout

```
characters/   one subfolder per character or anchor, each with manifest.json
assets/       original images copied in at registration
briefs/       content briefs
shots/        generated clips, last frames, and per-shot metadata
exports/      final reels and project summaries
config/       settings.yaml
logs/         generation cost log (created when a live generation runs)
videome/      Python package
```

## Settings

`config/settings.yaml` holds:

- OpenRouter base URLs and the API key environment variable
- Default and stronger models for LLM, image, video, and TTS
- Allowed aspect ratios, with default `9:16`
- Default resolution and clip duration
- Video poll interval, timeout, and submit retries
- Cost warnings and hard limits
- Style presets: `kids_book`, `explainer`, `marketing`

Phase 1 uses `models.image` (default `openai/gpt-image-2`). Phase 2 uses `models.video` (default `alibaba/wan-3.0`). Change any model ID in this file, or pass `--model` for one shot.

## How the phases will work

Build one phase at a time. After each phase, stop and wait for confirmation.

### Phase 0 — Project foundation (done)

Create the folders, settings, and this README.

### Phase 1 — Character and asset vault (done)

Store each character as a folder of reference images (front, side, 3/4, expression when available) plus a `manifest.json` with paths and short style notes. Register an existing article or post image as a character or anchor. If only one or two images exist, generate missing views with the OpenRouter image model. Interface: `get_character_references(character_name)` returns image paths.

Character consistency is required. You provide or approve the main characters.

### Phase 2 — Job runner (done)

A Python module talks to `https://openrouter.ai/api/v1/videos` through the shared OpenRouter client. It supports text-to-video, image-to-video, character reference images, and first-frame / last-frame control.

Rules for that runner:

- Never mix reference images and frame images in the same request
- Always send idempotency keys
- Handle 402, 429, and 503; on 503, retry with the same idempotency key so an already-started job is recovered instead of submitted twice
- Poll with exponential backoff
- Download the clip and save metadata (prompt, model, cost, references, duration, resolution)
- Save the last frame of every successful clip for later chaining

Interface: `generate_shot(shot_spec)` returns the clip path and metadata. Every generation is logged with cost.

### Phase 3 — Review gate (done)

After each shot, pause and show the clip, the prompt, and the cost. You approve or reject. A reject can regenerate with the same anchors or a small prompt change. Only approved shots lock into the sequence. Approval lives in the shot metadata.

### Phase 4 — Input analyzer (done)

Accept either an article or long post (text plus images) or a kids-book marketing brief. An OpenRouter LLM writes a Content Brief JSON: main message, beats, which images become anchors, which images to animate, suggested style preset, and rough shot count and duration.

Interface: `analyze_input(text, image_paths)` writes `content_brief.json`.

### Phase 5 — Shot planner and model router (done)

Turn a Content Brief, a style preset, and the vault into an ordered shot list. Each shot has duration, aspect ratio, camera and action, character references, whether to chain first/last frames, and a recommended model.

Router:

- Missing character view → image model
- Animate an existing photo or illustration → image-to-video
- New scene that needs strong character consistency → Wan-family model with references
- High motion or complex action → stronger, costlier model

Character anchors come from the vault automatically. Interface: `plan_shots(content_brief)` returns shot specs.

### Phase 6 — Assembler and audio (done)

Take only approved shots in order. FFmpeg stitches them, optional short crossfades, and last-frame to first-frame chaining. Optional TTS voiceover and optional background music from a local file. Export a vertical 9:16 reel, plus an optional longer cut. Save a project summary with total cost, models used, and the shot list.

Interface: `assemble_reel()` writes the reel and `exports/project_summary.json`.

Longer videos come later by chaining short clips. Reels stay 9:16 first.

## How to run Phase 1

Install the one dependency, then register images and read them back. Registration and `refs` do not need an API key.

```bash
pip install -r requirements.txt

python -m videome register \
  --name "Mina" \
  --image assets/mina-front.png \
  --view front \
  --style-notes "orange fox, green scarf"

python -m videome register \
  --name "Kitchen" \
  --kind anchor \
  --image assets/kitchen.png \
  --style-notes "warm indoor light"

python -m videome refs Mina
python -m videome list
```

If a character has only one or two images, generate the missing front, side, and 3/4 views:

```bash
export OPENROUTER_API_KEY="your-key-here"
python -m videome fill-views Mina
```

If `OPENROUTER_API_KEY` is not set, `fill-views` stops and says so. It does not invent images. Each successful generation appends model, prompt, and cost to `logs/generations.jsonl`.

Python interface:

```python
from videome.vault import get_character_references

paths = get_character_references("Mina")
```

## How to run Phase 2

Live generation needs `OPENROUTER_API_KEY`. If the key is missing, the command stops and says the live call was not run. It does not invent a clip.

Text-to-video:

```bash
export OPENROUTER_API_KEY="your-key-here"
python -m videome generate-shot --prompt "A fox walks through a sunny garden, gentle camera push-in"
```

Image-to-video, with optional last frame:

```bash
python -m videome generate-shot \
  --prompt "The fox turns toward the camera" \
  --first-frame characters/mina/front.png \
  --last-frame shots/previous/last_frame.png
```

Reference images (character anchors). Do not combine these with `--first-frame` or `--last-frame`:

```bash
python -m videome generate-shot \
  --prompt "The fox waves beside the kitchen table" \
  --reference characters/mina/front.png \
  --reference characters/mina/side.png
```

Each successful shot writes:

```
shots/<shot_id>/clip.mp4
shots/<shot_id>/last_frame.png
shots/<shot_id>/metadata.json
shots/<shot_id>/job.json
```

Python interface:

```python
from videome.shots import generate_shot

clip_path, metadata = generate_shot({
    "prompt": "A fox walks through a sunny garden",
    "reference_images": ["characters/mina/front.png"],
})
```

## How to run Phase 3

Review works on a shot that already has `clip.mp4` and `metadata.json`. Approving or rejecting does not need an API key. Regeneration does.

After generating a shot, pause for a decision:

```bash
python -m videome generate-shot --prompt "A fox walks through a sunny garden" --review
```

Or review a shot later:

```bash
python -m videome review shot-ok
python -m videome approve shot-ok
python -m videome reject shot-ok
python -m videome sequence
```

The gate prints the clip path, prompt, and cost, then waits for approve or reject. Approve locks the shot into `shots/sequence.json`. Reject leaves it out.

If you reject and want another take with the same anchors:

```bash
export OPENROUTER_API_KEY="your-key-here"
python -m videome reject shot-ok --regenerate --prompt "A fox walks slowly through a sunny garden"
```

If `OPENROUTER_API_KEY` is not set, regeneration stops and says the live call was not run. It does not invent a new clip.

Python interface:

```python
from videome.review import approve_shot, get_approved_sequence, reject_shot, review_shot

review_shot("shot-ok")
approve_shot("shot-ok")
reject_shot("shot-ok", regenerate=True, prompt="A fox walks slowly")
locked = get_approved_sequence()
```

## How to run Phase 4

Live analysis needs `OPENROUTER_API_KEY`. If the key is missing, the command stops and says the live call was not run. It does not invent a Content Brief.

Article or long post with images:

```bash
export OPENROUTER_API_KEY="your-key-here"
python -m videome analyze \
  --text-file article.txt \
  --image assets/mina.png \
  --image assets/garden.png
```

Kids-book marketing brief:

```bash
python -m videome analyze \
  --text "Market the new activity book: Mina finds a lost star. Soft picture-book art." \
  --image assets/mina.png
```

The analyzer writes `briefs/content_brief.json` with the main message, key points, beats, character-anchor images, images to animate, style (`kids_book`, `explainer`, or `marketing`), and rough shot count and duration.

Python interface:

```python
from videome.analyzer import analyze_input

path = analyze_input(article_text, ["assets/mina.png", "assets/garden.png"])
```

## How to run Phase 5

Planning is local. It reads the Content Brief, the chosen style preset, and the vault. It does not call OpenRouter and does not need `OPENROUTER_API_KEY`. It does not generate images or clips.

Register characters first, then plan from the brief written in Phase 4:

```bash
python -m videome plan --brief briefs/content_brief.json
python -m videome plan --brief briefs/content_brief.json --style kids_book
```

The planner writes `briefs/shot_plan.json`. Missing character views are planned first and routed to the image model. Beats that animate an existing image become image-to-video shots. New scenes with vault characters become Wan-family reference shots. High-motion beats use the stronger video model. Reference images and first/last frames are never mixed on the same shot. Later shots without references are marked to chain from the previous last frame.

Python interface:

```python
from videome.planner import plan_shots

shots = plan_shots("briefs/content_brief.json")
```

## How to run Phase 6

Assembly needs FFmpeg. It uses only shots that were approved and locked into `shots/sequence.json`. Stitching, chaining, crossfades, and local music do not need an API key.

```bash
python -m videome export
python -m videome export --crossfade --long
python -m videome export --music assets/music.mp3
```

By default the assembler holds the previous shot's last frame for a short beat before the next clip, then scales every clip to 9:16. `--crossfade` adds a short fade. `--long` also writes `exports/reel-long.mp4` without crossfades, so that cut keeps the full shot lengths. `--no-chain` skips the last-frame hold.

Voiceover uses OpenRouter TTS through the shared client. Text comes from `--voiceover-text`, otherwise the Content Brief, otherwise the approved shot descriptions.

```bash
export OPENROUTER_API_KEY="your-key-here"
python -m videome export --voiceover --music assets/music.mp3
```

If `OPENROUTER_API_KEY` is not set, `--voiceover` stops and says the live call was not run. It does not invent audio. A successful export writes:

```
exports/reel.mp4
exports/reel-long.mp4          # only with --long
exports/voiceover.mp3          # only with --voiceover
exports/project_summary.json
```

The summary lists total cost, models used, and the approved shot list.

Python interface:

```python
from videome.assembler import assemble_reel

summary = assemble_reel(crossfade=True, long_version=True, music_path="assets/music.mp3")
```

## Local web UI

The UI is a thin local page over the existing pipeline. It does not rewrite generation, planning, or assembly.

```bash
pip install -r requirements.txt
export OPENROUTER_API_KEY="your-key-here"
python -m videome ui
```

Then open [http://127.0.0.1:8765](http://127.0.0.1:8765).

In the page you can:

- Paste an article, post, or kids-book brief and upload images
- Register characters or anchors and approve them
- Analyze the input, plan shots, generate each clip, and approve or reject it
- Export a 9:16 reel
- See cost when a live call returns one

The server reads `OPENROUTER_API_KEY` from the environment. Do not put the key in `config/settings.yaml` or any other committed file. Registration, planning, approve/reject, and export without voiceover work without a key. Analyze, fill missing views, generate shots, regenerate, and voiceover need the key. If the key is missing, the page says the live call was not run. It does not invent a brief or a clip.

Optional flags: `python -m videome ui --host 127.0.0.1 --port 8765`.

Tests that do not need a live key:

```bash
python -m unittest tests.test_vault tests.test_shots tests.test_review tests.test_analyzer tests.test_planner tests.test_assembler tests.test_web
```

## Design rules

- Simple, modular, local
- OpenRouter only
- Cheaper models first; stronger models only when needed
- Clear interfaces so a later phase does not rewrite an earlier one
- No Hikaya code in this repository
