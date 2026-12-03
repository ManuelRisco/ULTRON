import base64
import io
import logging
import os
import re
from typing import Any

import aiohttp
from PIL import Image

logger = logging.getLogger(__name__)

_IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")
_MAX_IMAGE_BYTES = 10 * 1024 * 1024


def _derive_ollama_root(base_url: str) -> str:
    root = (base_url or "http://localhost:11434").strip().rstrip("/")
    if root.endswith("/v1"):
        root = root[:-3]
    return root.rstrip("/")


class VisionService:
    """Análisis local de imágenes usando modelo multimodal en Ollama."""

    def __init__(
        self,
        ollama_base_url: str | None = None,
        model: str | None = None,
        timeout: float = 120.0,
    ) -> None:
        raw_base = ollama_base_url or os.getenv(
            "OLLAMA_BASE_URL", "http://localhost:11434/v1"
        )
        self.ollama_root = _derive_ollama_root(raw_base)
        self.model = model or os.getenv(
            "OLLAMA_VISION_MODEL", "huihui_ai/qwen2.5-vl-abliterated:7b"
        )
        self.timeout = timeout

    @staticmethod
    def is_image_attachment(attachment: Any) -> bool:
        """Indica si un adjunto de Discord corresponde a una imagen soportada."""
        ctype = (getattr(attachment, "content_type", None) or "").lower()
        if ctype.startswith("image/"):
            return True
        filename = (getattr(attachment, "filename", None) or "").lower()
        return filename.endswith(_IMAGE_EXTENSIONS)

    @staticmethod
    def prepare_image_b64(raw_bytes: bytes, max_side: int = 1280) -> str:
        """Normaliza la imagen a JPEG RGB y la codifica en base64 para Ollama."""
        with Image.open(io.BytesIO(raw_bytes)) as img:
            if getattr(img, "is_animated", False):
                img.seek(0)
            if img.mode != "RGB":
                img = img.convert("RGB")
            w, h = img.size
            if max(w, h) > max_side:
                scale = max_side / float(max(w, h))
                img = img.resize(
                    (max(1, int(w * scale)), max(1, int(h * scale))),
                    Image.Resampling.LANCZOS,
                )
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=88)
            return base64.b64encode(buf.getvalue()).decode("ascii")

    async def describe_image_bytes(
        self,
        raw_bytes: bytes,
        user_hint: str = "",
    ) -> str:
        """Describe en español el contenido real y texto visible de una imagen."""
        b64 = self.prepare_image_b64(raw_bytes)
        hint_part = (
            f" El usuario comentó o preguntó: '{user_hint.strip()}'."
            if user_hint and user_hint.strip()
            else ""
        )
        prompt = (
            "Describe con precisión y en español natural qué aparece en esta imagen "
            "(objetos, personas, escena, meme, captura de pantalla y cualquier texto visible "
            "transcrito literalmente si es relevante). Sé claro, directo y sin sermones."
            f"{hint_part}"
        )

        payload = {
            "model": self.model,
            "messages": [
                {
                    "role": "user",
                    "content": prompt,
                    "images": [b64],
                }
            ],
            "stream": False,
            "keep_alive": "2m",
        }
        timeout = aiohttp.ClientTimeout(total=self.timeout)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(f"{self.ollama_root}/api/chat", json=payload) as resp:
                if resp.status >= 400:
                    err_txt = await resp.text()
                    raise RuntimeError(
                        f"Ollama vision error {resp.status}: {err_txt[:300]}"
                    )
                data = await resp.json()

        content = ((data.get("message") or {}).get("content") or "").strip()
        return re.sub(r"\s+", " ", content).strip()

    async def analyze_discord_message_images(
        self,
        message: Any,
        user_hint: str = "",
        max_images: int = 2,
    ) -> list[str]:
        """Lee imágenes adjuntas del mensaje (o del mensaje al que responde)."""
        attachments = [
            att
            for att in (getattr(message, "attachments", None) or [])
            if self.is_image_attachment(att)
        ]

        if not attachments and getattr(message, "reference", None) is not None:
            ref_msg = getattr(message.reference, "resolved", None)
            if ref_msg is None and getattr(message.reference, "message_id", None):
                try:
                    ref_msg = await message.channel.fetch_message(
                        message.reference.message_id
                    )
                except Exception:
                    ref_msg = None
            if ref_msg is not None:
                attachments = [
                    att
                    for att in (getattr(ref_msg, "attachments", None) or [])
                    if self.is_image_attachment(att)
                ]

        descriptions: list[str] = []
        for att in attachments[:max_images]:
            size = getattr(att, "size", 0) or 0
            if size > _MAX_IMAGE_BYTES:
                descriptions.append(
                    f"(Imagen '{getattr(att, 'filename', 'archivo')}' demasiado pesada para analizar)"
                )
                continue
            try:
                raw_bytes = await att.read()
                desc = await self.describe_image_bytes(raw_bytes, user_hint=user_hint)
                if desc:
                    descriptions.append(desc)
            except Exception as exc:
                logger.warning(
                    "Error analizando imagen '%s': %s",
                    getattr(att, "filename", "imagen"),
                    exc,
                )
        return descriptions
