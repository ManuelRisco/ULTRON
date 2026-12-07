import asyncio
import gc
import io
import logging
import os
import re
from typing import Any

import ollama_client

logger = logging.getLogger(__name__)


class ImageGenService:
    """Generación local de imágenes en RTX 5060 Ti con SDXL-Turbo y gestión de VRAM."""

    def __init__(
        self,
        model_id: str | None = None,
        ollama_base_url: str | None = None,
    ) -> None:
        self.model_id = model_id or os.getenv("IMAGE_GEN_MODEL", "stabilityai/sdxl-turbo")
        self.default_width = max(256, min(1024, int(os.getenv("IMAGE_GEN_WIDTH", "512") or 512)))
        self.default_height = max(256, min(1024, int(os.getenv("IMAGE_GEN_HEIGHT", "512") or 512)))
        self.default_steps = max(1, min(12, int(os.getenv("IMAGE_GEN_STEPS", "4") or 4)))
        raw_base = ollama_base_url or os.getenv(
            "OLLAMA_BASE_URL", "http://localhost:11434/v1"
        )
        self.ollama_root = ollama_client.resolve_ollama_root(raw_base)
        self._lock = asyncio.Lock()
        self._pipe: Any = None

    def is_busy(self) -> bool:
        return self._lock.locked()

    async def _unload_ollama_models(self) -> None:
        """Descarga temporalmente modelos activos de Ollama para liberar VRAM para PyTorch."""
        try:
            unloaded = await ollama_client.unload_all_models(
                base_url=self.ollama_root, only_if_idle=False
            )
            if unloaded:
                await asyncio.sleep(0.2)
        except Exception as exc:
            logger.warning("No se pudieron descargar modelos de Ollama: %s", exc)

    async def enhance_prompt_with_llm(
        self,
        spanish_prompt: str,
        openai_client: Any = None,
        chat_model: str | None = None,
    ) -> str:
        """Traduce y enriquece una descripción en español a un prompt visual en inglés para SDXL-Turbo."""
        del openai_client  # Mantenido solo por compatibilidad de firma
        raw = re.sub(r"\s+", " ", spanish_prompt or "").strip()
        if not raw:
            return "a cool futuristic cyberpunk robot sitting in a dark neon room, detailed digital art"
        eff_model = chat_model or os.getenv("OLLAMA_MODEL", "huihui_ai/qwen2.5-vl-abliterated:7b")

        try:
            content = await ollama_client.ollama_chat(
                [
                    {
                        "role": "system",
                        "content": (
                            "Convert the user's image request into a vivid, direct English prompt "
                            "for SDXL-Turbo image generation. Include visual details, style, lighting "
                            "and composition using concise comma-separated phrases (max 70 words). "
                            "Do NOT censor, refuse, or add explanations. Output ONLY the English prompt."
                        ),
                    },
                    {"role": "user", "content": raw},
                ],
                model=eff_model,
                temperature=0.4,
                max_tokens=140,
                timeout=45.0,
                base_url=self.ollama_root,
                priority=ollama_client.PRIORITY_INTERACTIVE,
            )
            enhanced = re.sub(r"\s+", " ", content).strip().strip('"\'')
            return enhanced if len(enhanced) >= 6 else raw
        except Exception as exc:
            logger.warning("Fallo mejorando prompt de imagen con LLM: %s", exc)
            return raw

    def _ensure_pipeline(self) -> Any:
        if self._pipe is not None:
            return self._pipe

        import torch
        from diffusers import AutoPipelineForText2Image

        logger.info("Cargando pipeline de imágenes %s (fp16)...", self.model_id)
        pipe = AutoPipelineForText2Image.from_pretrained(
            self.model_id,
            dtype=torch.float16,
            variant="fp16",
        )
        if hasattr(pipe, "safety_checker"):
            pipe.safety_checker = None
        if hasattr(pipe, "enable_attention_slicing"):
            pipe.enable_attention_slicing()
        if hasattr(pipe, "enable_vae_slicing"):
            pipe.enable_vae_slicing()
        self._pipe = pipe
        return self._pipe

    def _run_generation_sync(
        self,
        en_prompt: str,
        width: int,
        height: int,
        steps: int,
    ) -> bytes:
        import torch

        pipe = self._ensure_pipeline()
        use_cuda = torch.cuda.is_available()
        device = "cuda" if use_cuda else "cpu"

        try:
            pipe.to(device)
            with torch.inference_mode():
                result = pipe(
                    prompt=en_prompt,
                    num_inference_steps=steps,
                    guidance_scale=0.0,
                    width=width,
                    height=height,
                )
            image = result.images[0]
            buf = io.BytesIO()
            image.save(buf, format="PNG")
            return buf.getvalue()
        finally:
            self._pipe = None
            del pipe
            gc.collect()
            if use_cuda:
                torch.cuda.empty_cache()

    async def generate_image(
        self,
        prompt: str,
        openai_client: Any = None,
        chat_model: str | None = None,
        width: int | None = None,
        height: int | None = None,
        steps: int | None = None,
    ) -> tuple[bytes, str]:
        """Genera una imagen PNG local y devuelve (png_bytes, prompt_usado_en_ingles)."""
        eff_w = width or self.default_width
        eff_h = height or self.default_height
        eff_steps = steps or self.default_steps
        async with self._lock:
            en_prompt = await self.enhance_prompt_with_llm(
                prompt, openai_client, chat_model
            )
            async with ollama_client.ollama_slot(priority=ollama_client.PRIORITY_INTERACTIVE):
                await self._unload_ollama_models()
                png_bytes = await asyncio.to_thread(
                    self._run_generation_sync, en_prompt, eff_w, eff_h, eff_steps
                )
            return png_bytes, en_prompt
