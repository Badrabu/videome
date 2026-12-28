"""Command line for the vault, job runner, review gate, analyzer, planner, and assembler."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from videome.analyzer import Analyzer, AnalyzerError
from videome.assembler import Assembler, AssemblerError
from videome.openrouter_client import MissingAPIKeyError, OpenRouterError
from videome.pipeline import PipelineError
from videome.planner import PlannerError, ShotPlanner
from videome.review import ReviewError, ReviewGate
from videome.shots import ShotError, ShotRunner
from videome.vault import Vault, VaultError


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Videome — vault, job runner, review gate, analyzer, planner, and assembler"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    register = sub.add_parser("register", help="Register images as a character or anchor")
    register.add_argument("--name", required=True)
    register.add_argument("--image", action="append", required=True, dest="images")
    register.add_argument("--view", action="append", dest="views")
    register.add_argument("--kind", choices=("character", "anchor"), default="character")
    register.add_argument("--style-notes", default="")

    refs = sub.add_parser("refs", help="Print reference image paths")
    refs.add_argument("name")

    fill = sub.add_parser("fill-views", help="Generate missing views from 1–2 images")
    fill.add_argument("name")

    sub.add_parser("list", help="List registered characters and anchors")

    shot = sub.add_parser("generate-shot", help="Generate one video clip")
    shot.add_argument("--prompt", required=True)
    shot.add_argument("--shot-id")
    shot.add_argument("--model")
    shot.add_argument("--duration", type=int)
    shot.add_argument("--resolution")
    shot.add_argument("--aspect-ratio")
    shot.add_argument("--image", help="First-frame image for image-to-video")
    shot.add_argument("--first-frame")
    shot.add_argument("--last-frame")
    shot.add_argument("--reference", action="append", dest="references")
    shot.add_argument("--idempotency-key")
    shot.add_argument(
        "--review",
        action="store_true",
        help="After generation, pause for approve or reject",
    )

    review = sub.add_parser("review", help="Show a shot and approve or reject it")
    review.add_argument("shot_id")
    review.add_argument("--decision", choices=("approve", "reject"))
    review.add_argument("--prompt", help="Slight prompt adjustment if regenerating")
    review.add_argument("--regenerate", action="store_true")

    approve = sub.add_parser("approve", help="Approve a shot and lock it into the sequence")
    approve.add_argument("shot_id")

    reject = sub.add_parser("reject", help="Reject a shot")
    reject.add_argument("shot_id")
    reject.add_argument("--prompt", help="Slight prompt adjustment if regenerating")
    reject.add_argument("--regenerate", action="store_true")

    sub.add_parser("sequence", help="List approved shots locked into the sequence")

    analyze = sub.add_parser("analyze", help="Turn text and images into content_brief.json")
    analyze.add_argument("--text", help="Article, post, or marketing brief text")
    analyze.add_argument("--text-file", help="Read the input text from a file")
    analyze.add_argument("--image", action="append", dest="images")
    analyze.add_argument("--output", help="Where to write content_brief.json")

    plan = sub.add_parser("plan", help="Turn a Content Brief into ordered shot specs")
    plan.add_argument("--brief", default="briefs/content_brief.json")
    plan.add_argument("--style", choices=("kids_book", "explainer", "marketing"))
    plan.add_argument("--output", help="Where to write shot_plan.json")

    export = sub.add_parser("export", help="Assemble approved shots into a vertical reel")
    export.add_argument("--crossfade", action="store_true")
    export.add_argument("--no-chain", action="store_true", help="Skip last-frame chaining")
    export.add_argument("--voiceover", action="store_true")
    export.add_argument("--voiceover-text")
    export.add_argument("--music", help="Local background music file")
    export.add_argument("--long", action="store_true", help="Also export a longer cut")
    export.add_argument("--brief", help="Content Brief used for voiceover text")
    export.add_argument("--hyperframes", action="store_true", help="Build a HyperFrames HTML composition in exports/hyperframes/")
    export.add_argument("--hf-title", help="Intro hook title for HyperFrames")
    export.add_argument("--hf-outro", help="Outro call-to-action for HyperFrames")
    export.add_argument("--hf-theme", choices=("clean", "playful", "bold"), default="clean")
    export.add_argument("--hf-no-captions", action="store_true")
    export.add_argument("--hf-render", action="store_true", help="Also run hyperframes render CLI if installed")

    run = sub.add_parser("run", help="Run the whole pipeline: analyze, plan, generate, review, export")
    run.add_argument("--text")
    run.add_argument("--text-file")
    run.add_argument("--image", action="append", dest="images")
    run.add_argument("--style", choices=("kids_book", "explainer", "marketing"))
    run.add_argument("--dry-run", action="store_true", help="Analyze and plan only; no video spend")
    run.add_argument("--auto-approve", action="store_true", help="Skip the review prompt")
    run.add_argument("--max-shots", type=int)
    run.add_argument("--max-cost", type=float, help="Project cost cap in USD")
    run.add_argument("--crossfade", action="store_true")
    run.add_argument("--voiceover", action="store_true")
    run.add_argument("--music")

    args = parser.parse_args(argv)
    vault = Vault()

    try:
        if args.command == "register":
            manifest = vault.register(
                args.name,
                args.images,
                kind=args.kind,
                style_notes=args.style_notes,
                views=args.views,
            )
            print(json.dumps(manifest, indent=2))
            return 0

        if args.command == "refs":
            for path in vault.get_character_references(args.name):
                print(path)
            return 0

        if args.command == "fill-views":
            result = vault.fill_missing_views(args.name)
            print(json.dumps(result, indent=2))
            return 0

        if args.command == "list":
            print(json.dumps(vault.list_entries(), indent=2))
            return 0

        if args.command == "generate-shot":
            spec = {"prompt": args.prompt}
            if args.shot_id:
                spec["shot_id"] = args.shot_id
            if args.model:
                spec["model"] = args.model
            if args.duration is not None:
                spec["duration"] = args.duration
            if args.resolution:
                spec["resolution"] = args.resolution
            if args.aspect_ratio:
                spec["aspect_ratio"] = args.aspect_ratio
            if args.image:
                spec["image"] = args.image
            if args.first_frame:
                spec["first_frame"] = args.first_frame
            if args.last_frame:
                spec["last_frame"] = args.last_frame
            if args.references:
                spec["reference_images"] = args.references
            if args.idempotency_key:
                spec["idempotency_key"] = args.idempotency_key
            clip_path, metadata = ShotRunner().generate_shot(spec)
            print(json.dumps({"clip_path": clip_path, "metadata": metadata}, indent=2))
            if args.review:
                reviewed = ReviewGate().review_shot(metadata["shot_id"])
                print(json.dumps(reviewed, indent=2))
            return 0

        if args.command == "review":
            reviewed = ReviewGate().review_shot(
                args.shot_id,
                decision=args.decision,
                prompt=args.prompt,
                regenerate=args.regenerate,
            )
            print(json.dumps(reviewed, indent=2))
            return 0

        if args.command == "approve":
            print(json.dumps(ReviewGate().approve_shot(args.shot_id), indent=2))
            return 0

        if args.command == "reject":
            reviewed = ReviewGate().reject_shot(
                args.shot_id,
                prompt=args.prompt,
                regenerate=args.regenerate,
            )
            print(json.dumps(reviewed, indent=2))
            return 0

        if args.command == "sequence":
            print(json.dumps(ReviewGate().get_approved_sequence(), indent=2))
            return 0

        if args.command == "analyze":
            text = args.text or ""
            if args.text_file:
                text = Path(args.text_file).read_text(encoding="utf-8")
            path = Analyzer().analyze_input(
                text,
                args.images or [],
                output_path=args.output,
            )
            print(path)
            return 0

        if args.command == "plan":
            shots = ShotPlanner().plan_shots(
                args.brief,
                style=args.style,
                output_path=args.output,
            )
            print(json.dumps(shots, indent=2))
            return 0

        if args.command == "run":
            from videome.pipeline import run_pipeline

            text = args.text or ""
            if args.text_file:
                text = Path(args.text_file).read_text(encoding="utf-8")
            result = run_pipeline(
                text,
                args.images or [],
                style=args.style,
                auto_approve=args.auto_approve,
                dry_run=args.dry_run,
                max_shots=args.max_shots,
                max_cost_usd=args.max_cost,
                export_options={
                    "crossfade": args.crossfade,
                    "voiceover": args.voiceover,
                    "music_path": args.music,
                },
            )
            print(json.dumps(result, indent=2))
            return 0

        if args.command == "export":
            if args.hyperframes:
                from videome.hyperframes import HyperFramesError, export_hyperframes

                try:
                    result = export_hyperframes(
                        title=args.hf_title,
                        outro=args.hf_outro,
                        show_captions=not args.hf_no_captions,
                        theme=args.hf_theme,
                        music_path=args.music,
                        brief_path=args.brief,
                        render=args.hf_render,
                    )
                except HyperFramesError as error:
                    print(str(error), file=sys.stderr)
                    return 1
                print(json.dumps(result, indent=2))
                return 0
            summary = Assembler().assemble_reel(
                crossfade=args.crossfade,
                chain_frames=not args.no_chain,
                voiceover=args.voiceover,
                voiceover_text=args.voiceover_text,
                music_path=args.music,
                long_version=args.long,
                brief_path=args.brief,
            )
            print(json.dumps(summary, indent=2))
            return 0
    except MissingAPIKeyError as error:
        print(str(error), file=sys.stderr)
        return 2
    except (
        VaultError,
        ShotError,
        ReviewError,
        AnalyzerError,
        PlannerError,
        AssemblerError,
        OpenRouterError,
        PipelineError,
    ) as error:
        print(str(error), file=sys.stderr)
        return 1

    parser.error(f"Unknown command: {args.command}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
