import asyncio
import gc
import io
import logging
import os
import re
from typing import Any

import aiohttp
from openai import AsyncOpenAI

logger = logging.getLogger(__name__)


def _derive_ollama_root(base_url: str) -> str:
    root = (base_url or "http://localhost:11434").strip().rstrip("/")
    if root.endswith("/v1"):
        root = root[:-3]
    return root.rstrip("/")


class ImageGenService:
    """Generación local de imágenes en RTX 5060 Ti con SDXL-Turbo y gestión de VRAM."""

    def __init__(
        self,
        model_id: str | None = None,
        ollama_base_url: str | None = None,
    ) -> None:
        self.model_id = model_id or os.getenv("IMAGE_GEN_MODEL", "stabilityai/sdxl-turbo")
        raw_base = ollama_base_url or os.getenv(
            "OLLAMA_BASE_URL", "http://localhost:11434/v1"
        )
        self.ollama_root = _derive_ollama_root(raw_base)
        self._lock = asyncio.Lock()
        self._pipe: Any = None

    async def _unload_ollama_models(self) -> None:
        """Descarga temporalmente modelos activos de Ollama para liberar VRAM para PyTorch."""
        timeout = aiohttp.ClientTimeout(total=15.0)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(f"{self.ollama_root}/api/ps") as resp:
                    if resp.status >= 400:
                        return
                    data = await resp.json()

                models = data.get("models") or []
                for m in models:
                    name = m.get("name") or m.get("model")
                    if not name:
                        continue
                    try:
                        async with session.post(
                            f"{self.ollama_root}/api/generate",
                            json={"model": name, "keep_alive": 0},
                        ) as r1:
                            if r1.status >= 400:
                                async with session.post(
                                    f"{self.ollama_root}/api/embed",
                                    json={"model": name, "input": "", "keep_alive": 0},
                                ):
                                    pass
                        logger.info("VRAM liberada descargando temporalmente %s", name)
                    except Exception as exc:
                        logger.warning("No se pudo descargar %s de Ollama: %s", name, exc)
            if models:
                await asyncio.sleep(0.4)
        except Exception as exc:
            logger.warning("No se pudo consultar /api/ps en Ollama: %s", exc)

    async def enhance_prompt_with_llm(
        self,
        spanish_prompt: str,
        openai_client: AsyncOpenAI | None,
        chat_model: str | None,
    ) -> str:
        """Traduce y enriquece una descripción en español a un prompt visual en inglés para SDXL-Turbo."""
        raw = re.sub(r"\s+", " ", spanish_prompt or "").strip()
        if not raw:
            return "a cool futuristic cyberpunk robot sitting in a dark neon room, detailed digital art"
        if openai_client is None or not chat_model:
            return raw

        try:
            resp = await openai_client.chat.completions.create(
                model=chat_model,
                messages=[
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
                temperature=0.4,
                max_tokens=140,
            )
            enhanced = re.sub(r"\s+", " ", (resp.choices[0].message.content or "")).strip()
            enhanced = enhanced.strip('"\'')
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
            torch_dtype=torch.float16,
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
            try:
                pipe.to("cpu")
            except Exception:
                pass
            self._pipe = None
            del pipe
            gc.collect()
            if use_cuda:
                torch.cuda.empty_cache()

    async def generate_image(
        self,
        prompt: str,
        openai_client: AsyncOpenAI | None = None,
        chat_model: str | None = None,
        width: int = 512,
        height: int = 512,
        steps: int = 4,
    ) -> tuple[bytes, str]:
        """Genera una imagen PNG local y devuelve (png_bytes, prompt_usado_en_ingles)."""
        async with self._lock:
            en_prompt = await self.enhance_prompt_with_llm(
                prompt, openai_client, chat_model
            )
            await self._unload_ollama_models()
            png_bytes = await asyncio.to_thread(
                self._run_generation_sync, en_prompt, width, height, steps
            )
            return png_bytes, en_prompt
