import asyncio
import logging
import os
import weakref
from typing import Any

import aiohttp
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

_sessions_by_loop: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, aiohttp.ClientSession] = (
    weakref.WeakKeyDictionary()
)


def resolve_ollama_root(base_url: str | None = None) -> str:
    """Convierte OLLAMA_BASE_URL (con o sin /v1) en la raíz HTTP nativa de Ollama."""
    raw = (base_url or os.getenv("OLLAMA_BASE_URL", "http://localhost:11434/v1")).strip().rstrip("/")
    if raw.endswith("/v1"):
        raw = raw[:-3]
    return raw.rstrip("/") or "http://localhost:11434"


def _get_loop_session() -> aiohttp.ClientSession:
    loop = asyncio.get_running_loop()
    sess = _sessions_by_loop.get(loop)
    if sess is None or sess.closed:
        connector = aiohttp.TCPConnector(limit=16)
        sess = aiohttp.ClientSession(connector=connector)
        _sessions_by_loop[loop] = sess
    return sess


async def close_ollama_session() -> None:
    """Cierra la sesión aiohttp del loop actual si sigue abierta."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    sess = _sessions_by_loop.pop(loop, None)
    if sess is not None and not sess.closed:
        await sess.close()


async def ollama_chat(
    messages: list[dict[str, str]],
    *,
    model: str,
    temperature: float = 0.7,
    max_tokens: int = 1024,
    num_ctx: int | None = None,
    keep_alive: str | int | None = None,
    timeout: float = 120.0,
    base_url: str | None = None,
) -> str:
    """Llama al endpoint nativo /api/chat de Ollama respetando num_ctx y keep_alive."""
    root = resolve_ollama_root(base_url)
    eff_ctx = (
        int(num_ctx)
        if num_ctx is not None
        else max(4096, int(os.getenv("OLLAMA_NUM_CTX", "8192") or 8192))
    )
    eff_keep = (
        keep_alive
        if keep_alive is not None
        else (os.getenv("OLLAMA_CHAT_KEEP_ALIVE", "3m").strip() or "3m")
    )
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": False,
        "keep_alive": eff_keep,
        "options": {
            "num_ctx": eff_ctx,
            "temperature": float(temperature),
            "num_predict": int(max_tokens),
        },
    }

    last_exc: Exception | None = None
    sess = _get_loop_session()
    req_timeout = aiohttp.ClientTimeout(total=float(timeout))
    for attempt in range(2):
        try:
            async with sess.post(
                f"{root}/api/chat", json=payload, timeout=req_timeout
            ) as resp:
                if resp.status >= 500 and attempt == 0:
                    await asyncio.sleep(0.4)
                    continue
                if resp.status >= 400:
                    body = await resp.text()
                    raise RuntimeError(f"Ollama /api/chat HTTP {resp.status}: {body[:240]}")
                data = await resp.json()
                return str((data.get("message") or {}).get("content") or "").strip()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            last_exc = exc
            if attempt == 0:
                await asyncio.sleep(0.3)
                continue
            raise
    if last_exc is not None:
        raise last_exc
    return ""


async def ollama_embed(
    text: str,
    *,
    model: str,
    keep_alive: str | int | None = None,
    timeout: float = 60.0,
    base_url: str | None = None,
) -> list[float]:
    """Llama a /api/embed de Ollama con keep_alive corto para liberar RAM del runner de embeddings."""
    root = resolve_ollama_root(base_url)
    eff_keep = (
        keep_alive
        if keep_alive is not None
        else (os.getenv("OLLAMA_EMBED_KEEP_ALIVE", "90s").strip() or "90s")
    )
    payload: dict[str, Any] = {
        "model": model,
        "input": text,
        "keep_alive": eff_keep,
    }
    sess = _get_loop_session()
    req_timeout = aiohttp.ClientTimeout(total=float(timeout))
    for attempt in range(3):
        try:
            async with sess.post(
                f"{root}/api/embed", json=payload, timeout=req_timeout
            ) as resp:
                if resp.status >= 500 and attempt < 2:
                    await asyncio.sleep(0.4 * (attempt + 1))
                    continue
                if resp.status >= 400:
                    body = await resp.text()
                    raise RuntimeError(f"Ollama /api/embed HTTP {resp.status}: {body[:200]}")
                data = await resp.json()
                embs = data.get("embeddings") or []
                if not embs:
                    raise RuntimeError("Ollama /api/embed devolvió lista vacía")
                return list(embs[0])
        except asyncio.CancelledError:
            raise
        except Exception:
            if attempt < 2:
                await asyncio.sleep(0.4 * (attempt + 1))
                continue
            raise
    return []
