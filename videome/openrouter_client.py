"""Shared OpenRouter client. Later phases should call this module, not the API directly."""

from __future__ import annotations

import base64
import io
import json
import mimetypes
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from videome.costlog import log_generation
from videome.settings import api_key_env_name, load_settings, read_api_key

ALLOWED_API_HOSTS = {
    "openrouter.ai",
    "eu.openrouter.ai",
    "us.openrouter.ai",
}


class OpenRouterError(RuntimeError):
    """Raised when OpenRouter returns an error or an unusable response."""


class MissingAPIKeyError(OpenRouterError):
    """Raised when the environment variable named in settings is empty."""


class OpenRouterHTTPError(OpenRouterError):
    """Raised for a non-success HTTP response, with status and Retry-After."""

    def __init__(
        self,
        status_code: int,
        message: str,
        *,
        retry_after: float | None = None,
        body: dict | None = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after
        self.body = body or {}


class OpenRouterClient:
    def __init__(self, settings: dict | None = None, log_path: Path | None = None):
        self.settings = settings if settings is not None else load_settings()
        self.log_path = log_path
        openrouter = self.settings["openrouter"]
        self.base_url = str(openrouter["base_url"]).rstrip("/")
        self.videos_url = str(
            openrouter.get("videos_url") or f"{self.base_url}/videos"
        ).rstrip("/")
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
                image_data_payload(path) for path in reference_paths
            ]

        response = self._post("/images", payload)
        image_bytes, media_type = _decode_image(response)
        usage = response.get("usage") or {}
        cost = usage.get("cost")

        self.log_image_generation(
            model=image_model,
            prompt=prompt,
            cost=cost,
            purpose=purpose,
            reference_count=len(reference_paths or []),
            extra_log=extra_log,
        )
        _warn_if_costly(cost, self.settings)
        return {
            "image_bytes": image_bytes,
            "media_type": media_type,
            "model": image_model,
            "cost_usd": cost,
            "usage": usage,
        }

    def submit_video(self, payload: dict, idempotency_key: str) -> dict:
        """Submit a video job. Always sends Idempotency-Key."""
        if not idempotency_key or len(idempotency_key) > 255:
            raise OpenRouterError("Idempotency-Key must be 1-255 characters")
        return self._request_json(
            "POST",
            self.videos_url,
            payload=payload,
            extra_headers={"Idempotency-Key": idempotency_key},
        )

    def poll_video(self, polling_url: str) -> dict:
        self._assert_openrouter_video_url(polling_url)
        return self._request_json("GET", polling_url)

    def download_video(self, content_url: str) -> bytes:
        self._assert_openrouter_video_url(content_url)
        status, _headers, body = self._request(
            "GET",
            content_url,
            accept="video/mp4,application/octet-stream,*/*",
        )
        if status >= 400:
            raise _http_error_from_bytes(status, body, {})
        return body

    def log_image_generation(
        self,
        *,
        model: str,
        prompt: str,
        cost: object,
        purpose: str,
        reference_count: int,
        extra_log: dict | None = None,
    ) -> None:
        if not self.settings.get("cost", {}).get("log_every_generation", True):
            return
        log_generation(
            {
                "kind": "image",
                "purpose": purpose,
                "model": model,
                "cost_usd": cost,
                "prompt": prompt,
                "reference_count": reference_count,
                **(extra_log or {}),
            },
            path=self.log_path,
        )

    def log_video_generation(self, record: dict) -> None:
        if not self.settings.get("cost", {}).get("log_every_generation", True):
            return
        log_generation({"kind": "video", **record}, path=self.log_path)

    def complete_chat(
        self,
        messages: list[dict],
        *,
        model: str | None = None,
        response_format: dict | None = None,
        purpose: str = "chat",
        extra_log: dict | None = None,
    ) -> dict:
        """Call chat completions. Returns text, model, cost, and raw response."""
        self.api_key()
        chat_model = model or self.settings["models"]["llm"]
        payload = {
            "model": chat_model,
            "messages": messages,
        }
        if response_format:
            payload["response_format"] = response_format

        try:
            response = self._post("/chat/completions", payload)
        except OpenRouterHTTPError as error:
            msg = str(error).lower()
            if (
                response_format
                and error.status_code == 400
                and any(
                    tok in msg
                    for tok in ("response_format", "json_object", "invalid argument", "unsupported")
                )
            ):
                payload.pop("response_format", None)
                response = self._post("/chat/completions", payload)
            else:
                raise
        text = _chat_text(response)
        usage = response.get("usage") or {}
        cost = usage.get("cost")
        if self.settings.get("cost", {}).get("log_every_generation", True):
            log_generation(
                {
                    "kind": "llm",
                    "purpose": purpose,
                    "model": chat_model,
                    "cost_usd": cost,
                    **(extra_log or {}),
                },
                path=self.log_path,
            )
        _warn_if_costly(cost, self.settings)
        return {
            "text": text,
            "model": chat_model,
            "cost_usd": cost,
            "usage": usage,
            "response": response,
        }

    def synthesize_speech(
        self,
        text: str,
        *,
        model: str | None = None,
        voice: str | None = None,
        response_format: str | None = None,
        purpose: str = "tts",
        extra_log: dict | None = None,
    ) -> dict:
        """Synthesize speech. Returns audio bytes, model, and cost when known."""
        self.api_key()
        spoken = (text or "").strip()
        if not spoken:
            raise OpenRouterError("TTS input text is empty")

        tts = self.settings.get("tts") or {}
        speech_model = model or (self.settings.get("models") or {}).get("tts")
        if not speech_model:
            raise OpenRouterError("settings.yaml must set models.tts for voiceover")
        speech_voice = voice or tts.get("voice") or "en_paul_neutral"
        audio_format = response_format or tts.get("response_format") or "mp3"
        payload = {
            "model": speech_model,
            "input": spoken,
            "voice": speech_voice,
            "response_format": audio_format,
        }
        status, headers, raw = self._request(
            "POST",
            f"{self.base_url}/audio/speech",
            payload=payload,
            accept="audio/mpeg,audio/wav,application/octet-stream,application/json",
        )
        if status >= 400:
            raise _http_error_from_bytes(status, raw, headers)
        if not raw or raw[:1] in {b"{", b"["}:
            raise OpenRouterError("OpenRouter TTS response was not audio")

        generation_id = _header_value(headers, "x-generation-id")
        cost = _header_cost(headers)
        if self.settings.get("cost", {}).get("log_every_generation", True):
            log_generation(
                {
                    "kind": "tts",
                    "purpose": purpose,
                    "model": speech_model,
                    "cost_usd": cost,
                    "voice": speech_voice,
                    "characters": len(spoken),
                    "generation_id": generation_id,
                    **(extra_log or {}),
                },
                path=self.log_path,
            )
        _warn_if_costly(cost, self.settings)
        media_type = "audio/mpeg" if audio_format == "mp3" else f"audio/{audio_format}"
        return {
            "audio_bytes": raw,
            "media_type": media_type,
            "model": speech_model,
            "voice": speech_voice,
            "cost_usd": cost,
            "generation_id": generation_id,
        }

    def _post(self, path: str, payload: dict) -> dict:
        return self._request_json("POST", f"{self.base_url}{path}", payload=payload)

    def _request_json(
        self,
        method: str,
        url: str,
        payload: dict | None = None,
        extra_headers: dict | None = None,
    ) -> dict:
        status, headers, raw = self._request(
            method,
            url,
            payload=payload,
            extra_headers=extra_headers,
            accept="application/json",
        )
        if status >= 400:
            raise _http_error_from_bytes(status, raw, headers)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise OpenRouterError("OpenRouter returned a non-JSON response") from error
        if not isinstance(data, dict):
            raise OpenRouterError("OpenRouter returned an unexpected response shape")
        return data

    def _request(
        self,
        method: str,
        url: str,
        payload: dict | None = None,
        extra_headers: dict | None = None,
        accept: str = "application/json",
    ) -> tuple[int, dict, bytes]:
        headers = self._headers(accept=accept)
        if extra_headers:
            headers.update(extra_headers)
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_seconds) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as error:
            raw = error.read()
            headers = dict(error.headers or {})
            return error.code, headers, raw
        except urllib.error.URLError as error:
            raise OpenRouterError(f"OpenRouter request failed: {error.reason}") from error

    def _headers(self, accept: str = "application/json") -> dict[str, str]:
        openrouter = self.settings["openrouter"]
        headers = {
            "Authorization": f"Bearer {self.api_key()}",
            "Content-Type": "application/json",
            "Accept": accept,
        }
        referer = str(openrouter.get("http_referer") or "").strip()
        title = str(openrouter.get("app_title") or "").strip()
        if referer:
            headers["HTTP-Referer"] = referer
        if title:
            headers["X-Title"] = title
        return headers

    def _assert_openrouter_video_url(self, url: str) -> None:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or host not in ALLOWED_API_HOSTS:
            raise OpenRouterError(f"Refusing non-OpenRouter video URL: {url}")
        if "/api/v1/videos/" not in parsed.path:
            raise OpenRouterError(f"Expected an OpenRouter video URL: {url}")


