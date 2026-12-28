"""Phase 1 tests that do not need a live OpenRouter key."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from videome.openrouter_client import MissingAPIKeyError, OpenRouterClient
from videome.settings import load_settings
from videome.vault import Vault, VaultError, get_character_references

# 1x1 PNG
PNG_1X1 = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000a49444154789c63000100000500010d0a2db40000000049454e44ae426082"
)

REPO_ROOT = Path(__file__).resolve().parent.parent


class VaultTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = Path(tempfile.mkdtemp(prefix="videome-vault-"))
        (self.temp / "characters").mkdir()
        (self.temp / "assets").mkdir()
        (self.temp / "config").mkdir()
        shutil.copy(REPO_ROOT / "config" / "settings.yaml", self.temp / "config" / "settings.yaml")
        self.image_a = self.temp / "source-a.png"
        self.image_b = self.temp / "source-b.png"
        self.image_c = self.temp / "source-c.png"
        for path in (self.image_a, self.image_b, self.image_c):
            path.write_bytes(PNG_1X1)
        self.vault = Vault(root=self.temp)
        self._old_key = os.environ.pop("OPENROUTER_API_KEY", None)

    def tearDown(self) -> None:
        if self._old_key is not None:
            os.environ["OPENROUTER_API_KEY"] = self._old_key
        shutil.rmtree(self.temp, ignore_errors=True)

    def test_register_character_and_read_references(self) -> None:
        manifest = self.vault.register(
            "Mina Fox",
            [self.image_a, self.image_b],
            style_notes="orange fox, green scarf",
            views=["front", "side"],
        )
        self.assertEqual(manifest["slug"], "mina-fox")
        self.assertEqual(manifest["kind"], "character")
        self.assertEqual(manifest["style_notes"], "orange fox, green scarf")
        self.assertEqual([item["view"] for item in manifest["images"]], ["front", "side"])

        manifest_path = self.temp / "characters" / "mina-fox" / "manifest.json"
        saved = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["images"][0]["path"], "front.png")

        refs = self.vault.get_character_references("Mina Fox")
        self.assertEqual(len(refs), 2)
        for path in refs:
            self.assertTrue(Path(path).is_file())

        copied_assets = list((self.temp / "assets").glob("source-*.png"))
        self.assertEqual(len(copied_assets), 2)

    def test_register_anchor(self) -> None:
        manifest = self.vault.register(
            "Kitchen",
            [self.image_a],
            kind="anchor",
            style_notes="warm indoor light",
        )
        self.assertEqual(manifest["kind"], "anchor")
        self.assertEqual(manifest["images"][0]["view"], "anchor")
        refs = self.vault.get_character_references("kitchen")
        self.assertEqual(len(refs), 1)

    def test_fill_views_without_key_does_not_fake_images(self) -> None:
        self.vault.register("Mina", [self.image_a], views=["front"])
        with self.assertRaises(MissingAPIKeyError) as raised:
            self.vault.fill_missing_views("Mina")
        self.assertIn("OPENROUTER_API_KEY", str(raised.exception))
        self.assertIn("Generation was not attempted", str(raised.exception))

        folder = self.temp / "characters" / "mina"
        self.assertFalse((folder / "side.png").exists())
        self.assertFalse((folder / "three_quarter.png").exists())
        manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(len(manifest["images"]), 1)

    def test_fill_views_skips_when_more_than_two_images(self) -> None:
        self.vault.register(
            "Mina",
            [self.image_a, self.image_b, self.image_c],
            views=["front", "side", "expression"],
        )
        result = self.vault.fill_missing_views("Mina")
        self.assertEqual(result["generated"], [])
        self.assertIn("more than 2 images", result["skipped"])

    def test_missing_character(self) -> None:
        with self.assertRaises(VaultError):
            self.vault.get_character_references("nobody")

    def test_client_requires_named_env_var(self) -> None:
        settings = load_settings(self.temp / "config" / "settings.yaml")
        client = OpenRouterClient(settings=settings)
        with self.assertRaises(MissingAPIKeyError):
            client.generate_image("a character sheet")

    def test_module_interface_uses_project_vault(self) -> None:
        # The public helper reads the real project characters/ folder.
        with self.assertRaises(VaultError):
            get_character_references("definitely-missing-character")

    def test_remove_entry_deletes_only_target(self) -> None:
        self.vault.register("Mina", [self.image_a], views=["front"])
        self.vault.register("Toby", [self.image_b], views=["front"])
        removed = self.vault.remove_entry("Mina")
        self.assertEqual(removed["slug"], "mina")
        names = [e["name"] for e in self.vault.list_entries()]
        self.assertEqual(names, ["Toby"])
        with self.assertRaises(VaultError):
            self.vault.remove_entry("Mina")


if __name__ == "__main__":
    unittest.main()
