import asyncio
from contextlib import asynccontextmanager
import heapq
import logging
import os
import time
import weakref
from typing import Any, AsyncIterator

import aiohttp
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

PRIORITY_INTERACTIVE = 0
PRIORITY_HELPER = 1
PRIORITY_BACKGROUND = 2

_sessions_by_loop: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, aiohttp.ClientSession] = (
    weakref.WeakKeyDictionary()
)
_schedulers_by_loop: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, "_OllamaPriorityScheduler"] = (
    weakref.WeakKeyDictionary()
)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on", "si")


_gaming_mode_enabled: bool = _env_bool("GAMING_MODE_ENABLED", False)
_VALID_GAMING_POLICIES = ("throttle", "defer", "normal")


def _normalize_gaming_policy(policy: str | None) -> str:
    raw = (policy or "").strip().lower()
    return raw if raw in _VALID_GAMING_POLICIES else "throttle"


_gaming_memory_policy: str = _normalize_gaming_policy(
    os.getenv("GAMING_MEMORY_POLICY", "throttle")
)


def is_gaming_mode() -> bool:
    """Indica si el modo juego/ligero está activo en tiempo de ejecución."""
    return _gaming_mode_enabled


def set_gaming_mode(enabled: bool) -> None:
    """Activa o desactiva el modo juego/ligero en tiempo de ejecución."""
    global _gaming_mode_enabled
    _gaming_mode_enabled = bool(enabled)


def get_gaming_memory_policy() -> str:
    """Política del Proceso 2 (BGE-M3/RAG/memoria en 2o plano) bajo Modo Juego: throttle|defer|normal."""
    return _gaming_memory_policy


def set_gaming_memory_policy(policy: str | None) -> str:
    """Actualiza en caliente la política de memoria en segundo plano bajo Modo Juego."""
    global _gaming_memory_policy
    _gaming_memory_policy = _normalize_gaming_policy(policy)
    return _gaming_memory_policy


def _resolve_int_env(
    name: str,
    default: int,
    *,
    minimum: int = 0,
    maximum: int = 65536,
) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        val = default
    else:
        try:
            val = int(raw.strip())
        except ValueError:
            val = default
    return max(minimum, min(maximum, val))


def get_chat_priority() -> int:
    """Prioridad configurable para inferencia conversacional (Proceso 3)."""
    return _resolve_int_env("OLLAMA_CHAT_PRIORITY", PRIORITY_INTERACTIVE, minimum=0, maximum=10)


def get_rag_priority() -> int:
    """Prioridad configurable para embeddings/RAG interactivo (Proceso 2)."""
    return _resolve_int_env("OLLAMA_RAG_PRIORITY", PRIORITY_HELPER, minimum=0, maximum=10)


def get_memory_bg_priority() -> int:
    """Prioridad configurable para consolidación, hechos y evolución en segundo plano."""
    return _resolve_int_env("OLLAMA_MEMORY_BG_PRIORITY", PRIORITY_BACKGROUND, minimum=0, maximum=10)


def _resolve_max_concurrency() -> int:
    return _resolve_int_env("OLLAMA_MAX_CONCURRENCY", 1, minimum=1, maximum=8)


