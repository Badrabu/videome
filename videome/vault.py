"""Character and anchor vault. Each entry is a folder plus manifest.json."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

from videome.openrouter_client import OpenRouterClient
from videome.settings import PROJECT_ROOT, load_settings

VIEW_ORDER = ("front", "side", "three_quarter", "expression")
FILL_VIEWS = ("front", "side", "three_quarter")
VIEW_ALIASES = {
    "front": "front",
    "side": "side",
    "3/4": "three_quarter",
    "three_quarter": "three_quarter",
    "three-quarter": "three_quarter",
    "threequarter": "three_quarter",
    "expression": "expression",
    "anchor": "anchor",
}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
SLUG_PATTERN = re.compile(r"[^a-z0-9]+")


class VaultError(ValueError):
    """Raised when a vault operation cannot be completed."""


def get_character_references(character_name: str) -> list[str]:
    """Return absolute image paths for a registered character or anchor."""
    return Vault().get_character_references(character_name)


class Vault:
    def __init__(
        self,
        root: Path | None = None,
        settings: dict | None = None,
        client: OpenRouterClient | None = None,
        log_path: Path | None = None,
    ):
        self.root = Path(root) if root else PROJECT_ROOT
        self.characters_dir = self.root / "characters"
        self.assets_dir = self.root / "assets"
        self.settings = settings if settings is not None else load_settings(
            self.root / "config" / "settings.yaml"
        )
        self.client = client or OpenRouterClient(
            settings=self.settings,
            log_path=log_path or (self.root / "logs" / "generations.jsonl"),
        )

    def register(
        self,
        name: str,
        image_paths: list[str | Path],
        *,
        kind: str = "character",
        style_notes: str = "",
        views: list[str] | None = None,
    ) -> dict:
        if kind not in {"character", "anchor"}:
            raise VaultError("kind must be 'character' or 'anchor'")
        if not image_paths:
            raise VaultError("Register at least one image")

        slug = slugify(name)
        folder = self.characters_dir / slug
        folder.mkdir(parents=True, exist_ok=True)
        self.assets_dir.mkdir(parents=True, exist_ok=True)

        manifest = self._read_manifest(folder) or {
            "name": name,
            "slug": slug,
            "kind": kind,
            "style_notes": style_notes,
            "images": [],
        }
        if style_notes:
            manifest["style_notes"] = style_notes
        manifest["kind"] = kind
        manifest["name"] = name

        assigned_views = _normalize_views(views, len(image_paths), kind)
        for image_path, view in zip(image_paths, assigned_views, strict=True):
            source = Path(image_path).expanduser().resolve()
            if not source.is_file():
                raise VaultError(f"Image not found: {source}")
            if source.suffix.lower() not in IMAGE_SUFFIXES:
                raise VaultError(f"Unsupported image type: {source.suffix}")

            asset_copy = _copy_unique(source, self.assets_dir / source.name)
            stored_name = f"{view}{source.suffix.lower()}"
            stored = _copy_unique(source, folder / stored_name)
            _upsert_image(
                manifest,
                {
                    "path": stored.name,
                    "view": view,
                    "source": "registered",
                    "original": _relative_to_root(asset_copy, self.root),
                },
            )

        self._write_manifest(folder, manifest)
        return manifest

    def set_approved(self, character_name: str, approved: bool) -> dict:
        folder, manifest = self._load_character(character_name)
        if approved and not manifest.get("images"):
            raise VaultError(f"{character_name} has no reference images to approve")
        manifest["approved"] = bool(approved)
        self._write_manifest(folder, manifest)
        return manifest

    def approve(self, character_name: str) -> dict:
        """Mark a registered character or anchor as approved by the user."""
        return self.set_approved(character_name, True)

    def fill_missing_views(self, character_name: str) -> dict:
        """Generate missing front/side/3/4 views when only 1–2 images exist."""
        folder, manifest = self._load_character(character_name)
        if manifest.get("kind") == "anchor":
            raise VaultError("Anchors do not get generated character views")

        images = list(manifest.get("images") or [])
        if not images:
            raise VaultError(f"{character_name} has no reference images")
        if len(images) > 2:
            return {
                "manifest": manifest,
                "generated": [],
                "skipped": "already has more than 2 images",
            }

        present = {item.get("view") for item in images}
        missing = [view for view in FILL_VIEWS if view not in present]
        if not missing:
            return {
                "manifest": manifest,
                "generated": [],
                "skipped": "front, side, and 3/4 views are already present",
            }

        # Fail before any network call when the key is missing.
        self.client.api_key()

        reference_paths = [
            folder / item["path"]
            for item in images
            if (folder / item["path"]).is_file()
        ]
        generated = []
        style_notes = (manifest.get("style_notes") or "").strip()
        preset = _default_style_suffix(self.settings)

        for view in missing:
            prompt = _view_prompt(manifest.get("name") or character_name, view, style_notes, preset)
            result = self.client.generate_image(
                prompt,
                reference_paths=reference_paths,
                purpose="character_view",
                extra_log={
                    "character": manifest.get("slug") or slugify(character_name),
                    "view": view,
                },
            )
            filename = f"{view}.png"
            output_path = folder / filename
            output_path.write_bytes(result["image_bytes"])
            entry = {
                "path": filename,
                "view": view,
                "source": "generated",
                "model": result["model"],
                "cost_usd": result["cost_usd"],
            }
            _upsert_image(manifest, entry)
            generated.append(
                {
                    "view": view,
                    "path": str(output_path.resolve()),
                    "cost_usd": result["cost_usd"],
                    "model": result["model"],
                }
            )
            reference_paths.append(output_path)

        self._write_manifest(folder, manifest)
        return {"manifest": manifest, "generated": generated, "skipped": None}

    def get_character_references(self, character_name: str) -> list[str]:
        folder, manifest = self._load_character(character_name)
        paths = []
        for item in manifest.get("images") or []:
            image_path = (folder / item["path"]).resolve()
            if not image_path.is_file():
                raise VaultError(f"Manifest lists a missing image: {image_path}")
            paths.append(str(image_path))
        return paths

    def list_entries(self) -> list[dict]:
        entries = []
        if not self.characters_dir.is_dir():
            return entries
        for folder in sorted(self.characters_dir.iterdir()):
            manifest_path = folder / "manifest.json"
            if folder.is_dir() and manifest_path.is_file():
                entries.append(self._read_manifest(folder))
        return entries

    def _load_character(self, character_name: str) -> tuple[Path, dict]:
        slug = slugify(character_name)
        folder = self.characters_dir / slug
        manifest = self._read_manifest(folder)
        if manifest is None:
            raise VaultError(f"No character or anchor named '{character_name}'")
        return folder, manifest

    def _read_manifest(self, folder: Path) -> dict | None:
        manifest_path = folder / "manifest.json"
        if not manifest_path.is_file():
            return None
        with manifest_path.open(encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            raise VaultError(f"Invalid manifest: {manifest_path}")
        return data

    def _write_manifest(self, folder: Path, manifest: dict) -> None:
        manifest_path = folder / "manifest.json"
        with manifest_path.open("w", encoding="utf-8") as handle:
            json.dump(manifest, handle, indent=2)
            handle.write("\n")


def slugify(name: str) -> str:
    slug = SLUG_PATTERN.sub("-", name.strip().lower()).strip("-")
    if not slug:
        raise VaultError("Name must contain letters or numbers")
    return slug


def _normalize_views(views: list[str] | None, count: int, kind: str) -> list[str]:
    if views:
        if len(views) != count:
            raise VaultError("Provide one view name per image")
        return [_canonical_view(view) for view in views]
    if kind == "anchor":
        return ["anchor"] * count
    defaults = list(VIEW_ORDER)
    assigned = []
    for index in range(count):
        assigned.append(defaults[index] if index < len(defaults) else f"extra_{index + 1}")
    return assigned


def _canonical_view(view: str) -> str:
    key = view.strip().lower()
    if key not in VIEW_ALIASES:
        raise VaultError(
            "View must be one of: front, side, 3/4, three_quarter, expression, anchor"
        )
    return VIEW_ALIASES[key]


def _upsert_image(manifest: dict, entry: dict) -> None:
    images = list(manifest.get("images") or [])
    replaced = False
    for index, existing in enumerate(images):
        if existing.get("view") == entry["view"] and entry["view"] != "anchor":
            images[index] = entry
            replaced = True
            break
        if existing.get("path") == entry["path"]:
            images[index] = entry
            replaced = True
            break
    if not replaced:
        images.append(entry)
    manifest["images"] = images


def _copy_unique(source: Path, destination: Path) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.resolve() == source.resolve():
        return destination
    if destination.exists():
        stem = destination.stem
        suffix = destination.suffix
        counter = 2
        while True:
            candidate = destination.with_name(f"{stem}-{counter}{suffix}")
            if not candidate.exists():
                destination = candidate
                break
            counter += 1
    shutil.copy2(source, destination)
    return destination


def _relative_to_root(path: Path, root: Path) -> str:
    try:
        return str(path.resolve().relative_to(root.resolve()))
    except ValueError:
        return str(path.resolve())


def _default_style_suffix(settings: dict) -> str:
    presets = settings.get("style_presets") or {}
    kids = presets.get("kids_book") or {}
    return str(kids.get("prompt_suffix") or "").strip()


def _view_prompt(name: str, view: str, style_notes: str, preset: str) -> str:
    view_label = {
        "front": "front view, facing the camera",
        "side": "side view, profile",
        "three_quarter": "three-quarter view",
    }[view]
    parts = [
        f"Generate a {view_label} of the same character shown in the reference images.",
        "Keep identity, face, colors, clothing, proportions, and drawing style identical.",
        "Show the full character on a plain background. No text.",
        f"Character name: {name}.",
    ]
    if style_notes:
        parts.append(f"Style notes: {style_notes}.")
    if preset:
        parts.append(preset)
    return " ".join(parts)
