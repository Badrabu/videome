"""Command line for the vault (Phase 1) and job runner (Phase 2)."""

from __future__ import annotations

import argparse
import json
import sys

from videome.openrouter_client import MissingAPIKeyError, OpenRouterError
from videome.shots import ShotError, ShotRunner
from videome.vault import Vault, VaultError


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Videome — character vault and video job runner"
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
            return 0
    except MissingAPIKeyError as error:
        print(str(error), file=sys.stderr)
        return 2
    except (VaultError, ShotError, OpenRouterError) as error:
        print(str(error), file=sys.stderr)
        return 1

    parser.error(f"Unknown command: {args.command}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