class _OllamaPriorityScheduler:
    """Cola de prioridad por event loop para separar chat, RAG/BGE-M3 y fondo sin saturar GPU."""

    def __init__(self) -> None:
        self.in_flight: int = 0
        self.active_chat: int = 0
        self.active_embed: int = 0
        self.interactive_waiters: int = 0
        self.total_requests: int = 0
        self.total_chat: int = 0
        self.total_embed: int = 0
        self.max_concurrent_observed: int = 0
        self._seq: int = 0
        self._waiters: list[tuple[int, int, asyncio.Future[None], str]] = []

    def _wake_next(self) -> None:
        limit = _resolve_max_concurrency()
        while self._waiters and self.in_flight < limit:
            _, _, fut, kind = heapq.heappop(self._waiters)
            if fut.done():
                continue
            self.in_flight += 1
            if kind == "chat":
                self.active_chat += 1
            elif kind == "embed":
                self.active_embed += 1
            if self.in_flight > self.max_concurrent_observed:
                self.max_concurrent_observed = self.in_flight
            fut.set_result(None)

    def _queued_breakdown(self) -> tuple[int, int, int]:
        q_int = 0
        q_help = 0
        q_bg = 0
        for prio, _, fut, _ in self._waiters:
            if fut.done():
                continue
            if prio <= PRIORITY_INTERACTIVE:
                q_int += 1
            elif prio == PRIORITY_HELPER:
                q_help += 1
            else:
                q_bg += 1
        return q_int, q_help, q_bg

    @asynccontextmanager
    async def slot(
        self,
        priority: int = PRIORITY_INTERACTIVE,
        kind: str = "generic",
    ) -> AsyncIterator[None]:
        prio = int(priority)
        self.total_requests += 1
        if kind == "chat":
            self.total_chat += 1
        elif kind == "embed":
            self.total_embed += 1
        limit = _resolve_max_concurrency()

        if self.in_flight < limit and not any(not f.done() and p <= prio for p, _, f, _ in self._waiters):
            self.in_flight += 1
            if kind == "chat":
                self.active_chat += 1
            elif kind == "embed":
                self.active_embed += 1
            if self.in_flight > self.max_concurrent_observed:
                self.max_concurrent_observed = self.in_flight
        else:
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[None] = loop.create_future()
            self._seq += 1
            is_inter = prio <= PRIORITY_HELPER
            if is_inter:
                self.interactive_waiters += 1
            heapq.heappush(self._waiters, (prio, self._seq, fut, kind))
            try:
                await fut
            except BaseException:
                if not fut.done():
                    fut.cancel()
                else:
                    self.in_flight = max(0, self.in_flight - 1)
                    if kind == "chat":
                        self.active_chat = max(0, self.active_chat - 1)
                    elif kind == "embed":
                        self.active_embed = max(0, self.active_embed - 1)
                    self._wake_next()
                raise
            finally:
                if is_inter:
                    self.interactive_waiters = max(0, self.interactive_waiters - 1)

        try:
            yield
        finally:
            self.in_flight = max(0, self.in_flight - 1)
            if kind == "chat":
                self.active_chat = max(0, self.active_chat - 1)
            elif kind == "embed":
                self.active_embed = max(0, self.active_embed - 1)
            self._wake_next()


def _get_scheduler() -> _OllamaPriorityScheduler:
    loop = asyncio.get_running_loop()
    sched = _schedulers_by_loop.get(loop)
    if sched is None:
        sched = _OllamaPriorityScheduler()
        _schedulers_by_loop[loop] = sched
    return sched


@asynccontextmanager
async def ollama_slot(
    priority: int = PRIORITY_INTERACTIVE,
    kind: str = "generic",
) -> AsyncIterator[None]:
    """Reserva un cupo exclusivo/prioritario de GPU para inferencia o embeddings."""
    sched = _get_scheduler()
    async with sched.slot(priority=priority, kind=kind):
        yield


def has_interactive_waiters() -> bool:
    """Indica si hay turnos interactivos esperando cola GPU."""
    try:
        sched = _schedulers_by_loop.get(asyncio.get_running_loop())
        return bool(sched and sched.interactive_waiters > 0)
    except RuntimeError:
        return False


def is_ollama_busy() -> bool:
    """Indica si hay inferencias Ollama actualmente en curso en el loop activo."""
    try:
        sched = _schedulers_by_loop.get(asyncio.get_running_loop())
        return bool(sched and (sched.in_flight > 0 or sched.interactive_waiters > 0))
    except RuntimeError:
        return False


def get_ollama_metrics() -> dict[str, Any]:
    """Devuelve métricas detalladas por proceso (Qwen vs BGE-M3), cola y modo juego."""
    info: dict[str, Any] = {
        "max_concurrency": _resolve_max_concurrency(),
        "gaming_mode": _gaming_mode_enabled,
        "memory_policy": _gaming_memory_policy,
        "active": 0,
        "in_flight": 0,
        "active_chat": 0,
        "active_embed": 0,
        "queued_interactive": 0,
        "queued_helper": 0,
        "queued_background": 0,
        "interactive_waiters": 0,
        "total_requests": 0,
        "total_chat": 0,
        "total_embed": 0,
        "max_concurrent_observed": 0,
        "chat_priority": get_chat_priority(),
        "rag_priority": get_rag_priority(),
        "memory_bg_priority": get_memory_bg_priority(),
        "chat_num_ctx": _resolve_chat_num_ctx(None),
        "embed_num_ctx": _resolve_embed_num_ctx(),
    }
    try:
        sched = _schedulers_by_loop.get(asyncio.get_running_loop())
        if sched is not None:
            q_int, q_help, q_bg = sched._queued_breakdown()
            info["active"] = sched.in_flight
            info["in_flight"] = sched.in_flight
            info["active_chat"] = sched.active_chat
            info["active_embed"] = sched.active_embed
            info["queued_interactive"] = q_int
            info["queued_helper"] = q_help
            info["queued_background"] = q_bg
            info["interactive_waiters"] = sched.interactive_waiters
            info["total_requests"] = sched.total_requests
            info["total_chat"] = sched.total_chat
            info["total_embed"] = sched.total_embed
            info["max_concurrent_observed"] = sched.max_concurrent_observed
    except RuntimeError:
        pass
    return info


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


