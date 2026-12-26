"""Shared OpenRouter client. Later phases should call this module, not the API directly."""

from __future__ import annotations

import base64
import json
import mimetypes
import urllib.error
import urllib.request
from pathlib import Path

from videome.costlog import log_generation
from videome.settings import api_key_env_name, load_settings, read_api_key


class OpenRouterError(RuntimeError):
    """Raised when OpenRouter returns an error or an unusable response."""


class MissingAPIKeyError(OpenRouterError):
    """Raised when the environment variable named in settings is empty."""


class OpenRouterClient:
    def __init__(self, settings: dict | None = None, log_path: Path | None = None):
        self.settings = settings if settings is not None else load_settings()
        self.log_path = log_path
        openrouter = self.settings["openrouter"]
        self.base_url = str(openrouter["base_url"]).rstrip("/")
        self.api_key_env = api_key_env_name(self.settings)
        self.timeout_seconds = 120

    def api_key(self) -> str:
        key = read_api_key(self.settings)
        if not key:
            raise MissingAPIKeyError(
                f"OpenRouter API key is not set. Export {self.api_key_env} "
                "(the variable named in config/settings.yaml) and retry. "
                "Generation was not attempted."
            )
        return key

    def generate_image(
        self,
        prompt: str,
        *,
        model: str | None = None,
        reference_paths: list[Path] | None = None,
        aspect_ratio: str = "1:1",
        quality: str = "low",
        purpose: str = "image",
        extra_log: dict | None = None,
    ) -> dict:
        """Generate one image. Returns bytes, media type, model, and cost."""
        self.api_key()
        image_model = model or self.settings["models"]["image"]
        payload = {
            "model": image_model,
            "prompt": prompt,
            "n": 1,
            "aspect_ratio": aspect_ratio,
            "quality": quality,
            "output_format": "png",
        }
        if reference_paths:
            payload["input_references"] = [
                _reference_payload(path) for path in reference_paths
            ]

        response = self._post("/images", payload)
        image_bytes, media_type = _decode_image(response)
        usage = response.get("usage") or {}
        cost = usage.get("cost")

        if self.settings.get("cost", {}).get("log_every_generation", True):
            log_generation(
                {
                    "kind": "image",
                    "purpose": purpose,
                    "model": image_model,
                    "cost_usd": cost,
                    "prompt": prompt,
                    "reference_count": len(reference_paths or []),
                    **(extra_log or {}),
                },
                path=self.log_path,
            )

        _warn_if_costly(cost, self.settings)
        return {
            "image_bytes": image_bytes,
            "media_type": media_type,
            "model": image_model,
            "cost_usd": cost,
            "usage": usage,
        }

    def _post(self, path: str, payload: dict) -> dict:
        body = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            f"{self.base_url}{path}",
            data=body,
            method="POST",
            headers=self._headers(),
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_seconds) as response:
                raw = response.read().decode("utf-8")
        except urllib.error.HTTPError as error:
            raise OpenRouterError(_http_error_message(error)) from error
        except urllib.error.URLError as error:
            raise OpenRouterError(f"OpenRouter request failed: {error.reason}") from error

        try:
            data = json.loads(raw)
        except json.JSONDecodeError as error:
            raise OpenRouterError("OpenRouter returned a non-JSON response") from error

        if not isinstance(data, dict):
            raise OpenRouterError("OpenRouter returned an unexpected response shape")
        return data

    def _headers(self) -> dict[str, str]:
        openrouter = self.settings["openrouter"]
        headers = {
            "Authorization": f"Bearer {self.api_key()}",
            "Content-Type": "application/json",
        }
        referer = str(openrouter.get("http_referer") or "").strip()
        title = str(openrouter.get("app_title") or "").strip()
        if referer:
            headers["HTTP-Referer"] = referer
        if title:
            headers["X-Title"] = title
        return headers


def _reference_payload(path: Path) -> dict:
    image_path = Path(path)
    if not image_path.is_file():
        raise OpenRouterError(f"Reference image not found: {image_path}")
    mime = mimetypes.guess_type(image_path.name)[0] or "image/png"
    encoded = base64.b64encode(image_path.read_bytes()).decode("ascii")
    return {
        "type": "image_url",
        "image_url": {"url": f"data:{mime};base64,{encoded}"},
    }


def _decode_image(response: dict) -> tuple[bytes, str]:
    items = response.get("data") or []
    if not items:
        raise OpenRouterError("OpenRouter image response contained no image data")

    item = items[0]
    media_type = item.get("media_type") or "image/png"
    if item.get("b64_json"):
        return base64.b64decode(item["b64_json"]), media_type

    url = item.get("url")
    if not url:
        raise OpenRouterError("OpenRouter image response had neither b64_json nor url")

    try:
        with urllib.request.urlopen(url, timeout=60) as response_file:
            return response_file.read(), media_type
    except urllib.error.URLError as error:
        raise OpenRouterError(f"Could not download generated image: {error.reason}") from error


def _http_error_message(error: urllib.error.HTTPError) -> str:
    detail = error.read().decode("utf-8", errors="replace")
    try:
        parsed = json.loads(detail)
        message = (parsed.get("error") or {}).get("message") or detail
    except json.JSONDecodeError:
        message = detail or error.reason
    return f"OpenRouter HTTP {error.code}: {message}"


def _warn_if_costly(cost: object, settings: dict) -> None:
    if cost is None:
        return
    try:
        amount = float(cost)
    except (TypeError, ValueError):
        return

    limits = settings.get("cost") or {}
    warn_at = limits.get("warn_per_shot_usd")
    max_at = limits.get("max_per_shot_usd")
    if warn_at is not None and amount >= float(warn_at):
        print(f"Cost warning: generation cost ${amount:.4f} (warn at ${float(warn_at):.2f})")
    if max_at is not None and amount > float(max_at):
        print(f"Cost limit: generation cost ${amount:.4f} exceeds max ${float(max_at):.2f}")
