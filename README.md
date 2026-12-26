# Videome

Turn an article, a long post, or a kids-book marketing brief — plus images you already have — into short vertical reels. OpenRouter is the only model backend. Nothing large is downloaded locally.

This repository is a new project. It is not Hikaya.

**Current status: Phase 0 and Phase 1.** The folder layout, settings, and character vault are built. The job runner, review gate, analyzer, planner, and assembler are not built yet. Later phases wait for approval before they start.

## What you need

- Python 3
- PyYAML (`pip install -r requirements.txt`)
- An [OpenRouter](https://openrouter.ai/) API key, only when generating missing character views
- FFmpeg (Phase 6)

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
shots/        generated clips and per-shot metadata
exports/      final reels and project summaries
config/       settings.yaml
logs/         generation cost log (created when a live generation runs)
videome/      Python package
```

## Settings

`config/settings.yaml` holds:

- OpenRouter base URLs and the API key environment variable
- Default and stronger models for LLM, image, and video
- Allowed aspect ratios, with default `9:16`
- Default resolution and clip duration
- Cost warnings and hard limits
- Style presets: `kids_book`, `explainer`, `marketing`

Phase 1 uses `models.image` (default `openai/gpt-image-2`) when it generates missing views. Change any model ID in this file; later code should read it from here.

## How the phases will work

Build one phase at a time. After each phase, stop and wait for confirmation.

### Phase 0 — Project foundation (done)

Create the folders, settings, and this README.

### Phase 1 — Character and asset vault (done)

Store each character as a folder of reference images (front, side, 3/4, expression when available) plus a `manifest.json` with paths and short style notes. Register an existing article or post image as a character or anchor. If only one or two images exist, generate missing views with the OpenRouter image model. Interface: `get_character_references(character_name)` returns image paths.

Character consistency is required. You provide or approve the main characters.

### Phase 2 — Job runner (not built)

A Python module talks to `https://openrouter.ai/api/v1/videos`. It will support text-to-video, image-to-video, character reference images, and first-frame / last-frame control.

Rules for that runner:

- Never mix reference images and frame images in the same request
- Always send idempotency keys
- Handle 402, 429, and 503; on 503, check whether the job already started before retrying
- Poll with exponential backoff
- Download the clip and save metadata (prompt, model, cost, references, duration, resolution)
- Save the last frame of every successful clip for later chaining

Interface: `generate_shot(shot_spec)` returns the clip path and metadata. All OpenRouter calls will go through one shared client. Every generation is logged with cost.

### Phase 3 — Review gate (not built)

After each shot, pause and show the clip, the prompt, and the cost. You approve or reject. A reject can regenerate with the same anchors or a small prompt change. Only approved shots lock into the sequence. Approval lives in the shot metadata.

### Phase 4 — Input analyzer (not built)

Accept either an article or long post (text plus images) or a kids-book marketing brief. An OpenRouter LLM writes a Content Brief JSON: main message, beats, which images become anchors, which images to animate, suggested style preset, and rough shot count and duration.

Interface: `analyze_input(text, image_paths)` writes `content_brief.json`.

### Phase 5 — Shot planner and model router (not built)

Turn a Content Brief, a style preset, and the vault into an ordered shot list. Each shot has duration, aspect ratio, camera and action, character references, whether to chain first/last frames, and a recommended model.

Router sketch:

- Missing character view → image model
- Animate an existing photo or illustration → image-to-video
- New scene that needs strong character consistency → Wan-family model with references
- High motion or complex action → stronger, costlier model

Character anchors come from the vault automatically. Interface: `plan_shots(content_brief)` returns shot specs.

### Phase 6 — Assembler and audio (not built)

Take approved shots in order. FFmpeg stitches them, optional short crossfades, and last-frame to first-frame chaining. Optional TTS voiceover and optional background music. Export a vertical 9:16 reel, plus an optional longer cut. Save a project summary with total cost, models used, and the shot list.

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

Tests that do not need a live key:

```bash
python -m unittest tests.test_vault
```

## Design rules

- Simple, modular, local
- OpenRouter only
- Cheaper models first; stronger models only when needed
- Clear interfaces so a later phase does not rewrite an earlier one
- No Hikaya code in this repository