def _resolve_chat_keep_alive(keep_alive: str | int | None) -> str | int:
    if keep_alive is not None:
        return keep_alive
    if _gaming_mode_enabled:
        return os.getenv("OLLAMA_GAMING_CHAT_KEEP_ALIVE", "45s").strip() or "45s"
    return os.getenv("OLLAMA_CHAT_KEEP_ALIVE", "3m").strip() or "3m"


def _resolve_embed_keep_alive(keep_alive: str | int | None) -> str | int:
    if keep_alive is not None:
        return keep_alive
    if _gaming_mode_enabled:
        return os.getenv("OLLAMA_GAMING_EMBED_KEEP_ALIVE", "15s").strip() or "15s"
    return os.getenv("OLLAMA_EMBED_KEEP_ALIVE", "90s").strip() or "90s"


def _resolve_chat_num_ctx(num_ctx: int | None) -> int:
    base_ctx = (
        max(4096, int(num_ctx))
        if num_ctx is not None
        else _resolve_int_env("OLLAMA_NUM_CTX", 8192, minimum=4096, maximum=65536)
    )
    if _gaming_mode_enabled:
        g_ctx = _resolve_int_env("OLLAMA_GAMING_NUM_CTX", 8192, minimum=4096, maximum=65536)
        return min(base_ctx, g_ctx)
    return base_ctx


def _resolve_chat_max_tokens(max_tokens: int, priority: int) -> int:
    eff = max(16, int(max_tokens))
    if _gaming_mode_enabled and priority <= PRIORITY_HELPER:
        g_max = _resolve_int_env("OLLAMA_GAMING_MAX_TOKENS", 512, minimum=64, maximum=4096)
        return min(eff, g_max)
    return eff


def _resolve_embed_num_ctx() -> int:
    if _gaming_mode_enabled:
        return _resolve_int_env("OLLAMA_GAMING_EMBED_NUM_CTX", 1024, minimum=512, maximum=8192)
    return _resolve_int_env("OLLAMA_EMBED_NUM_CTX", 2048, minimum=512, maximum=8192)


def _resolve_gaming_embed_cooldown_sec() -> float:
    ms = _resolve_int_env("OLLAMA_GAMING_EMBED_COOLDOWN_MS", 300, minimum=0, maximum=10000)
    return ms / 1000.0


async def ollama_chat(
    messages: list[dict[str, Any]],
    *,
    model: str,
    temperature: float = 0.7,
    max_tokens: int = 1024,
    num_ctx: int | None = None,
    keep_alive: str | int | None = None,
    timeout: float = 120.0,
    base_url: str | None = None,
    priority: int | None = None,
    images: list[str] | None = None,
    top_p: float | None = None,
    repeat_penalty: float | None = None,
    repeat_last_n: int | None = None,
    presence_penalty: float | None = None,
    frequency_penalty: float | None = None,
) -> str:
    """Llama al endpoint nativo /api/chat de Ollama con prioridad, num_ctx, max_tokens y keep_alive."""
    root = resolve_ollama_root(base_url)
    eff_prio = get_chat_priority() if priority is None else int(priority)
    eff_ctx = _resolve_chat_num_ctx(num_ctx)
    eff_max_tokens = _resolve_chat_max_tokens(max_tokens, eff_prio)
    eff_keep = _resolve_chat_keep_alive(keep_alive)

    prepared_messages = [dict(m) for m in messages]
    if images and prepared_messages:
        for m in reversed(prepared_messages):
            if m.get("role") == "user":
                if not m.get("images"):
                    m["images"] = list(images)
                break

    options: dict[str, Any] = {
        "num_ctx": eff_ctx,
        "temperature": float(temperature),
        "num_predict": int(eff_max_tokens),
    }
    if top_p is not None:
        options["top_p"] = float(top_p)
    if repeat_penalty is not None:
        options["repeat_penalty"] = float(repeat_penalty)
    if repeat_last_n is not None:
        options["repeat_last_n"] = int(repeat_last_n)
    if presence_penalty is not None:
        options["presence_penalty"] = float(presence_penalty)
    if frequency_penalty is not None:
        options["frequency_penalty"] = float(frequency_penalty)

    payload: dict[str, Any] = {
        "model": model,
        "messages": prepared_messages,
        "stream": False,
        "keep_alive": eff_keep,
        "options": options,
    }

    sess = _get_loop_session()
    req_timeout = aiohttp.ClientTimeout(total=float(timeout))

    async with ollama_slot(priority=eff_prio, kind="chat"):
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
            except (asyncio.CancelledError, asyncio.TimeoutError, TimeoutError):
                raise
            except aiohttp.ClientError:
                if attempt == 0:
                    await asyncio.sleep(0.3)
                    continue
                raise
    return ""


