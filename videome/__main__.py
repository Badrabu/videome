"""Phase 1 command line: register characters and read reference paths."""

from __future__ import annotations

import argparse
import json
import sys

from videome.openrouter_client import MissingAPIKeyError, OpenRouterError
from videome.vault import Vault, VaultError


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Videome Phase 1 — character and asset vault"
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
    except MissingAPIKeyError as error:
        print(str(error), file=sys.stderr)
        return 2
    except (VaultError, OpenRouterError) as error:
        print(str(error), file=sys.stderr)
        return 1

    parser.error(f"Unknown command: {args.command}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