def _chat_text(response: dict) -> str:
    choices = response.get("choices") or []
    if not choices:
        raise OpenRouterError("OpenRouter chat response contained no choices")
    message = choices[0].get("message") or {}
    content = message.get("content")
    if isinstance(content, str) and content.strip():
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
        text = "".join(parts).strip()
        if text:
            return text
    raise OpenRouterError("OpenRouter chat response contained no text")


def image_data_payload(
    path: Path,
    *,
    max_edge: int | None = 1536,
    max_bytes: int = 2_000_000,
    flatten_to_jpeg: bool = False,
) -> dict:
    image_path = Path(path)
    if not image_path.is_file():
        raise OpenRouterError(f"Reference image not found: {image_path}")
    raw = image_path.read_bytes()
    mime = mimetypes.guess_type(image_path.name)[0] or "image/png"
    out_bytes = raw
    out_mime = mime

    if flatten_to_jpeg or len(raw) > max_bytes or max_edge is not None:
        try:
            from PIL import Image, ImageOps

            with Image.open(io.BytesIO(raw)) as img:
                fmt = (img.format or "").upper()
                if fmt == "JPEG":
                    out_mime = "image/jpeg"
                elif fmt == "WEBP":
                    out_mime = "image/webp"
                elif fmt == "GIF":
                    out_mime = "image/gif"
                elif fmt == "PNG":
                    out_mime = "image/png"

                needs_resize = max_edge is not None and max(img.size) > max_edge
                needs_encode = flatten_to_jpeg or needs_resize or len(raw) > max_bytes
                if needs_encode:
                    img = ImageOps.exif_transpose(img)
                    if needs_resize:
                        img.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
                    buf = io.BytesIO()
                    if flatten_to_jpeg or (img.mode not in ("RGBA", "LA", "P") and len(raw) > max_bytes):
                        # Composite transparency onto white so dark line art stays clear for vision LLMs.
                        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                            rgba = img.convert("RGBA")
                            bg = Image.new("RGB", rgba.size, (255, 255, 255))
                            bg.paste(rgba, mask=rgba.split()[-1])
                            rgb = bg
                        else:
                            rgb = img.convert("RGB")
                        rgb.save(buf, format="JPEG", quality=85, optimize=True)
                        out_mime = "image/jpeg"
                    else:
                        if img.mode not in ("RGB", "RGBA", "L", "LA"):
                            img = img.convert("RGBA")
                        img.save(buf, format="PNG", optimize=True)
                        out_mime = "image/png"
                    out_bytes = buf.getvalue()
        except Exception:
            # Keep raw bytes if Pillow cannot decode (e.g., synthetic test fixtures).
            out_bytes = raw
            out_mime = mime

    encoded = base64.b64encode(out_bytes).decode("ascii")
    return {
        "type": "image_url",
        "image_url": {"url": f"data:{out_mime};base64,{encoded}"},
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


def _http_error_from_bytes(status: int, raw: bytes, headers: dict) -> OpenRouterHTTPError:
    detail = raw.decode("utf-8", errors="replace")
    parsed: dict = {}
    try:
        loaded = json.loads(detail)
        if isinstance(loaded, dict):
            parsed = loaded
            message = (loaded.get("error") or {}).get("message") or detail
        else:
            message = detail
    except json.JSONDecodeError:
        message = detail or f"HTTP {status}"
    retry_after = _parse_retry_after(headers)
    return OpenRouterHTTPError(
        status,
        f"OpenRouter HTTP {status}: {message}",
        retry_after=retry_after,
        body=parsed,
    )


def _parse_retry_after(headers: dict) -> float | None:
    for key, value in headers.items():
        if str(key).lower() == "retry-after":
            try:
                return float(value)
            except (TypeError, ValueError):
                return None
    return None


def _header_value(headers: dict, name: str) -> str | None:
    for key, value in headers.items():
        if str(key).lower() == name.lower():
            text = str(value).strip()
            return text or None
    return None


def _header_cost(headers: dict) -> float | None:
    for name in ("x-openrouter-cost", "x-cost"):
        raw = _header_value(headers, name)
        if raw is None:
            continue
        try:
            return float(raw)
        except ValueError:
            return None
    return None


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