async def ollama_embed(
    text: str,
    *,
    model: str,
    keep_alive: str | int | None = None,
    timeout: float = 60.0,
    base_url: str | None = None,
    priority: int | None = None,
) -> list[float]:
    """Llama a /api/embed de Ollama con prioridad, num_ctx controlado para BGE-M3 y keep_alive."""
    root = resolve_ollama_root(base_url)
    eff_prio = get_rag_priority() if priority is None else int(priority)
    eff_keep = _resolve_embed_keep_alive(keep_alive)
    eff_embed_ctx = _resolve_embed_num_ctx()
    payload: dict[str, Any] = {
        "model": model,
        "input": text,
        "keep_alive": eff_keep,
        "options": {"num_ctx": eff_embed_ctx},
    }
    sess = _get_loop_session()
    req_timeout = aiohttp.ClientTimeout(total=float(timeout))

    result_vec: list[float] = []
    async with ollama_slot(priority=eff_prio, kind="embed"):
        for attempt in range(2):
            try:
                async with sess.post(
                    f"{root}/api/embed", json=payload, timeout=req_timeout
                ) as resp:
                    if resp.status >= 500 and attempt == 0:
                        await asyncio.sleep(0.4)
                        continue
                    if resp.status >= 400:
                        body = await resp.text()
                        raise RuntimeError(f"Ollama /api/embed HTTP {resp.status}: {body[:200]}")
                    data = await resp.json()
                    embs = data.get("embeddings") or []
                    if not embs:
                        raise RuntimeError("Ollama /api/embed devolvió lista vacía")
                    result_vec = list(embs[0])
                    break
            except (asyncio.CancelledError, asyncio.TimeoutError, TimeoutError):
                raise
            except aiohttp.ClientError:
                if attempt == 0:
                    await asyncio.sleep(0.4)
                    continue
                raise

    if _gaming_mode_enabled and eff_prio >= get_memory_bg_priority():
        cooldown = _resolve_gaming_embed_cooldown_sec()
        if cooldown > 0:
            await asyncio.sleep(cooldown)
    return result_vec


async def list_loaded_models(base_url: str | None = None) -> list[dict[str, Any]]:
    """Lista los modelos actualmente cargados en Ollama (/api/ps)."""
    root = resolve_ollama_root(base_url)
    sess = _get_loop_session()
    req_timeout = aiohttp.ClientTimeout(total=8.0)
    try:
        async with sess.get(f"{root}/api/ps", timeout=req_timeout) as resp:
            if resp.status >= 400:
                return []
            data = await resp.json()
            return list(data.get("models") or [])
    except Exception:
        return []


async def unload_model(
    model: str,
    *,
    base_url: str | None = None,
    only_if_idle: bool = True,
) -> bool:
    """Descarga explícitamente un modelo cargado en Ollama usando keep_alive=0."""
    if not model or (only_if_idle and is_ollama_busy()):
        return False

    root = resolve_ollama_root(base_url)
    sess = _get_loop_session()
    req_timeout = aiohttp.ClientTimeout(total=12.0)

    for endpoint, payload in (
        ("/api/generate", {"model": model, "keep_alive": 0}),
        ("/api/chat", {"model": model, "messages": [], "keep_alive": 0}),
        ("/api/embed", {"model": model, "input": "", "keep_alive": 0}),
    ):
        try:
            async with sess.post(f"{root}{endpoint}", json=payload, timeout=req_timeout) as resp:
                if resp.status < 400:
                    return True
        except Exception:
            continue
    return False


async def unload_all_models(
    *,
    base_url: str | None = None,
    only_if_idle: bool = True,
) -> int:
    """Descarga todos los modelos actualmente residentes en /api/ps si corresponde."""
    if only_if_idle and is_ollama_busy():
        return 0
    models = await list_loaded_models(base_url=base_url)
    unloaded = 0
    for m in models:
        if only_if_idle and is_ollama_busy():
            break
        name = str(m.get("name") or m.get("model") or "").strip()
        if not name:
            continue
        if await unload_model(name, base_url=base_url, only_if_idle=only_if_idle):
            unloaded += 1
            logger.info("Modelo %s descargado de Ollama (keep_alive=0).", name)
    if unloaded:
        await asyncio.sleep(0.25)
    return unloaded
