import asyncio
import io
import logging
import os
import random
import re
import subprocess
import sys
import time
import unicodedata
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any

import discord
from discord.ext import commands, tasks
from dotenv import load_dotenv

import database
import intent_router
from autonomy_service import AutonomyService
from evolution_service import EvolutionService
from knowledge_graph import KnowledgeGraphService
from llm_service import LLMService
from memory_service import MemoryService
import ollama_client
from ollama_client import close_ollama_session
from presence_service import PresenceService
from web_service import WebService

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("ultron.bot")

_USER_MENTION_PREFIX_RE = re.compile(r"^<@!?(\d+)>\s+(.+)$", re.DOTALL)
_ULTRON_WAKE_RE = re.compile(
    r"\b(?:u+l+t+r+o+n+(?:cito|sito|azo|in|zote)?|ultro)\b",
    re.IGNORECASE,
)
_BOT_REF_RE = re.compile(
    r"\b(?:u+l+t+r+o+n+(?:cito|sito|azo|in|zote)?|ultro|bot)\b",
    re.IGNORECASE,
)
_LEADING_VOCATIVE_RE = re.compile(
    r"^\s*(?:(?:oye|ey|hey|hola|oe|che|weon|wn|wena)\s+)?(?:[uú]+l+t+r+[oó]+n+(?:cito|sito|azo|[ií]n|zote)?|ultro)\b[\s,:;!\-]*",
    re.IGNORECASE,
)
_LEADING_POLITE_RE = re.compile(
    r"^(?:(?:por\s+favor|porfa|pls|plis)\s+)?(?:me\s+puedes\s+|puedes\s+|podr[ií]as\s+|quiero\s+que\s+)?",
    re.IGNORECASE,
)
_TRAILING_VOCATIVE_RE = re.compile(
    r"[\s,!.]*(?:\b(?:por\s+favor|porfa|pls|plis)\b[\s,!.]*)?(?:\b(?:[uú]+l+t+r+[oó]+n+(?:cito|sito|azo|[ií]n|zote)?|ultro)\b[\s,!.]*)?(?:\b(?:por\s+favor|porfa|pls|plis)\b[\s,!.]*)?$",
    re.IGNORECASE,
)
_SILENCE_DIRECT_RE = re.compile(
    r"\b(?:no\s+hables|no\s+respondas|no\s+contestes|no\s+escribas|deja\s+de\s+hablar|para\s+de\s+hablar|callate|calla|silencio|shh+|solo\s+lee|lee\s+no\s*mas|solo\s+escucha|escucha\s+no\s*mas|quedate\s+callado|muteate|silenciate)\b"
)
_SILENCE_UNAMBIGUOUS_RE = re.compile(
    r"\b(?:solo\s+lee|lee\s+no\s*mas|solo\s+escucha|escucha\s+no\s*mas|muteate|silenciate)\b"
)
_UNMUTE_PHRASE_RE = re.compile(
    r"\b(?:ya\s+puedes\s+hablar|puedes\s+hablar|vuelve\s+a\s+hablar|habla(?:me)?\s+(?:ya|de\s+nuevo|otra\s+vez)|despierta|desmuteate)\b"
)
_UNMUTE_SHORT_CMD_RE = re.compile(
    r"^(?:ya\s+)?(?:habla|hablame|responde|respondeme|contesta|contestame)(?:\s+(?:ya|no\s*mas|ahora))?[!.?\s]*$"
)
_EXPLICIT_SOFT_BOT_HINT_RE = re.compile(
    r"\b(?:bot|ia|t[uú]\s+qu[eé]\s+opinas|qu[eé]\s+opinas|dime|explica(?:me)?|ayuda(?:me)?)\b",
    re.IGNORECASE,
)
_TEXT_SPEAK_IN_VOICE_RE = re.compile(
    r"^(?:habla(?:me|nos)?(?:\s+(?:ahora|ya|algo|en\s+voz))?|di\s+algo|saluda(?:nos)?|presentate)$"
)
_NEGATED_SILENCE_RE = re.compile(r"\bno\s+te\s+calles\b")
_IMAGE_GEN_INTENT_RE = re.compile(
    r"^\s*(?:"
    r"(?:genera(?:me)?|gen[eé]rame|crea(?:me)?|cr[eé]ame|haz(?:me)?|saca(?:me)?|s[aá]came|"
    r"pinta(?:me)?|p[ií]ntame|dise[nñ]a(?:me)?|mu[eé]stra(?:me)?|m[aá]nda(?:me)?)"
    r"\s+(?:una?\s+)?(?:imagen|foto|dibujo|ilustraci[oó]n|arte|meme|retrato|logo|fondo|wallpaper)"
    r"(?:\s+(?:de|sobre|con|donde))?\s+"
    r"|"
    r"(?:dib[uú]ja(?:me)?|p[ií]nta(?:me)?|imag[ií]na(?:me)?|il[uú]stra(?:me)?)"
    r"(?:\s+(?:una?\s+)?(?:imagen|foto|dibujo|ilustraci[oó]n|meme)(?:\s+(?:de|sobre|con|donde))?)?\s+"
    r")(.+)$",
    re.IGNORECASE | re.DOTALL,
)
_IMAGE_GEN_POLITE_INF_RE = re.compile(
    r"^\s*(?:"
    r"(?:generar|generes|crear|crees|hacer|hagas|sacar|saques|pintar|pintes|dise[nñ]ar|dise[nñ]es|mostrar|muestres|mandar|mandes)"
    r"\s+(?:una?\s+)?(?:imagen|foto|dibujo|ilustraci[oó]n|arte|meme|retrato|logo|fondo|wallpaper)"
    r"(?:\s+(?:de|sobre|con|donde))?\s+"
    r"|"
    r"(?:dibujar|dibujes|imaginar|imagines|ilustrar|ilustres)"
    r"(?:\s+(?:una?\s+)?(?:imagen|foto|dibujo|ilustraci[oó]n|meme)(?:\s+(?:de|sobre|con|donde))?)?\s+"
    r")(.+)$",
    re.IGNORECASE | re.DOTALL,
)
_REACTION_HIGH_SIGNAL_RE = re.compile(
    r"(?:\b(?:j+a+j+[ja]*|x+d+|lmao|wtf|bruh|mentira|falso|cap|humo|floro|puro\s+floro|"
    r"cumplea[ñn]os|feliz\s+cumple|ganamos|gan[eé]|perdimos|perd[ií]|me\s+mor[ií]|"
    r"cagado|cagada|ctm|ctmr|ptm|palta|roche|fino|brutal|epico|[eé]pico|god|goat|basado|"
    r"funado|turbio|sospechoso|sus|rip|triste|chisme|chismesito|leyenda|crack|f\s+en\s+el\s+chat)\b"
    r"|[!?]{2,})",
    re.IGNORECASE,
)
_REACTION_SKIP_RE = re.compile(
    r"^(?:ok(?:ay)?|si+|sí+|no+|ya+|bueno|hola|hey|alo|al[oó]|que|qu[eé]|eh|hmm+|aja|aj[aá]|dale|listo)[.!?\s]*$",
    re.IGNORECASE,
)
_FILLER_ONLY_RE = re.compile(
    r"^(?:j+a+j+[ja]*|x+d+|lol|lmao|ok(?:ay)?|si+|sí+|no+|ya+|f+|gg+|wdym|wtf|bro+|bruh|mano+|causa+|[?.!,…\s]+)+$",
    re.IGNORECASE,
)
_VOICE_INTENTS = frozenset(
    {
        "voice_join",
        "voice_leave",
        "voice_mode",
        "voice_train_start",
        "voice_train_confirm",
        "voice_train_cancel",
        "voice_use_profile",
        "voice_use_default",
        "voice_list",
        "voice_delete_self",
    }
)
_EXPLICIT_VOICE_HINT_RE = re.compile(
    r"\b(?:voz|voces|llama?da|call|vc|clon\w*|entrena\w*\s+(?:mi\s+|la\s+|una\s+)?voz|audio|micro)\b",
    re.IGNORECASE,
)
_PURE_NOISE_RE = re.compile(
    r"^(?:j+a+j+[ja]*|h+a+h+[ha]*|x+d+|lol|lmao|f+|gg+|wtf|[?.!,…\s]+)+$",
    re.IGNORECASE,
)
_CONVERSATION_CLOSER_RE = re.compile(
    r"^(?:ok(?:ay)?|ya+|bueno|vale|dale|listo|gracias|chau|chao|bye|nos\s+vemos|hasta\s+luego|"
    r"me\s+voy(?:\s+a\s+\w+)?|voy\s+a\s+(?:comer|dormir|banarme|salir|jugar|estudiar|trabajar)|"
    r"ya\s+vuelvo|vuelvo\s+luego|nada\s+mas|ahi\s+nos\s+vemos)[!.\s]*$",
    re.IGNORECASE,
)
_LEADING_EXPLICIT_CALL_RE = re.compile(
    r"^(?:oye|ey|hey|hola|oe|che|weon|wevon|wn|wena|bro|mano|causa)\s+([a-z0-9_]{3,24})\b",
    re.IGNORECASE,
)
_LEADING_NAME_VOCATIVE_RE = re.compile(
    r"^([a-z0-9_]{3,24})(?:\s*([,;:!?]+)|\s+([a-z0-9_]+)|$)",
    re.IGNORECASE,
)
_DIRECT_SECOND_PERSON_NEXT_WORDS = frozenset(
    {
        "ven",
        "vente",
        "mira",
        "pasa",
        "pasame",
        "manda",
        "mandame",
        "juegas",
        "jugamos",
        "entras",
        "entra",
        "sube",
        "baja",
        "sal",
        "vas",
        "vienes",
        "eres",
        "estas",
        "tienes",
        "puedes",
        "quieres",
        "sabes",
        "haces",
        "dices",
        "dime",
        "habla",
        "hablame",
        "responde",
        "contesta",
        "calla",
        "callate",
        "deja",
        "pon",
        "saca",
        "toma",
        "revisa",
        "checa",
        "fijate",
        "escucha",
        "ayuda",
        "ayudame",
        "te",
        "tu",
        "bro",
        "mano",
        "causa",
        "weon",
        "wevon",
        "wn",
        "ctm",
        "ctmr",
        "ptm",
        "hola",
        "oe",
        "oye",
        "hey",
        "ey",
    }
)
_COMMON_NON_NAME_WORDS = frozenset(
    {
        "que",
        "como",
        "cuando",
        "donde",
        "quien",
        "cual",
        "porque",
        "pero",
        "para",
        "por",
        "con",
        "sin",
        "una",
        "uno",
        "unos",
        "unas",
        "los",
        "las",
        "del",
        "este",
        "esta",
        "esto",
        "eso",
        "esa",
        "ese",
        "aqui",
        "alla",
        "ahi",
        "bien",
        "mal",
        "mas",
        "muy",
        "asi",
        "todo",
        "nada",
        "algo",
        "alguien",
        "nadie",
        "ahora",
        "hoy",
        "ayer",
        "manana",
        "siempre",
        "nunca",
        "tambien",
        "tampoco",
        "entonces",
        "bueno",
        "claro",
        "obvio",
        "creo",
        "sabes",
        "dime",
        "cuenta",
        "explica",
        "habla",
        "mira",
        "escucha",
        "jaja",
        "jajaja",
        "hola",
        "oye",
        "bro",
        "mano",
        "causa",
        "amigo",
        "gente",
        "chicos",
        "todos",
        "bot",
        "ultron",
        "ultro",
    }
)


def _env_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
        "si",
        "sí",
        "enabled",
        "activo",
        "activado",
    )

MODE_ALIASES = {
    "siempre": "always",
    "always": "always",
    "todo": "always",
    "espontaneo": "spontaneous",
    "espontáneo": "spontaneous",
    "spontaneous": "spontaneous",
    "metiche": "spontaneous",
    "escucha": "listen",
    "listen": "listen",
    "pasivo": "listen",
    "off": "off",
    "apagado": "off",
}

MODE_LABELS_ES = {
    "always": "siempre (responde a todo)",
    "spontaneous": "espontáneo (elige cuándo meterse)",
    "listen": "escucha (solo memoriza y responde si lo llaman)",
    "off": "apagado (solo responde si lo mencionan/responden)",
}


def split_message(text: str, max_len: int = 2000) -> list[str]:
    """Divide textos largos en fragmentos <= max_len respetando párrafos y líneas."""
    cleaned = text.strip()
    if not cleaned:
        return ["..."]
    if len(cleaned) <= max_len:
        return [cleaned]

    chunks: list[str] = []
    remaining = cleaned
    while len(remaining) > max_len:
        window = remaining[:max_len]
        split_at = -1
        for sep in ("\n\n", "\n", " "):
            idx = window.rfind(sep)
            if idx >= max_len // 3:
                split_at = idx + len(sep)
                break
        if split_at == -1:
            split_at = max_len

        piece = remaining[:split_at].rstrip()
        if not piece:
            piece = remaining[:max_len]
            split_at = len(piece)
        chunks.append(piece)
        remaining = remaining[split_at:].lstrip()

    if remaining:
        chunks.append(remaining)
    return chunks


def clean_discord_content(
    message: discord.Message,
    bot_user: discord.ClientUser | None,
) -> str:
    """Limpia menciones del bot y traduce menciones de usuarios/canales/roles a texto legible."""
    content = message.content or ""

    if bot_user is not None:
        content = re.sub(rf"<@!?{bot_user.id}>", "", content)

    for user in message.mentions:
        if bot_user is not None and user.id == bot_user.id:
            continue
        content = re.sub(
            rf"<@!?{user.id}>",
            f"@{user.display_name}",
            content,
        )

    for channel in message.channel_mentions:
        content = content.replace(f"<#{channel.id}>", f"#{channel.name}")

    for role in message.role_mentions:
        content = content.replace(f"<@&{role.id}>", f"@{role.name}")

    content = re.sub(r"[ \t]{2,}", " ", content).strip()
    return content


def _is_filler_message(text: str) -> bool:
    stripped = text.strip()
    if len(stripped) < 10:
        return True
    return bool(_FILLER_ONLY_RE.match(stripped))


def _is_pure_noise_message(text: str) -> bool:
    stripped = (text or "").strip()
    if len(stripped) < 2:
        return True
    return bool(_PURE_NOISE_RE.match(stripped))


def _is_addressed_to_another_member(
    cleaned_content: str,
    guild: discord.Guild | None,
    author_id: int,
    bot_user_id: int | None,
    *,
    allow_bare_name_answer: bool = False,
) -> bool:
    """Detecta si el mensaje se dirige EN VOCATIVO a otro humano (no si solo habla DE él en 3ra persona)."""
    if guild is None:
        return False
    norm = _normalize_intent_text(cleaned_content)
    if not norm:
        return False

    explicit_call = False
    token = ""
    punct = ""
    next_word = ""
    m_exp = _LEADING_EXPLICIT_CALL_RE.match(norm)
    if m_exp:
        explicit_call = True
        token = m_exp.group(1).lower()
    else:
        m_voc = _LEADING_NAME_VOCATIVE_RE.match(norm)
        if not m_voc:
            return False
        token = m_voc.group(1).lower()
        punct = (m_voc.group(2) or "").strip()
        next_word = (m_voc.group(3) or "").lower()

    if not token or token in _COMMON_NON_NAME_WORDS or _ULTRON_WAKE_RE.search(token):
        return False

    other_name_tokens: set[str] = set()
    for member in guild.members:
        if member.bot or member.id == author_id or (bot_user_id is not None and member.id == bot_user_id):
            continue
        for candidate in (getattr(member, "display_name", ""), getattr(member, "name", "")):
            cand_norm = _normalize_intent_text(candidate)
            if not cand_norm:
                continue
            parts = [p for p in re.split(r"[\s_\-.]+", cand_norm) if p]
            for tok in (cand_norm, parts[0] if parts else ""):
                if len(tok) >= 3 and tok not in _COMMON_NON_NAME_WORDS:
                    other_name_tokens.add(tok)

    if token not in other_name_tokens:
        return False

    if explicit_call:
        return True
    if punct:
        # 'jarod, ven' o 'piero: pasa el link' -> vocativo directo; 'jarod?' solo si no responde a pregunta del bot
        if any(ch in punct for ch in (",", ":", ";")):
            return True
        if allow_bare_name_answer and len(norm.split()) == 1:
            return False
        return True
    if not next_word:
        # Mensaje de una sola palabra con nombre de otro miembro (ej. 'jarod')
        return not allow_bare_name_answer
    # Sin prefijo de llamada ni coma, solo es vocativo si sigue una pista clara de 2da persona/imperativo
    return next_word in _DIRECT_SECOND_PERSON_NEXT_WORDS


def _is_within_proactive_hours(hour: int, start_hour: int, end_hour: int) -> bool:
    if start_hour == end_hour:
        return True
    if start_hour < end_hour:
        return start_hour <= hour < end_hour
    return hour >= start_hour or hour < end_hour


def _normalize_intent_text(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", (text or "").lower())
    without_accents = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", without_accents).strip()


def is_silence_request_for_bot(
    cleaned_content: str,
    is_mentioned: bool,
    is_reply_to_bot: bool,
    has_other_mentions: bool,
    channel_speaking: bool,
) -> bool:
    """Detecta si piden a Ultron que se calle sin falsos positivos por 'shhh' o 'calla' entre humanos."""
    norm = _normalize_intent_text(cleaned_content)
    if not norm or _NEGATED_SILENCE_RE.search(norm) or _UNMUTE_PHRASE_RE.search(norm):
        return False
    if not _SILENCE_DIRECT_RE.search(norm):
        return False

    refs_bot = bool(_BOT_REF_RE.search(norm))
    if is_mentioned or is_reply_to_bot or refs_bot:
        return True
    if channel_speaking and not has_other_mentions and len(norm) <= 65:
        return bool(_SILENCE_UNAMBIGUOUS_RE.search(norm))
    return False


def is_unmute_request_for_bot(
    cleaned_content: str,
    is_mentioned: bool,
    is_reply_to_bot: bool,
) -> bool:
    """Detecta si le piden explícitamente a Ultron que vuelva a hablar."""
    norm = _normalize_intent_text(cleaned_content)
    if not norm:
        return False
    addressed = is_mentioned or is_reply_to_bot or bool(_BOT_REF_RE.search(norm))
    if not addressed:
        return False
    if _UNMUTE_PHRASE_RE.search(norm):
        return True
    if len(norm) <= 32:
        stripped, _ = _strip_ultron_vocatives(norm)
        stripped_norm = _normalize_intent_text(stripped)
        if stripped_norm and _UNMUTE_SHORT_CMD_RE.match(stripped_norm):
            return True
    return False


def has_ultron_wake_word(text: str) -> bool:
    """Detecta si mencionan a Ultron por su nombre o variaciones coloquiales sin @."""
    norm = _normalize_intent_text(text)
    if not norm:
        return False
    return bool(_ULTRON_WAKE_RE.search(norm))


def _strip_ultron_vocatives(text: str) -> tuple[str, bool]:
    """Quita vocativos iniciales/finales a Ultron y devuelve (texto_limpio, uso_cortesia)."""
    cleaned = (text or "").strip()
    cleaned = _LEADING_VOCATIVE_RE.sub("", cleaned, count=1).strip()
    before_polite = cleaned
    cleaned = _LEADING_POLITE_RE.sub("", cleaned, count=1).strip()
    had_polite = cleaned != before_polite
    cleaned = _TRAILING_VOCATIVE_RE.sub("", cleaned).strip()
    return cleaned, had_polite


def extract_image_gen_prompt(cleaned_content: str) -> str | None:
    """Detecta peticiones en lenguaje natural para generar una imagen sin ! ni @."""
    stripped, had_polite = _strip_ultron_vocatives(cleaned_content)
    if not stripped:
        return None
    match = _IMAGE_GEN_INTENT_RE.match(stripped)
    if not match and had_polite:
        match = _IMAGE_GEN_POLITE_INF_RE.match(stripped)
    if not match:
        return None
    prompt = match.group(1).strip().rstrip("?.!")
    return prompt if len(prompt) >= 3 else None


async def send_chunked_reply(
    message: discord.Message,
    text: str,
    reply_to_message: bool,
) -> discord.Message | None:
    """Envía respuestas divididas en fragmentos y devuelve el primer mensaje enviado."""
    chunks = split_message(text)
    first_sent: discord.Message | None = None
    for idx, chunk in enumerate(chunks):
        if idx == 0 and reply_to_message:
            sent = await message.reply(chunk, mention_author=False)
        else:
            sent = await message.channel.send(chunk)
        if first_sent is None:
            first_sent = sent
    return first_sent


async def send_chunked_channel(
    channel: discord.abc.Messageable,
    text: str,
) -> discord.Message | None:
    """Envía un texto dividido en fragmentos a un canal y devuelve el primer mensaje."""
    first_sent: discord.Message | None = None
    for chunk in split_message(text):
        sent = await channel.send(chunk)
        if first_sent is None:
            first_sent = sent
    return first_sent


async def send_chunked_ctx(ctx: commands.Context, text: str) -> None:
    """Envía salidas de comandos divididas si superan los 2000 caracteres."""
    for chunk in split_message(text):
        await ctx.send(chunk)


class UltronBot(commands.Bot):
    """Bot principal de Discord conectado a Ollama (chat + embeddings) y PostgreSQL."""

    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        intents.voice_states = True
        intents.presences = _env_flag("ENABLE_PRESENCE_INTENT", True)
        super().__init__(command_prefix="!", intents=intents, max_messages=250)

        self.vision_enabled = _env_flag("VISION_ENABLED", False)
        self.image_gen_enabled = _env_flag("IMAGE_GEN_ENABLED", False)
        self.voice_enabled = _env_flag("VOICE_ENABLED", True)
        self.reactions_enabled = _env_flag("REACTIONS_ENABLED", True)
        self.reaction_cooldown_seconds = max(
            10, int(os.getenv("REACTION_COOLDOWN_SECONDS", "35") or 35)
        )
        self.reaction_max_per_10min = max(
            1, int(os.getenv("REACTION_MAX_PER_10MIN", "8") or 8)
        )
        self.smart_followup_enabled = _env_flag("SMART_FOLLOWUP_ENABLED", True)
        self.smart_followup_window_seconds = max(
            30, int(os.getenv("SMART_FOLLOWUP_WINDOW_SECONDS", "180") or 180)
        )

        self.memory = MemoryService()
        self.web = WebService()
        self.kg = KnowledgeGraphService()
        self.autonomy = AutonomyService()
        self.llm = LLMService(
            memory_service=self.memory,
            web_service=self.web,
            knowledge_graph=self.kg,
            autonomy_service=self.autonomy,
        )

        self.vision: Any = None
        if self.vision_enabled:
            from vision_service import VisionService

            self.vision = VisionService()

        self.image_gen: Any = None
        if self.image_gen_enabled:
            from image_gen_service import ImageGenService

            self.image_gen = ImageGenService()

        self.evolution = EvolutionService(model=self.llm.model)
        self.presence = PresenceService()

        self.voice_cloning: Any = None
        self.voice_manager: Any = None
        if self.voice_enabled:
            from voice_cloning_service import VoiceCloningService
            from voice_service import VoiceManager

            self.voice_cloning = VoiceCloningService()
            self.voice_manager = VoiceManager(
                bot=self,
                voice_cloning=self.voice_cloning,
                presence=self.presence,
                llm=self.llm,
            )

        self._channel_followup: dict[int, dict[str, Any]] = {}
        self._last_replied_user_msg: dict[tuple[int, int], tuple[str, float]] = {}
        self._last_bot_reply_user_id: dict[int, int] = {}
        self._channel_reaction_times: dict[int, list[float]] = defaultdict(list)
        self.channel_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.background_tasks: set[asyncio.Task] = set()
        self._gaming_mode: bool = ollama_client.is_gaming_mode()
        self._gaming_mode_auto: bool = False
        self._gaming_memory_policy: str = ollama_client.get_gaming_memory_policy()
        self._last_gaming_fact_at: float = 0.0
        self._server_ingestion_active: bool = False
        self._kg_bootstrapped_guilds: set[int] = set()
        raw_host_uid = os.getenv("GAMING_HOST_USER_ID", "").strip()
        self.gaming_host_user_id: int | None = int(raw_host_uid) if raw_host_uid.isdigit() else None

    async def set_gaming_mode(
        self,
        enabled: bool,
        *,
        persist: bool = True,
        unload_now: bool = True,
        auto: bool | None = None,
        policy: str | None = None,
    ) -> dict[str, Any]:
        self._gaming_mode = bool(enabled)
        ollama_client.set_gaming_mode(bool(enabled))
        if auto is not None:
            self._gaming_mode_auto = bool(auto)
        if policy is not None:
            self._gaming_memory_policy = ollama_client.set_gaming_memory_policy(policy)
        if persist:
            saved = await asyncio.to_thread(
                database.set_gaming_mode_settings,
                enabled=bool(enabled),
                auto=auto,
                policy=policy,
            )
            self._gaming_mode = bool(saved.get("enabled", self._gaming_mode))
            self._gaming_mode_auto = bool(saved.get("auto", self._gaming_mode_auto))
            self._gaming_memory_policy = ollama_client.set_gaming_memory_policy(
                str(saved.get("policy") or self._gaming_memory_policy)
            )
        if enabled and unload_now:
            if (
                self.voice_cloning is not None
                and (self.voice_manager is None or not self.voice_manager.has_active_voice_connections())
            ):
                await self.voice_cloning.unload_xtts()
                await self.voice_cloning.unload_whisper()
            await ollama_client.unload_all_models(only_if_idle=True)
        return {
            "enabled": self._gaming_mode,
            "auto": self._gaming_mode_auto,
            "policy": self._gaming_memory_policy,
        }

    async def setup_hook(self) -> None:
        await asyncio.to_thread(database.init_pool)
        await asyncio.to_thread(database.ensure_autonomy_schema)
        synced_skills = await asyncio.to_thread(self.autonomy.sync_skills_from_db)
        dyn_tables = await asyncio.to_thread(database.list_dynamic_tables, None, limit=50)
        recovered = await asyncio.to_thread(database.recover_stale_ingestion_jobs)
        if recovered > 0:
            logger.info("Trabajos de ingesta interrumpidos recuperados al iniciar: %d", recovered)
        gaming_cfg = await asyncio.to_thread(database.get_gaming_mode_settings)
        await self.set_gaming_mode(
            bool(gaming_cfg.get("enabled", False)),
            persist=False,
            unload_now=False,
            auto=bool(gaming_cfg.get("auto", False)),
            policy=str(gaming_cfg.get("policy") or "throttle"),
        )
        if self.voice_enabled and self.voice_cloning is not None:
            await asyncio.to_thread(self.voice_cloning.cleanup_orphan_tmp_audio)
        if not self.proactive_loop.is_running():
            self.proactive_loop.start()
        if not self.evolution_loop.is_running():
            self.evolution_loop.start()
        if self.voice_enabled and self.voice_cloning is not None:
            if not self.voice_cleanup_loop.is_running():
                self.voice_cleanup_loop.start()
        logger.info(
            "Pool PostgreSQL listo. Chat: %s | Embeddings: %s | Visión: %s | Imagen: %s | Voz: %s | Web: %s | Auto-extensión: %s (%d tablas, %d skills) | Presencia: %s | Seguimiento: %s (%ds) | Modo Juego: %s (auto=%s, política=%s)",
            self.llm.model,
            self.memory.embed_model,
            self.vision.model if self.vision is not None else "OFF",
            self.image_gen.model_id if self.image_gen is not None else "OFF",
            self.voice_cloning.whisper_model_name if self.voice_cloning is not None else "OFF",
            "ON (auto-verificación + BD)" if (self.web.enabled and self.web.auto_verify_enabled) else ("ON" if self.web.enabled else "OFF"),
            "ON" if self.autonomy.enabled else "OFF",
            len(dyn_tables),
            synced_skills,
            "ON" if self.intents.presences else "OFF",
            "ON" if self.smart_followup_enabled else "OFF",
            self.smart_followup_window_seconds,
            "ON" if self._gaming_mode else "OFF",
            "ON" if self._gaming_mode_auto else "OFF",
            self._gaming_memory_policy,
        )

    async def close(self) -> None:
        if self.proactive_loop.is_running():
            self.proactive_loop.cancel()
        if self.evolution_loop.is_running():
            self.evolution_loop.cancel()
        if self.voice_cleanup_loop.is_running():
            self.voice_cleanup_loop.cancel()

        for task in list(self.background_tasks):
            if not task.done():
                task.cancel()
        if self.background_tasks:
            await asyncio.gather(*self.background_tasks, return_exceptions=True)

        if self.voice_manager is not None:
            await self.voice_manager.close_all()
        if self.voice_cloning is not None:
            await self.voice_cloning.unload_xtts()
            await self.voice_cloning.unload_whisper()
        await self.evolution.close()
        await self.llm.close()
        await self.memory.close()
        await close_ollama_session()
        await asyncio.to_thread(database.close_pool)
        await super().close()

    def _track_task(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self.background_tasks.add(task)
        task.add_done_callback(self.background_tasks.discard)
        return task

    def schedule_fact_extraction(
        self,
        discord_user_id: int,
        display_name: str,
        message_content: str,
        guild_id: int | None = None,
        guild_members: list[Any] | None = None,
        channel_id: int | None = None,
        source_message_id: int | None = None,
    ) -> None:
        gaming_now = ollama_client.is_gaming_mode()
        policy = ollama_client.get_gaming_memory_policy()
        if (
            (gaming_now and policy == "defer")
            or self._server_ingestion_active
            or self.memory.is_global_ingestion_busy()
            or (self.voice_manager is not None and self.voice_manager.has_active_voice_connections())
            or (self.image_gen is not None and self.image_gen.is_busy())
            or not self.llm.should_extract_facts_from_message(message_content)
        ):
            return
        if gaming_now and policy == "throttle":
            try:
                min_interval = max(5.0, float(os.getenv("GAMING_FACT_MIN_INTERVAL_SEC", "45") or 45))
            except ValueError:
                min_interval = 45.0
            now_m = time.monotonic()
            if (now_m - self._last_gaming_fact_at) < min_interval or ollama_client.is_ollama_busy():
                return
            self._last_gaming_fact_at = now_m
        self._track_task(
            self.llm.extract_and_save_facts(
                discord_user_id=discord_user_id,
                display_name=display_name,
                message_content=message_content,
                guild_id=guild_id,
                guild_members=guild_members,
                channel_id=channel_id,
                source_message_id=source_message_id,
            )
        )

    def schedule_incremental_consolidation(
        self,
        guild_id: int | None,
        channel_id: int,
        channel_name: str,
    ) -> None:
        gaming_now = ollama_client.is_gaming_mode()
        policy = ollama_client.get_gaming_memory_policy()
        if (
            (gaming_now and policy == "defer")
            or self._server_ingestion_active
            or self.memory.is_global_ingestion_busy()
            or self.memory.is_channel_busy(channel_id)
            or self.memory.is_background_consolidation_busy()
            or (self.voice_manager is not None and self.voice_manager.has_active_voice_connections())
            or (self.image_gen is not None and self.image_gen.is_busy())
        ):
            return

        async def _runner() -> None:
            g_now = ollama_client.is_gaming_mode()
            g_pol = ollama_client.get_gaming_memory_policy()
            if (
                (g_now and g_pol == "defer")
                or self._server_ingestion_active
                or self.memory.is_global_ingestion_busy()
                or self.memory.is_channel_busy(channel_id)
                or self.memory.is_background_consolidation_busy()
                or (self.voice_manager is not None and self.voice_manager.has_active_voice_connections())
                or (self.image_gen is not None and self.image_gen.is_busy())
            ):
                return
            if g_now and g_pol == "throttle":
                try:
                    min_pending = max(20, int(os.getenv("GAMING_CONSOLIDATION_MIN_PENDING", "60") or 60))
                except ValueError:
                    min_pending = 60
                try:
                    max_blk = max(1, int(os.getenv("GAMING_CONSOLIDATION_MAX_BLOCKS", "1") or 1))
                except ValueError:
                    max_blk = 1
            else:
                min_pending = 40
                max_blk = 3

            pending_count = await asyncio.to_thread(
                database.get_unconsolidated_message_count, channel_id
            )
            if pending_count >= min_pending:
                logger.info(
                    "Consolidación incremental automática en #%s (%d msgs pendientes, máx %d bloques, policy=%s)...",
                    channel_name,
                    pending_count,
                    max_blk,
                    g_pol if g_now else "normal",
                )
                await self.memory.consolidate_unprocessed_messages(
                    guild_id=guild_id,
                    channel_id=channel_id,
                    channel_name=channel_name,
                    min_messages=min(30, min_pending),
                    max_blocks=max_blk,
                    yield_to_global_ingestion=True,
                )

        self._track_task(_runner())

    def schedule_evolution_check(
        self,
        guild_id: int | None,
        channel_id: int,
    ) -> None:
        gaming_now = ollama_client.is_gaming_mode()
        policy = ollama_client.get_gaming_memory_policy()
        if (
            (gaming_now and policy == "defer")
            or self._server_ingestion_active
            or self.memory.is_global_ingestion_busy()
            or (self.voice_manager is not None and self.voice_manager.has_active_voice_connections())
            or (self.image_gen is not None and self.image_gen.is_busy())
        ):
            return

        async def _runner() -> None:
            g_now = ollama_client.is_gaming_mode()
            g_pol = ollama_client.get_gaming_memory_policy()
            if (
                (g_now and g_pol == "defer")
                or self._server_ingestion_active
                or self.memory.is_global_ingestion_busy()
                or (self.voice_manager is not None and self.voice_manager.has_active_voice_connections())
                or (self.image_gen is not None and self.image_gen.is_busy())
            ):
                return
            try:
                res = await self.evolution.reflect_and_evolve(
                    guild_id=guild_id,
                    channel_id=channel_id,
                    force=False,
                )
                if res.get("evolved"):
                    logger.info(
                        "Evolución automática completada -> v%s (prompt_updated=%s, mood=%s)",
                        res.get("version"),
                        res.get("prompt_updated"),
                        res.get("mood"),
                    )
                    max_u = 1 if (g_now and g_pol == "throttle") else 4
                    await self.evolution.refresh_user_profiles(max_users=max_u, guild_id=guild_id)
            except Exception as exc:
                logger.warning("Error en evolución automática: %s", exc)

        self._track_task(_runner())

    def set_image_gen_enabled(self, enabled: bool) -> bool:
        self.image_gen_enabled = bool(enabled)
        self.llm.default_image_gen_enabled = self.image_gen_enabled
        if self.image_gen_enabled and self.image_gen is None:
            from image_gen_service import ImageGenService

            self.image_gen = ImageGenService()
        return self.image_gen_enabled

    def _can_react_in_channel(self, channel_id: int) -> bool:
        now = time.monotonic()
        recent = [ts for ts in self._channel_reaction_times[channel_id] if (now - ts) <= 600.0]
        self._channel_reaction_times[channel_id] = recent
        if len(recent) >= self.reaction_max_per_10min:
            return False
        if recent and (now - recent[-1]) < self.reaction_cooldown_seconds:
            return False
        return True

    @staticmethod
    def _resolve_discord_reaction_emoji(
        emoji_spec: str,
        guild: discord.Guild | None,
    ) -> discord.Emoji | str | None:
        raw = (emoji_spec or "").strip()
        if not raw:
            return None
        # Emoji personalizado de Discord en formato :nombre: o <:nombre:id>
        m_custom = re.match(r"^(?:<a?:|:)([A-Za-z0-9_]{2,32})(?::\d+>|:)$", raw)
        if m_custom and guild is not None:
            target_low = m_custom.group(1).lower()
            for em in guild.emojis or ():
                if getattr(em, "available", True) and em.name.lower() == target_low:
                    return em
            return None
        # Emoji Unicode estándar (sin texto alfanumérico ASCII)
        if re.search(r"[A-Za-z0-9]", raw):
            return None
        tok = raw.split()[0]
        return tok if 1 <= len(tok) <= 6 else None

    def schedule_contextual_reaction(
        self,
        *,
        message: discord.Message,
        cleaned_content: str,
        has_media: bool = False,
        addressed_directly: bool = False,
    ) -> None:
        """Evalúa selectivamente en segundo plano si un mensaje amerita 1 reacción emoji contextual."""
        if not self.reactions_enabled:
            return
        gaming_now = ollama_client.is_gaming_mode()
        policy = ollama_client.get_gaming_memory_policy()
        if (
            (gaming_now and policy == "defer")
            or self._server_ingestion_active
            or self.memory.is_global_ingestion_busy()
            or (self.image_gen is not None and self.image_gen.is_busy())
        ):
            return

        channel_id = message.channel.id
        if not self._can_react_in_channel(channel_id):
            return

        txt = (cleaned_content or "").strip()
        if not has_media:
            if len(txt) < 5 or _REACTION_SKIP_RE.match(txt) or re.fullmatch(r"https?://\S+", txt):
                return

        # Filtro rápido de selectividad (nunca evalúa mensajes planos/neutros para evitar spam y carga)
        high_signal = bool(
            has_media
            or _REACTION_HIGH_SIGNAL_RE.search(txt)
            or (len(txt) >= 10 and sum(1 for c in txt if c.isupper()) >= max(6, int(len(txt) * 0.55)))
        )
        if high_signal:
            pass_prob = 0.60 if not addressed_directly else 0.45
        elif addressed_directly and len(txt) >= 16:
            pass_prob = 0.28
        elif len(txt) >= 28 and ("!" in txt or "?" in txt):
            pass_prob = 0.18
        else:
            return

        if random.random() > pass_prob:
            return

        async def _runner() -> None:
            if not self.reactions_enabled or not self._can_react_in_channel(channel_id):
                return
            try:
                recent_msgs = await asyncio.to_thread(database.get_recent_messages, channel_id, 5)
                prior_msgs = [
                    m for m in recent_msgs if m.get("discord_message_id") != message.id
                ][-4:]
                custom_names: list[str] = []
                if message.guild is not None:
                    avail = [e for e in (message.guild.emojis or ()) if getattr(e, "available", True)]
                    if avail:
                        sample_em = random.sample(avail, min(12, len(avail)))
                        custom_names = [f":{e.name}:" for e in sample_em]
                decision = await self.llm.choose_contextual_reaction(
                    author_name=message.author.display_name,
                    message_content=txt or "[Imagen/Media adjunta]",
                    recent_messages=prior_msgs,
                    custom_emojis=custom_names,
                    has_media=has_media,
                )
                if not decision.get("react") or not decision.get("emoji"):
                    return
                if not self._can_react_in_channel(channel_id):
                    return
                resolved = self._resolve_discord_reaction_emoji(
                    str(decision["emoji"]), message.guild
                )
                if resolved is None:
                    return
                await message.add_reaction(resolved)
                self._channel_reaction_times[channel_id].append(time.monotonic())
                logger.info(
                    "[Reacción contextual #%s] %s -> %s (%s)",
                    getattr(message.channel, "name", channel_id),
                    message.author.display_name,
                    resolved,
                    decision.get("reason", ""),
                )
            except (discord.HTTPException, discord.Forbidden):
                return
            except Exception as exc:
                logger.debug("Error en reacción contextual: %s", exc)

        self._track_task(_runner())

    def record_bot_turn(
        self,
        channel_id: int,
        target_user_id: int | None,
        bot_text: str,
    ) -> None:
        now = datetime.now()
        entry = self._channel_followup.get(channel_id)
        if not entry:
            entry = {
                "last_bot_at": now,
                "last_bot_text": bot_text or "",
                "bot_asked_question": "?" in (bot_text or ""),
                "interlocutors": {},
                "non_bot_streak": 0,
            }
            self._channel_followup[channel_id] = entry
        else:
            entry["last_bot_at"] = now
            entry["last_bot_text"] = bot_text or ""
            entry["bot_asked_question"] = "?" in (bot_text or "")
            entry["non_bot_streak"] = 0

        if target_user_id is not None:
            interlocutors: dict[int, datetime] = entry["interlocutors"]
            cutoff = now - timedelta(seconds=self.smart_followup_window_seconds * 2)
            for uid, seen_at in list(interlocutors.items()):
                if seen_at < cutoff:
                    interlocutors.pop(uid, None)
            interlocutors[target_user_id] = now

    def record_non_bot_human_turn(
        self,
        channel_id: int,
        author_id: int,
        switched_to_human: bool = False,
    ) -> None:
        entry = self._channel_followup.get(channel_id)
        if not entry:
            return
        if switched_to_human:
            entry["non_bot_streak"] = int(entry.get("non_bot_streak") or 0) + 2
        else:
            entry["non_bot_streak"] = int(entry.get("non_bot_streak") or 0) + 1
        if entry["non_bot_streak"] >= 3:
            self._channel_followup.pop(channel_id, None)

    def clear_channel_followup(self, channel_id: int) -> None:
        self._channel_followup.pop(channel_id, None)

    def get_followup_state(
        self,
        channel_id: int,
        author_id: int,
    ) -> dict[str, Any] | None:
        if not self.smart_followup_enabled:
            return None
        entry = self._channel_followup.get(channel_id)
        if not entry:
            return None
        last_bot_at = entry.get("last_bot_at")
        if not isinstance(last_bot_at, datetime):
            self._channel_followup.pop(channel_id, None)
            return None
        elapsed = (datetime.now() - last_bot_at).total_seconds()
        if elapsed < 0 or elapsed > self.smart_followup_window_seconds:
            self._channel_followup.pop(channel_id, None)
            return None
        interlocutors: dict[int, datetime] = entry.get("interlocutors") or {}
        same_user_at = interlocutors.get(author_id)
        same_user = bool(
            isinstance(same_user_at, datetime)
            and (datetime.now() - same_user_at).total_seconds() <= self.smart_followup_window_seconds
        )
        return {
            "seconds_since_bot": elapsed,
            "same_user": same_user,
            "bot_asked_question": bool(entry.get("bot_asked_question")),
            "last_bot_text": str(entry.get("last_bot_text") or ""),
            "non_bot_streak": int(entry.get("non_bot_streak") or 0),
        }

    async def _get_reply_target_kind(self, message: discord.Message) -> str:
        if self.user is None or message.reference is None:
            return "none"

        resolved = message.reference.resolved
        if isinstance(resolved, discord.Message):
            return "bot" if resolved.author.id == self.user.id else "human"

        if message.reference.message_id is None:
            return "none"

        try:
            ref_msg = await message.channel.fetch_message(message.reference.message_id)
            return "bot" if ref_msg.author.id == self.user.id else "human"
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return "none"

    async def _is_reply_to_me(self, message: discord.Message) -> bool:
        return (await self._get_reply_target_kind(message)) == "bot"

    @tasks.loop(minutes=5)
    async def proactive_loop(self) -> None:
        if (
            self.user is None
            or (ollama_client.is_gaming_mode() and ollama_client.get_gaming_memory_policy() != "normal")
            or self._server_ingestion_active
            or self.memory.is_global_ingestion_busy()
            or (self.voice_manager is not None and self.voice_manager.has_active_voice_connections())
            or (self.image_gen is not None and self.image_gen.is_busy())
        ):
            return

        start_h, end_h = await asyncio.to_thread(database.get_proactive_hours)
        now = datetime.now()
        if not _is_within_proactive_hours(now.hour, start_h, end_h):
            return

        proactive_channels = await asyncio.to_thread(database.get_proactive_channels)
        for cfg in proactive_channels:
            ch_id = int(cfg["channel_id"])
            if self.channel_locks[ch_id].locked() or self.memory.is_channel_busy(ch_id):
                continue

            silence_mins = int(cfg.get("proactive_silence_minutes") or 60)
            silence_delta = timedelta(minutes=silence_mins)

            last_proactive_at = cfg.get("last_proactive_at")
            if isinstance(last_proactive_at, datetime) and (now - last_proactive_at) < silence_delta:
                continue

            last_db_msg = await asyncio.to_thread(database.get_last_message_in_channel, ch_id)
            if not last_db_msg or last_db_msg.get("role") == "assistant":
                continue

            last_msg_dt = last_db_msg.get("created_at")
            if isinstance(last_msg_dt, datetime) and (now - last_msg_dt) < silence_delta:
                continue

            channel = self.get_channel(ch_id)
            if channel is None:
                try:
                    channel = await self.fetch_channel(ch_id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    continue

            if not isinstance(channel, discord.TextChannel):
                continue
            if channel.guild and channel.guild.me:
                perms = channel.permissions_for(channel.guild.me)
                if not (perms.view_channel and perms.send_messages and perms.read_message_history):
                    continue

            try:
                live_last: discord.Message | None = None
                async for item in channel.history(limit=1):
                    live_last = item
                if live_last is None or live_last.author.id == self.user.id:
                    continue
                live_dt = live_last.created_at.astimezone().replace(tzinfo=None)
                if (datetime.now() - live_dt) < silence_delta:
                    continue
            except (discord.Forbidden, discord.HTTPException):
                continue

            guild_id = channel.guild.id if channel.guild else None
            try:
                async with self.channel_locks[ch_id]:
                    async with channel.typing():
                        text = await self.llm.generate_proactive_message(
                            channel_id=ch_id,
                            guild_id=guild_id,
                            channel_name=channel.name,
                            bot_user_id=self.user.id,
                            allowed_channel_ids=[ch_id],
                        )
                        if not (text or "").strip():
                            continue
                        sent_msg = await send_chunked_channel(channel, text)
                        await asyncio.to_thread(
                            database.save_message,
                            guild_id,
                            ch_id,
                            self.user.id,
                            self.user.display_name,
                            "assistant",
                            text,
                            sent_msg.id if sent_msg else None,
                        )
                        await asyncio.to_thread(
                            database.touch_channel_bot_activity, ch_id, True
                        )
                        self.record_bot_turn(ch_id, None, text)
                        logger.info("Mensaje proactivo enviado en #%s (%s)", channel.name, ch_id)
            except Exception:
                logger.exception("Error enviando mensaje proactivo en canal %s", ch_id)

    @proactive_loop.before_loop
    async def before_proactive_loop(self) -> None:
        await self.wait_until_ready()

    @tasks.loop(minutes=25)
    async def evolution_loop(self) -> None:
        gaming_now = ollama_client.is_gaming_mode()
        policy = ollama_client.get_gaming_memory_policy()
        if (
            (gaming_now and policy == "defer")
            or self._server_ingestion_active
            or self.memory.is_global_ingestion_busy()
            or (self.voice_manager is not None and self.voice_manager.has_active_voice_connections())
            or (self.image_gen is not None and self.image_gen.is_busy())
        ):
            return
        try:
            evo_cfg = await asyncio.to_thread(database.get_evolution_settings)
            if not evo_cfg.get("enabled"):
                return
            for g in list(self.guilds):
                g_now = ollama_client.is_gaming_mode()
                g_pol = ollama_client.get_gaming_memory_policy()
                if (
                    (g_now and g_pol == "defer")
                    or self._server_ingestion_active
                    or self.memory.is_global_ingestion_busy()
                ):
                    break
                res = await self.evolution.reflect_and_evolve(guild_id=g.id, force=False)
                if res.get("evolved"):
                    logger.info(
                        "Evolución periódica completada en %s -> v%s (mood=%s)",
                        g.name,
                        res.get("version"),
                        res.get("mood"),
                    )
                max_u = 1 if (g_now and g_pol == "throttle") else 4
                await self.evolution.refresh_user_profiles(max_users=max_u, guild_id=g.id)
                if self.autonomy.enabled and not (g_now and g_pol == "defer"):
                    auto_res = await self.autonomy.autonomous_self_review(guild_id=g.id, force=False)
                    if auto_res.get("ok") and auto_res.get("action") in ("create_table", "add_column", "create_skill"):
                        logger.info(
                            "Auto-extensión autónoma en %s -> acción=%s (%s)",
                            g.name,
                            auto_res.get("action"),
                            auto_res.get("reflection") or "",
                        )
        except Exception as exc:
            logger.warning("Error en evolution_loop: %s", exc)

    @evolution_loop.before_loop
    async def before_evolution_loop(self) -> None:
        await self.wait_until_ready()

    @tasks.loop(minutes=2)
    async def voice_cleanup_loop(self) -> None:
        if self.voice_cloning is not None:
            await self.voice_cloning.unload_xtts_if_idle()
            await self.voice_cloning.unload_whisper_if_idle()

    @voice_cleanup_loop.before_loop
    async def before_voice_cleanup_loop(self) -> None:
        await self.wait_until_ready()


bot = UltronBot()


def _resolve_member_in_guild(
    guild: discord.Guild | None,
    query_name: str | None,
    mentions: list[discord.Member | discord.User] | None = None,
) -> discord.Member | None:
    if guild is None:
        return None
    for m in mentions or []:
        if not getattr(m, "bot", False) and (bot.user is None or m.id != bot.user.id):
            member = guild.get_member(m.id)
            if member is not None:
                return member

    target = intent_router.normalize_text(query_name or "").lstrip("@")
    if not target:
        return None

    humans = [m for m in guild.members if not m.bot]
    for m in humans:
        if target in (
            intent_router.normalize_text(m.display_name),
            intent_router.normalize_text(m.name),
        ):
            return m
    for m in humans:
        dn = intent_router.normalize_text(m.display_name)
        un = intent_router.normalize_text(m.name)
        if target in dn or target in un:
            return m
    return None


def _resolve_voice_channel_for_request(
    guild: discord.Guild | None,
    author: discord.Member | discord.User | None,
    channel_query: str | None = None,
) -> discord.VoiceChannel | discord.StageChannel | None:
    if guild is None:
        return None
    all_vcs: list[discord.VoiceChannel | discord.StageChannel] = list(
        getattr(guild, "voice_channels", []) or []
    ) + list(getattr(guild, "stage_channels", []) or [])
    if not all_vcs:
        return None

    if channel_query:
        q_norm = intent_router.normalize_text(channel_query)
        for vc in all_vcs:
            if intent_router.normalize_text(vc.name) == q_norm:
                return vc
        for vc in all_vcs:
            if q_norm in intent_router.normalize_text(vc.name):
                return vc

    if isinstance(author, discord.Member) and author.voice and author.voice.channel:
        return author.voice.channel

    for vc in all_vcs:
        if any(not m.bot for m in vc.members):
            return vc
    return all_vcs[0]


def get_author_allowed_channel_ids(
    guild: discord.Guild | None,
    author: discord.Member | discord.User | None,
) -> list[int] | None:
    """Devuelve los IDs de canales/hilos/foros/voz visibles para el usuario en el servidor."""
    if guild is None or not isinstance(author, discord.Member):
        return None
    ids: list[int] = []
    candidates = (
        list(getattr(guild, "text_channels", []) or [])
        + list(getattr(guild, "forums", []) or [])
        + list(getattr(guild, "threads", []) or [])
        + list(getattr(guild, "voice_channels", []) or [])
        + list(getattr(guild, "stage_channels", []) or [])
    )
    for ch in candidates:
        try:
            perms = ch.permissions_for(author)
            if getattr(perms, "view_channel", False) and getattr(
                perms, "read_message_history", True
            ):
                ids.append(ch.id)
        except Exception:
            continue
    return sorted(set(ids))


async def get_effective_channel_settings(channel: Any) -> dict[str, Any] | None:
    """Obtiene configuración del canal o hereda la del canal/foro padre en hilos."""
    cfg = await asyncio.to_thread(database.get_channel_settings, channel.id)
    if cfg is None and isinstance(channel, discord.Thread) and getattr(channel, "parent_id", None):
        cfg = await asyncio.to_thread(database.get_channel_settings, int(channel.parent_id))
    return cfg


def _has_admin_or_host_permission(
    author: discord.Member | discord.User | None,
    *,
    allow_gaming_host: bool = False,
) -> bool:
    if author is None:
        return False
    if allow_gaming_host and bot.gaming_host_user_id and author.id == bot.gaming_host_user_id:
        return True
    if isinstance(author, discord.Member):
        perms = author.guild_permissions
        return bool(perms.manage_guild or perms.administrator)
    return False


async def _run_learn_channel_core(
    target_channel: discord.abc.Messageable,
    reply_channel: discord.abc.Messageable,
    limite: int | None = None,
) -> None:
    status_msg = await reply_channel.send(
        f"Iniciando lectura incremental de <#{target_channel.id}>... "
        "(Solo reviso mensajes nuevos; nunca borro lo guardado. Puedes decir `ultron deten el aprendizaje`)."
    )

    async def report_progress(text: str) -> None:
        try:
            await status_msg.edit(content=text[:1950])
        except discord.HTTPException:
            pass

    try:
        res = await bot.memory.ingest_channel_and_threads(
            target_channel,
            limit=limite,
            progress_callback=report_progress,
            bot_user_id=bot.user.id if bot.user else None,
        )
        if res.get("up_to_date"):
            await status_msg.edit(
                content=f"<#{target_channel.id}> ya está al día (no había mensajes nuevos ni pendientes)."
            )
            return
        if res.get("cancelled"):
            prefix = "Aprendizaje detenido limpiamente en"
        elif res.get("resumed"):
            prefix = "Reanudado desde el último punto y completado en"
        else:
            prefix = "Listo, ya absorbí y ordené"
        threads_line = (
            f"\n- Hilos procesados (`threads`): `{res.get('threads_processed', 0)}`"
            if res.get("threads_processed")
            else ""
        )
        summary_msg = (
            f"{prefix} <#{target_channel.id}>:\n"
            f"- Mensajes nuevos revisados en Discord: `{res['messages_fetched']}` (`{res['messages_inserted']}` nuevos en BD)\n"
            f"- Episodios creados: `{res['episodes_created']}`\n"
            f"- Datos de usuarios guardados: `{res['facts_added']}`\n"
            f"- Lore / chistes internos guardados: `{res['lore_added']}`"
            f"{threads_line}"
        )
        await status_msg.edit(content=summary_msg[:1950])
    except RuntimeError as exc:
        await status_msg.edit(content=str(exc))
    except discord.Forbidden:
        await status_msg.edit(
            content="No tengo permiso para leer el historial de este canal (`Read Message History`)."
        )
    except Exception:
        logger.exception("Fallo en aprendizaje de canal %s", target_channel.id)
        await status_msg.edit(
            content="Ocurrió un error leyendo o consolidando el historial de este canal."
        )


async def _run_learn_server_core(
    guild: discord.Guild,
    reply_channel: discord.abc.Messageable,
    limite_por_canal: int | None = None,
) -> None:
    if bot._server_ingestion_active or bot.memory.is_global_ingestion_busy():
        await reply_channel.send(
            "Ya hay un aprendizaje histórico en curso. Espera a que termine o usa `ultron deten el aprendizaje`."
        )
        return

    me = guild.me
    raw_channels = list(getattr(guild, "text_channels", []) or []) + list(
        getattr(guild, "forums", []) or []
    )
    channels = [
        ch
        for ch in raw_channels
        if me is None
        or (
            ch.permissions_for(me).view_channel
            and ch.permissions_for(me).read_message_history
        )
    ]
    if not channels:
        await reply_channel.send("No encontré canales ni foros con permiso para leer historial.")
        return

    bot.memory.clear_cancel()
    status_msg = await reply_channel.send(
        f"Voy a leer y consolidar de forma incremental **{len(channels)}** canales/foros (incluidos sus hilos) de **{guild.name}**..."
    )

    total_fetched = 0
    total_inserted = 0
    total_episodes = 0
    total_facts = 0
    total_lore = 0
    total_threads = 0
    up_to_date_channels = 0
    failed_channels: list[str] = []

    bot._server_ingestion_active = True
    try:
        for idx, ch in enumerate(channels, start=1):
            if bot.memory.is_cancel_requested():
                break
            try:
                await status_msg.edit(
                    content=f"Revisando/retomando canal {idx}/{len(channels)}: <#{ch.id}>..."
                )
            except discord.HTTPException:
                pass
            try:
                res = await bot.memory.ingest_channel_and_threads(
                    ch,
                    limit=limite_por_canal,
                    progress_callback=None,
                    reset_cancel=False,
                    bot_user_id=bot.user.id if bot.user else None,
                )
                if res.get("up_to_date"):
                    up_to_date_channels += 1
                total_fetched += res["messages_fetched"]
                total_inserted += res["messages_inserted"]
                total_episodes += res["episodes_created"]
                total_facts += res["facts_added"]
                total_lore += res["lore_added"]
                total_threads += int(res.get("threads_processed") or 0)
                if res.get("cancelled"):
                    break
            except Exception as exc:
                logger.warning("Error ingiriendo canal #%s: %s", ch.name, exc)
                failed_channels.append(f"#{ch.name}")
    finally:
        bot._server_ingestion_active = False

    header = (
        f"Aprendizaje de **{guild.name}** detenido limpiamente (progreso guardado)"
        if bot.memory.is_cancel_requested()
        else f"Aprendizaje incremental de **{guild.name}** completado ({len(channels)} canales/foros)"
    )
    final_lines = [
        f"{header}:",
        f"- Canales ya al día (omitidos al instante): `{up_to_date_channels}`",
        f"- Hilos procesados (`threads`): `{total_threads}`",
        f"- Mensajes nuevos revisados: `{total_fetched}` (`{total_inserted}` nuevos en BD)",
        f"- Episodios creados: `{total_episodes}`",
        f"- Datos personales (`user_facts`): `{total_facts}`",
        f"- Lore del servidor (`server_lore`): `{total_lore}`",
    ]
    if failed_channels:
        final_lines.append(f"- Con error/omitidos: {', '.join(failed_channels)}")
    await send_chunked_channel(reply_channel, "\n".join(final_lines))


async def _apply_listen_server(guild: discord.Guild, enable_listen: bool) -> int:
    me = guild.me
    raw_channels = list(getattr(guild, "text_channels", []) or []) + list(
        getattr(guild, "forums", []) or []
    )
    channels = [
        ch
        for ch in raw_channels
        if me is None
        or (
            ch.permissions_for(me).view_channel
            and ch.permissions_for(me).read_message_history
        )
    ]
    changed = 0
    for ch in channels:
        cfg = await asyncio.to_thread(database.get_channel_settings, ch.id)
        if enable_listen:
            if not cfg or not cfg.get("enabled") or cfg.get("mode") == "off":
                await asyncio.to_thread(database.set_channel_mode, ch.id, "listen", True)
                changed += 1
        else:
            if cfg and cfg.get("mode") == "listen":
                await asyncio.to_thread(database.set_channel_mode, ch.id, "off", False)
                changed += 1
    return changed


async def _build_resumen_text(channel_id: int) -> str:
    profile = await asyncio.to_thread(database.get_channel_profile, channel_id)
    episodes = await asyncio.to_thread(database.get_channel_episodes, channel_id, 5, True)
    if not profile:
        return (
            f"Todavía no hay perfil consolidado para <#{channel_id}>. "
            "Dime `ultron aprende este canal` para que lea y ordene el historial."
        )
    lines = [
        f"**Resumen panorámico de <#{channel_id}>** (`{profile['total_messages_analyzed']}` msgs analizados):",
        profile["overall_summary"],
        "",
        f"**Temas principales:** {profile.get('main_topics') or 'N/A'}",
        f"**Chistes/dinámicas frecuentes:** {profile.get('running_jokes') or 'N/A'}",
    ]
    if episodes:
        lines.append("\n**Últimos episodios ordenados:**")
        for ep in episodes:
            dt = ep.get("end_time") or ep.get("start_time")
            dt_str = dt.strftime("%Y-%m-%d") if isinstance(dt, datetime) else "sin fecha"
            lines.append(f"- `[{dt_str}]` **{ep['topic']}**: {ep['summary']}")
    return "\n".join(lines)


async def _build_estado_text(channel_id: int, guild_id: int | None) -> str:
    cfg = await asyncio.to_thread(database.get_channel_settings, channel_id)
    stats = await asyncio.to_thread(database.get_channel_stats, channel_id, guild_id)
    profile = await asyncio.to_thread(database.get_channel_profile, channel_id)
    start_h, end_h = await asyncio.to_thread(database.get_proactive_hours)
    metrics = ollama_client.get_ollama_metrics()
    if not bot.voice_enabled or bot.voice_cloning is None:
        voice_label = "OFF (modo ligero solo texto)"
    else:
        active_voice_uid = await asyncio.to_thread(database.get_active_voice_profile_user_id)
        active_prof = (
            await asyncio.to_thread(database.get_voice_profile, active_voice_uid)
            if active_voice_uid
            else None
        )
        voice_label = active_prof["display_name"] if active_prof else f"Ultron normal ({bot.voice_cloning.default_voice})"
    voice_mode = await asyncio.to_thread(database.get_voice_reply_mode)

    if cfg:
        mode_lbl = MODE_LABELS_ES.get(cfg["mode"], cfg["mode"])
        pct = int(round(float(cfg["spontaneous_chance"]) * 100))
        proact = "ON" if cfg["proactive_enabled"] else "OFF"
        cfg_block = (
            f"- Canal activo: `{cfg['enabled']}` | Modo: **{mode_lbl}**\n"
            f"- Espontáneo: `{pct}%` | mín `{cfg['min_messages_between']}` msgs | cooldown `{cfg['min_seconds_between']}s`\n"
            f"- Proactivo: **{proact}** (silencio `{cfg['proactive_silence_minutes']} min`, horario `{start_h:02d}:00–{end_h:02d}:00`)"
        )
    else:
        cfg_block = (
            f"- Canal no registrado en `active_channels` (solo menciones/replies)\n"
            f"- Horario proactivo global: `{start_h:02d}:00–{end_h:02d}:00`"
        )

    profile_status = (
        f"Sí (analizados `{profile['total_messages_analyzed']}` msgs)"
        if profile
        else "No consolidado todavía (di `ultron aprende este canal`)"
    )
    dyn_tables = await asyncio.to_thread(database.list_dynamic_tables, guild_id, limit=50)
    dyn_skills = await asyncio.to_thread(database.list_ultron_skills, guild_id, only_active=True, limit=50)
    return (
        f"**Estado de Ultron en <#{channel_id}>**\n"
        f"{cfg_block}\n\n"
        f"**Separación de Procesos, Modelos y Rendimiento:**\n"
        f"- Proceso 1 (Captura PostgreSQL + Presencia + Voz + Seguimiento): `SIEMPRE ON`\n"
        f"- Proceso 2 (BGE-M3 + RAG + Memoria): `{bot.memory.embed_model}` (ctx `{metrics.get('embed_num_ctx')}`, política Modo Juego: `{bot._gaming_memory_policy}`, activos: `{metrics.get('active_embed', 0)}`)\n"
        f"- Proceso 3 (Inferencia Qwen): `{bot.llm.model}` (ctx `{metrics.get('chat_num_ctx')}`, activos: `{metrics.get('active_chat', 0)}`, máx conc: `{metrics.get('max_concurrency', 1)}`)\n"
        f"- Modo Juego: `{'ON' if bot._gaming_mode else 'OFF'}` (auto: `{'ON' if bot._gaming_mode_auto else 'OFF'}`) | Cola interactiva/helper/bg: `{metrics.get('queued_interactive', 0)}`/`{metrics.get('queued_helper', 0)}`/`{metrics.get('queued_background', 0)}`\n"
        f"- Mensajes guardados aquí: `{stats['channel_messages']}` (pendientes: `{stats['unconsolidated_messages']}`)\n"
        f"- Episodios (`memory_episodes`): `{stats['channel_episodes']}` | Perfil: {profile_status}\n"
        f"- Datos (`user_facts`): `{stats['total_user_facts']}` | Lore (`server_lore`): `{stats['guild_lore_count']}`\n"
        f"- Red de conocimientos (`kg_nodes`/`kg_edges`/`alias`): `{stats['kg_nodes_count']}` / `{stats['kg_edges_count']}` / `{stats['user_aliases_count']}`\n"
        f"- Auto-extensión propia: `{'ON' if bot.autonomy.enabled else 'OFF'}` | Tablas `ultron_ext_*`: `{len(dyn_tables)}` | Habilidades activas: `{len(dyn_skills)}`\n"
        f"- Conocimiento web (`web_knowledge`): `{stats['web_knowledge_count']}` | Auto-búsqueda: `{'ON' if (bot.web.enabled and bot.web.auto_verify_enabled) else 'OFF'}`\n"
        f"- Ejemplos (`training_examples`): `{stats['training_examples_count']}` | Perfiles: `{stats['user_profiles_count']}`\n"
        f"- Personalidad v`{stats['personality_version']}` (ánimo: _{stats['current_mood']}_, pensamientos: `{stats['thoughts_count']}`)\n"
        f"- Visión: `{'ON (' + bot.vision.model + ')' if bot.vision is not None else 'OFF'}` | "
        f"Imagen: `{'ON (' + bot.image_gen.model_id + ')' if (bot.image_gen_enabled and bot.image_gen is not None) else 'OFF'}` | "
        f"Voz: **{voice_label}** (`{voice_mode}`)\n"
        f"- Reacciones contextuales: `{'ON (cooldown ' + str(bot.reaction_cooldown_seconds) + 's)' if bot.reactions_enabled else 'OFF'}` | "
        f"Seguimiento inteligente: `{'ON (' + str(bot.smart_followup_window_seconds) + 's)' if bot.smart_followup_enabled else 'OFF'}` | "
        f"Presence Intent: `{'ON' if bot.intents.presences else 'OFF'}`"
    )


async def _build_dynamic_extensions_text(guild_id: int | None) -> str:
    tables = await asyncio.to_thread(database.list_dynamic_tables, guild_id, limit=30)
    skills = await asyncio.to_thread(database.list_ultron_skills, guild_id, only_active=False, limit=30)
    lines = ["**Extensiones creadas por Ultron (sandbox seguro):**"]
    if tables:
        lines.append("\n**Tablas propias (`ultron_ext_*`):**")
        for t in tables:
            cols = ", ".join(
                f"{c.get('name')}:{c.get('type')}"
                for c in (t.get("columns_json") or [])
                if isinstance(c, dict)
            )
            lines.append(
                f"- `{t['table_name']}` ({t['row_count']} filas) — {t['purpose']} | cols: `{cols}`"
            )
    else:
        lines.append("\n- Tablas propias (`ultron_ext_*`): ninguna creada todavía.")

    if skills:
        lines.append("\n**Habilidades propias (`dynamic_skills/`):**")
        for s in skills:
            trigs = ", ".join(f"`{p}`" for p in (s.get("trigger_patterns") or [])[:4])
            err_note = f" | último error: `{s['last_error'][:80]}`" if s.get("last_error") else ""
            lines.append(
                f"- `{s['name']}` (`{s['status']}`, v{s['version']}, usos: `{s['run_count']}`, errs: `{s['error_count']}`) — {s['description']} | triggers: {trigs}{err_note}"
            )
    else:
        lines.append("- Habilidades propias (`dynamic_skills/`): ninguna creada todavía.")
    return "\n".join(lines)


async def _build_evolucion_text() -> str:
    evo = await asyncio.to_thread(database.get_evolution_settings)
    thoughts = await asyncio.to_thread(database.get_recent_thoughts, 4)
    history = await asyncio.to_thread(database.get_personality_history, 3)

    lines = [
        f"**Mente y Evolución de Ultron (v{evo['version']})**",
        f"- Auto-evolución: `{'ON' if evo['enabled'] else 'OFF'}` (cada `{evo['interval']}` mensajes humanos)",
        f"- Estado de ánimo actual: **{evo['mood']}**",
        f"- Jerga absorbida del server: `{evo['slang'] or 'ninguna todavía'}`",
    ]
    if thoughts:
        lines.append("\n**Últimos pensamientos propios:**")
        for t in thoughts:
            dt = t.get("created_at")
            dt_str = dt.strftime("%Y-%m-%d %H:%M") if isinstance(dt, datetime) else ""
            lines.append(f"- `[{dt_str}]` {t['content']}")
    if history:
        lines.append("\n**Cambios recientes en `bot_config`:**")
        for h in history:
            lines.append(f"- **v{h['version']}** _({h['source']})_: {h['reflection']}")
    return "\n".join(lines)


async def _build_web_knowledge_text(guild_id: int | None, query: str = "") -> str:
    clean_q = (query or "").strip()
    if clean_q:
        items = await bot.memory.retrieve_web_knowledge(
            guild_id, clean_q, top_k=6, min_score=0.22
        )
        if not items:
            return f"No tengo conocimiento web guardado todavía sobre `{clean_q}`."
        lines = [f"**Conocimiento web guardado para:** `{clean_q}`"]
        for item in items:
            dt = item.get("updated_at")
            dt_str = dt.strftime("%Y-%m-%d") if isinstance(dt, datetime) else "web"
            srcs = item.get("source_urls") or []
            src_hint = f" — [fuente]({srcs[0]})" if srcs else ""
            lines.append(
                f"- `#{item['id']}` `[{dt_str}]` (score `{item['score']:.2f}`, enriquecido `{item['times_enriched']}x`) "
                f"**{item['topic']}**: {item['summary']}{src_hint}"
            )
            if item.get("key_facts"):
                lines.append(f"  _Claves_: {item['key_facts']}")
        return "\n".join(lines)

    items = await asyncio.to_thread(database.list_web_knowledge, guild_id, 12)
    if not items:
        return (
            "Todavía no he guardado investigaciones web en PostgreSQL. "
            "Pregúntame algo o dime `ultron busca ...` para empezar a llenar esa base."
        )
    lines = ["**Conocimiento web aprendido en PostgreSQL:**"]
    for item in items:
        dt = item.get("updated_at")
        dt_str = dt.strftime("%Y-%m-%d") if isinstance(dt, datetime) else "web"
        lines.append(
            f"- `#{item['id']}` `[{dt_str}]` `{item['category']}` (`{item['times_enriched']}x`) "
            f"**{item['topic']}** — {item['summary'][:240]}"
        )
    return "\n".join(lines)


async def handle_natural_intent(
    intent_data: dict[str, Any],
    *,
    guild: discord.Guild | None,
    text_channel: discord.abc.Messageable | None,
    author: discord.Member | discord.User,
    mentions: list[discord.Member | discord.User] | None = None,
    from_voice: bool = False,
    addressed_directly: bool = True,
    raw_text: str = "",
    allowed_channel_ids: list[int] | None = None,
    out_reply: list[str] | None = None,
) -> bool:
    """Ejecuta intenciones naturales (voz, clonación, juegos/estados, memoria y admin) sin `!`."""
    kind = intent_data.get("intent")
    mentions = mentions or []
    if allowed_channel_ids is None and guild is not None:
        allowed_channel_ids = get_author_allowed_channel_ids(guild, author)

    async def _reply(text: str, *, speak_in_voice: bool = False) -> None:
        if out_reply is not None and text:
            out_reply.append(text)
        if text_channel is not None:
            await send_chunked_channel(text_channel, text)
        if (
            (from_voice or speak_in_voice)
            and guild is not None
            and bot.voice_enabled
            and bot.voice_manager is not None
        ):
            if bot.voice_manager.get_active_voice_channel_id(guild.id) is not None:
                await bot.voice_manager.speak(guild.id, text)

    if kind in _VOICE_INTENTS and (
        not bot.voice_enabled or bot.voice_manager is None or bot.voice_cloning is None
    ):
        if addressed_directly and (
            kind not in ("voice_join", "voice_leave")
            or _EXPLICIT_VOICE_HINT_RE.search(raw_text or "")
        ):
            await _reply(
                "El módulo de voz está deshabilitado por ahora (modo ligero). "
                "Puedes reactivarlo en `.env` con `VOICE_ENABLED=true`."
            )
            return True
        return False

    if (
        kind in ("voice_join", "voice_leave")
        and not from_voice
        and not addressed_directly
        and not _EXPLICIT_VOICE_HINT_RE.search(raw_text or "")
    ):
        return False

    if kind == "voice_join":
        if guild is None:
            await _reply("Solo puedo entrar a canales de voz dentro de un servidor.")
            return True
        vc_target = _resolve_voice_channel_for_request(
            guild, author, intent_data.get("channel_query")
        )
        if vc_target is None:
            await _reply("No encontré ningún canal de voz disponible en este servidor.")
            return True
        try:
            await bot.voice_manager.join_channel(vc_target, bound_text_channel=text_channel)
            msg = f"Ya me conecté al canal de voz **{vc_target.name}**. Te escucho y estoy pendiente de quién habla, quién está callado y quién transmite."
            await _reply(msg, speak_in_voice=True)
        except Exception as exc:
            logger.exception("Error conectando a voz %s", vc_target.id)
            await _reply(f"No pude conectarme a **{vc_target.name}**: {exc}")
        return True

    if kind == "voice_leave":
        if guild is None:
            return True
        if bot.voice_manager.get_active_voice_channel_id(guild.id) is not None:
            await bot.voice_manager.speak(guild.id, "Listo, nos vemos luego.")
        left = await bot.voice_manager.leave_guild(guild.id)
        msg = "Me salí del canal de voz." if left else "No estaba conectado en ningún canal de voz."
        if text_channel is not None:
            await send_chunked_channel(text_channel, msg)
        return True

    if kind == "voice_status":
        report = await bot.presence.build_voice_status_report(
            guild,
            allowed_channel_ids=(
                set(allowed_channel_ids) if allowed_channel_ids is not None else None
            ),
        )
        await _reply(report, speak_in_voice=from_voice)
        return True

    if kind == "voice_mode":
        mode_val = await asyncio.to_thread(
            database.set_voice_reply_mode, str(intent_data.get("mode") or "wake")
        )
        labels = {
            "wake": "cuando me llamen (`Ultron ...`) o si solo hay una persona en llamada",
            "always": "a todo lo que digan en llamada",
            "listen": "solo escuchar y transcribir en BD sin hablar",
        }
        await _reply(f"Modo en llamada cambiado a **{mode_val}**: ahora voy a responder {labels[mode_val]}.", speak_in_voice=from_voice)
        return True

    if kind == "voice_train_start":
        if guild is None:
            await _reply("El entrenamiento de voz funciona dentro de un servidor con canal de voz.")
            return True
        target_member: discord.Member | None = None
        if intent_data.get("target_self"):
            target_member = guild.get_member(author.id)
        else:
            t_query = intent_data.get("target_query")
            target_member = _resolve_member_in_guild(guild, t_query, mentions)
            if target_member is None and not t_query and not mentions:
                await _reply(
                    "Claro, ¿quieres que entrene **tu** voz (dime `ultron entrena mi voz`) "
                    "o la de alguien más (dime `ultron entrena la voz de @persona`)?",
                    speak_in_voice=from_voice,
                )
                return True
        if target_member is None:
            await _reply(
                f"No encontré a `{intent_data.get('target_query') or 'esa persona'}` en el servidor. Menciónala o escribe su apodo exacto.",
                speak_in_voice=from_voice,
            )
            return True
        vc_target = _resolve_voice_channel_for_request(guild, target_member, None)
        msg = await bot.voice_manager.request_voice_training(
            guild=guild,
            voice_channel=vc_target,
            text_channel=text_channel,
            requester=guild.get_member(author.id) or author,  # type: ignore[arg-type]
            target_member=target_member,
        )
        if text_channel is not None and msg:
            await send_chunked_channel(text_channel, msg)
        return True

    if kind == "voice_train_confirm":
        if guild is None:
            return False
        member = guild.get_member(author.id)
        if member is None:
            return False
        msg = await bot.voice_manager.confirm_voice_training(guild, member)
        if text_channel is not None:
            await send_chunked_channel(text_channel, msg)
        return True

    if kind == "voice_train_cancel":
        if guild is None:
            return True
        msg = await bot.voice_manager.cancel_voice_training(
            guild.id,
            requester_id=author.id,
            is_admin=_has_admin_or_host_permission(author),
            notify=True,
        )
        if text_channel is not None:
            await send_chunked_channel(text_channel, msg)
        return True

    if kind == "voice_use_profile":
        guild_id = guild.id if guild else None
        prof = None
        if intent_data.get("target_self"):
            prof = await asyncio.to_thread(database.get_voice_profile, author.id)
        else:
            target_member = _resolve_member_in_guild(
                guild, intent_data.get("target_query"), mentions
            )
            if target_member is not None:
                prof = await asyncio.to_thread(database.get_voice_profile, target_member.id)
            elif intent_data.get("target_query"):
                prof = await asyncio.to_thread(
                    database.get_voice_profile_by_name, guild_id, intent_data["target_query"]
                )
        if not prof:
            name_lbl = intent_data.get("target_query") or author.display_name
            await _reply(
                f"Todavía no tengo entrenada la voz de **{name_lbl}**. "
                f"Para estudiarla en llamada, di `ultron entrena mi voz` o `ultron entrena la voz de @{name_lbl}`.",
                speak_in_voice=from_voice,
            )
            return True
        await asyncio.to_thread(
            database.set_active_voice_profile_user_id, int(prof["discord_user_id"])
        )
        await _reply(
            f"Listo, desde ahora voy a hablar imitando la voz de **{prof['display_name']}**.",
            speak_in_voice=True,
        )
        return True

    if kind == "voice_use_default":
        await asyncio.to_thread(database.set_active_voice_profile_user_id, None)
        await _reply(
            f"Listo, volví a mi voz original ({bot.voice_cloning.default_voice}).",
            speak_in_voice=True,
        )
        return True

    if kind == "voice_list":
        guild_id = guild.id if guild else None
        profiles = await asyncio.to_thread(database.list_voice_profiles, guild_id)
        active_uid = await asyncio.to_thread(database.get_active_voice_profile_user_id)
        if not profiles:
            await _reply(
                "Todavía no he entrenado ninguna voz del servidor. Entra a llamada y dime `ultron entrena mi voz`.",
                speak_in_voice=from_voice,
            )
            return True
        lines = ["**Voces clonadas aprendidas:**"]
        for p in profiles:
            active_tag = " *(ACTIVA)*" if active_uid == int(p["discord_user_id"]) else ""
            lines.append(
                f"- **{p['display_name']}** (`{len(p['sample_paths'])}` muestras, {p['total_audio_seconds']:.1f} s){active_tag}"
            )
        await _reply("\n".join(lines), speak_in_voice=from_voice)
        return True

    if kind == "voice_delete_self":
        deleted = await asyncio.to_thread(database.delete_voice_profile, author.id)
        bot.voice_cloning.delete_user_voice_files(author.id)
        if not deleted:
            await _reply("No tenía ningún perfil de voz guardado con tu usuario.")
        else:
            await _reply(f"Listo **{author.display_name}**, borré todas tus muestras y tu perfil de voz de la base de datos.")
        return True

    if kind == "activity_status":
        if guild is not None and not bot.intents.presences:
            await _reply(
                "Tengo el código listo para leer juegos y estados, pero falta activar **Presence Intent** en Discord Developer Portal (`Bot -> Privileged Gateway Intents`). Mientras no esté activo, Discord no me envía lo que juegan.",
                speak_in_voice=from_voice,
            )
            return True
        target_member = _resolve_member_in_guild(
            guild, intent_data.get("target_query"), mentions
        )
        report = await bot.presence.build_activity_report(guild, target_member=target_member)
        await _reply(report, speak_in_voice=from_voice)
        return True

    if kind == "learn_channel":
        if text_channel is None:
            return True
        if bot.memory.is_global_ingestion_busy() or bot._server_ingestion_active:
            await _reply("Ya hay un aprendizaje histórico en curso. Di `ultron deten el aprendizaje` si quieres detenerlo primero.")
            return True
        bot._track_task(_run_learn_channel_core(text_channel, text_channel))
        return True

    if kind == "learn_server":
        if guild is None or text_channel is None:
            return True
        if not _has_admin_or_host_permission(author):
            await _reply("Necesitas permiso de administrar servidor (`Manage Server`) para iniciar el aprendizaje completo del servidor.")
            return True
        if bot._server_ingestion_active or bot.memory.is_global_ingestion_busy():
            await _reply("Ya hay un aprendizaje histórico en curso. Di `ultron deten el aprendizaje` si quieres detenerlo primero.")
            return True
        bot._track_task(_run_learn_server_core(guild, text_channel))
        return True

    if kind == "stop_learning":
        if not (bot.memory.is_global_ingestion_busy() or bot._server_ingestion_active):
            await _reply("No hay ningún aprendizaje histórico corriendo ahora mismo.")
            return True
        bot.memory.request_cancel()
        await _reply("Deteniendo el aprendizaje apenas termine el bloque actual (todo lo ya procesado queda guardado en PostgreSQL).")
        return True

    if kind == "listen_server_on":
        if guild is None:
            return True
        if not _has_admin_or_host_permission(author):
            await _reply("Necesitas permiso de administrar servidor (`Manage Server`) para cambiar el modo escucha en todo el servidor.")
            return True
        changed = await _apply_listen_server(guild, True)
        await _reply(f"Modo **escucha** activado en `{changed}` canales adicionales de **{guild.name}** (sin tocar los que ya hablaban).")
        return True

    if kind == "listen_server_off":
        if guild is None:
            return True
        if not _has_admin_or_host_permission(author):
            await _reply("Necesitas permiso de administrar servidor (`Manage Server`) para cambiar el modo escucha en todo el servidor.")
            return True
        changed = await _apply_listen_server(guild, False)
        await _reply(f"Modo **escucha** apagado en `{changed}` canales.")
        return True

    if kind == "gaming_mode_on":
        if not _has_admin_or_host_permission(author, allow_gaming_host=True):
            await _reply("Solo un administrador o el host configurado puede cambiar el Modo Juego.")
            return True
        state = await bot.set_gaming_mode(True, persist=True, unload_now=True)
        await _reply(
            f"**Modo Juego ACTIVADO** (política Proceso 2: `{state['policy']}`, auto: `{'ON' if state['auto'] else 'OFF'}`). "
            "La captura en PostgreSQL, voz, presencia y seguimiento siguen activos; BGE-M3 y Qwen usan menor ctx/keep_alive y prioridad reducida en segundo plano.",
            speak_in_voice=from_voice,
        )
        return True

    if kind == "gaming_mode_off":
        if not _has_admin_or_host_permission(author, allow_gaming_host=True):
            await _reply("Solo un administrador o el host configurado puede cambiar el Modo Juego.")
            return True
        state = await bot.set_gaming_mode(False, persist=True, unload_now=False)
        await _reply(
            f"**Modo Juego desactivado** (política `{state['policy']}`, auto: `{'ON' if state['auto'] else 'OFF'}`). "
            "Se restablecen ventanas y cadencias normales para BGE-M3 y Qwen.",
            speak_in_voice=from_voice,
        )
        return True

    if kind == "gaming_mode_status":
        metrics = ollama_client.get_ollama_metrics()
        await _reply(
            f"Modo Juego: **{'ON' if bot._gaming_mode else 'OFF'}** "
            f"(política memoria: `{bot._gaming_memory_policy}`, auto: `{'ON' if bot._gaming_mode_auto else 'OFF'}`) | "
            f"Activos chat/embed: `{metrics.get('active_chat', 0)}`/`{metrics.get('active_embed', 0)}` | "
            f"cola interactiva/helper/bg: `{metrics.get('queued_interactive', 0)}`/`{metrics.get('queued_helper', 0)}`/`{metrics.get('queued_background', 0)}`.",
            speak_in_voice=from_voice,
        )
        return True

    if kind == "autonomous_off":
        if text_channel is None or not hasattr(text_channel, "id"):
            return True
        await asyncio.to_thread(database.set_channel_mode, text_channel.id, "listen", True)
        await asyncio.to_thread(database.set_channel_proactive, text_channel.id, False, None)
        bot.clear_channel_followup(text_channel.id)
        await _reply(
            f"Modo autónomo **desactivado** en <#{text_channel.id}>. Sigo memorizando en modo `escucha`."
        )
        return True

    if kind == "autonomous_on":
        if text_channel is None or not hasattr(text_channel, "id"):
            return True
        cfg = await asyncio.to_thread(database.set_autonomous_mode, text_channel.id, True)
        pct = int(round(float(cfg["spontaneous_chance"]) * 100))
        await _reply(
            f"Modo **autónomo ACTIVADO** en <#{text_channel.id}> (`{pct}%` espontáneo y proactivo tras `{cfg['proactive_silence_minutes']} min`)."
        )
        return True

    if kind == "remember_fact":
        guild_id = guild.id if guild else None
        g_members = list(guild.members) if guild else None
        fact = str(intent_data.get("fact") or "").strip()
        target_member = _resolve_member_in_guild(guild, None, mentions)
        target_uid: int | None = None
        target_name = author.display_name

        if target_member is not None:
            target_uid = int(target_member.id)
            target_name = target_member.display_name
            await asyncio.to_thread(
                database.upsert_user, target_uid, target_member.name, target_name
            )
        else:
            ent = await asyncio.to_thread(
                bot.kg.resolve_entities_in_text, guild_id, fact, g_members
            )
            matched_uids = ent.get("user_ids") or []
            if len(matched_uids) == 1:
                target_uid = int(matched_uids[0])
                m_obj = guild.get_member(target_uid) if guild else None
                if m_obj is not None:
                    target_name = m_obj.display_name
                    await asyncio.to_thread(
                        database.upsert_user, target_uid, m_obj.name, target_name
                    )
                else:
                    names = ent.get("matched_names") or []
                    target_name = names[0] if names else str(target_uid)
            else:
                target_uid = int(author.id)
                await asyncio.to_thread(
                    database.upsert_user, target_uid, author.name, author.display_name
                )

        fact_id = await asyncio.to_thread(
            database.add_user_fact,
            target_uid,
            fact,
            "manual",
            guild_id=guild_id,
            channel_id=(text_channel.id if text_channel and hasattr(text_channel, "id") else None),
            status="confirmed",
            asserted_by_user_id=author.id,
        )
        await asyncio.to_thread(
            database.upsert_kg_edge,
            guild_id,
            target_name,
            "dato_confirmado",
            fact[:120],
            source_type="person",
            target_type="concept",
            source_user_id=target_uid,
            evidence=fact[:240],
            confidence=0.98,
            source="manual",
        )
        bot.kg.invalidate_cache(guild_id)
        if fact_id is None:
            await _reply(f"Ya tenía anotado esto y lo reafirmé para **{target_name}**: _{fact}_")
        else:
            await _reply(f"Anotado para **{target_name}** (recuerdo `#{fact_id}` y en mi red): _{fact}_")
        return True

    if kind == "link_same_person":
        guild_id = guild.id if guild else None
        g_members = list(guild.members) if guild else None
        name_a = str(intent_data.get("name_a") or "").strip()
        name_b = str(intent_data.get("name_b") or "").strip()
        res_a = (
            await asyncio.to_thread(bot.kg.resolve_single_user, guild_id, name_a, g_members)
            if name_a
            else None
        )
        res_b = (
            await asyncio.to_thread(bot.kg.resolve_single_user, guild_id, name_b, g_members)
            if name_b
            else None
        )
        if res_a is not None and res_b is None and name_b:
            t_uid = int(res_a["discord_user_id"])
            t_name = str(res_a.get("display_name") or res_a.get("username") or name_a)
            await asyncio.to_thread(database.upsert_kg_node, guild_id, t_name, "person", t_uid, None, [name_b])
            await asyncio.to_thread(database.add_user_alias, guild_id, t_uid, name_b, "real_name", "manual", 0.98)
            bot.kg.invalidate_cache(guild_id)
            await _reply(f"Listo: enlazado **{name_b}** como la misma persona que **{t_name}** en identidades.")
            return True
        if res_b is not None and res_a is None and name_a:
            t_uid = int(res_b["discord_user_id"])
            t_name = str(res_b.get("display_name") or res_b.get("username") or name_b)
            await asyncio.to_thread(database.upsert_kg_node, guild_id, t_name, "person", t_uid, None, [name_a])
            await asyncio.to_thread(database.add_user_alias, guild_id, t_uid, name_a, "real_name", "manual", 0.98)
            bot.kg.invalidate_cache(guild_id)
            await _reply(f"Listo: enlazado **{name_a}** como la misma persona que **{t_name}** en identidades.")
            return True
        if res_a is not None and res_b is not None:
            uid_a = int(res_a["discord_user_id"])
            uid_b = int(res_b["discord_user_id"])
            disp_a = str(res_a.get("display_name") or name_a)
            disp_b = str(res_b.get("display_name") or name_b)
            if uid_a == uid_b:
                await _reply(f"Ya tenía registrado que **{name_a}** y **{name_b}** son la misma persona (**{disp_a}**).")
            else:
                await asyncio.to_thread(
                    database.upsert_kg_edge,
                    guild_id,
                    disp_a,
                    "misma_persona_que",
                    disp_b,
                    source_type="person",
                    target_type="person",
                    source_user_id=uid_a,
                    target_user_id=uid_b,
                    evidence=f"{name_a} y {name_b} son la misma persona",
                    confidence=0.98,
                    source="manual",
                )
                bot.kg.invalidate_cache(guild_id)
                await _reply(f"Listo: enlacé las cuentas **{disp_a}** y **{disp_b}** como la misma persona en mi red.")
            return True
        await _reply(f"No encontré ni a `{name_a}` ni a `{name_b}` entre los miembros del servidor para enlazarlos.")
        return True

    if kind == "link_identity":
        guild_id = guild.id if guild else None
        g_members = list(guild.members) if guild else None
        alias_val = str(intent_data.get("alias") or "").strip()
        alias_type = str(intent_data.get("alias_type") or "nickname")
        target_uid: int | None = None
        target_name = author.display_name

        if intent_data.get("target_self"):
            target_uid = int(author.id)
            await asyncio.to_thread(
                database.upsert_user, target_uid, author.name, author.display_name
            )
        else:
            t_member = _resolve_member_in_guild(
                guild, intent_data.get("target_query"), mentions
            )
            if t_member is not None:
                target_uid = int(t_member.id)
                target_name = t_member.display_name
                await asyncio.to_thread(
                    database.upsert_user, target_uid, t_member.name, target_name
                )
            elif intent_data.get("target_query"):
                resolved_u = await asyncio.to_thread(
                    bot.kg.resolve_single_user,
                    guild_id,
                    str(intent_data["target_query"]),
                    g_members,
                )
                if resolved_u is not None:
                    target_uid = int(resolved_u["discord_user_id"])
                    target_name = str(
                        resolved_u.get("display_name") or resolved_u.get("username") or target_uid
                    )

        if target_uid is None or not alias_val:
            await _reply("No encontré exactamente a qué usuario del servidor te refieres para enlazar ese apodo.")
            return True

        await asyncio.to_thread(
            database.upsert_kg_node, guild_id, target_name, "person", target_uid, None, None
        )
        await asyncio.to_thread(
            database.add_user_alias, guild_id, target_uid, alias_val, alias_type, "manual"
        )
        bot.kg.invalidate_cache(guild_id)
        await _reply(f"Listo: ahora sé que **{alias_val}** es **{target_name}** (guardado en identidades).")
        return True

    if kind == "who_is":
        guild_id = guild.id if guild else None
        g_members = list(guild.members) if guild else None
        t_query = str(intent_data.get("target_query") or "").strip()
        if not t_query:
            return False
        resolved_u = await asyncio.to_thread(
            bot.kg.resolve_single_user, guild_id, t_query, g_members
        )
        ent = (
            await asyncio.to_thread(
                bot.kg.resolve_entities_in_text, guild_id, t_query, g_members
            )
            if resolved_u is None
            else {"user_ids": [int(resolved_u["discord_user_id"])], "node_ids": []}
        )
        if not resolved_u and not (ent.get("user_ids") or ent.get("node_ids")):
            # No es miembro ni nodo del servidor: deja que el LLM + búsqueda web responda
            return False
        dossier = await asyncio.to_thread(
            bot.kg.format_entity_dossier,
            guild_id,
            t_query,
            g_members,
            allowed_channel_ids,
        )
        await _reply(dossier, speak_in_voice=from_voice)
        return True

    if kind == "kg_overview":
        guild_id = guild.id if guild else None
        g_members = list(guild.members) if guild else None
        overview = await asyncio.to_thread(
            bot.kg.format_entity_dossier,
            guild_id,
            "",
            g_members,
            allowed_channel_ids,
        )
        await _reply(overview, speak_in_voice=from_voice)
        return True

    if kind == "teach_example":
        inp = str(intent_data.get("input_text") or "").strip()
        out = str(intent_data.get("ideal_response") or "").strip()
        ch_id = text_channel.id if text_channel and hasattr(text_channel, "id") else None
        guild_id = guild.id if guild else None
        await asyncio.to_thread(
            database.upsert_user, author.id, author.name, author.display_name
        )
        emb, dim = await bot.memory.get_embedding(f"{inp}\n{out}")
        ex_id = await asyncio.to_thread(
            database.add_training_example,
            guild_id,
            ch_id,
            author.id,
            author.display_name,
            inp,
            out,
            "user_taught",
            emb,
            dim,
        )
        if ex_id is None:
            await _reply("Ya tenía aprendido un ejemplo casi igual a ese.")
        else:
            await _reply(f"Aprendido de **{author.display_name}** (`#{ex_id}`): ante _{inp}_ responderé estilo _{out}_.")
        return True

    if kind == "channel_summary":
        if text_channel is None or not hasattr(text_channel, "id"):
            return True
        summary_txt = await _build_resumen_text(text_channel.id)
        await _reply(summary_txt)
        return True

    if kind == "bot_thoughts":
        evo_txt = await _build_evolucion_text()
        await _reply(evo_txt, speak_in_voice=from_voice)
        return True

    if kind == "bot_status":
        if text_channel is None or not hasattr(text_channel, "id"):
            return True
        st_txt = await _build_estado_text(text_channel.id, guild.id if guild else None)
        await _reply(st_txt)
        return True

    if kind == "web_knowledge_list":
        wk_txt = await _build_web_knowledge_text(guild.id if guild else None)
        await _reply(wk_txt, speak_in_voice=from_voice)
        return True

    if kind == "self_list_extensions":
        ext_txt = await _build_dynamic_extensions_text(guild.id if guild else None)
        await _reply(ext_txt, speak_in_voice=from_voice)
        return True

    if kind == "self_create_table":
        guild_id = guild.id if guild else None
        need = str(intent_data.get("need") or "").strip()
        res = await bot.autonomy.propose_and_build_table(
            guild_id, need, created_by=f"user:{author.display_name}", interactive=True
        )
        if res.get("ok"):
            tbl = res["table"]
            cols = ", ".join(
                f"`{c.get('name')}` ({c.get('type')})"
                for c in (tbl.get("columns_json") or [])
                if isinstance(c, dict)
            )
            await _reply(
                f"Listo, creé la tabla `{tbl['table_name']}` en mi PostgreSQL.\n"
                f"- Propósito: {tbl['purpose']}\n"
                f"- Columnas: {cols}\n"
                "Ya queda integrada a mi memoria dinámica.",
                speak_in_voice=from_voice,
            )
        else:
            await _reply(f"No pude armar esa tabla: {res.get('error')}", speak_in_voice=from_voice)
        return True

    if kind == "self_create_skill":
        guild_id = guild.id if guild else None
        goal = str(intent_data.get("goal") or "").strip()
        res = await bot.autonomy.propose_and_build_skill(
            guild_id, goal, created_by=f"user:{author.display_name}", interactive=True
        )
        if res.get("ok"):
            sk = res["skill"]
            trigs = ", ".join(f"`{p}`" for p in (sk.get("trigger_patterns") or []))
            extra_tbl = f"\n- Tabla propia creada: `{res['table']['table_name']}`" if res.get("table") else ""
            await _reply(
                f"Listo, programé, validé en sandbox y activé mi habilidad `{sk['name']}` (v{sk['version']}).\n"
                f"- Qué hace: {sk['description']}\n"
                f"- Se activa con: {trigs}{extra_tbl}",
                speak_in_voice=from_voice,
            )
        else:
            await _reply(f"No pude validar esa habilidad en la sandbox: {res.get('error')}", speak_in_voice=from_voice)
        return True

    if kind == "self_auto_upgrade":
        guild_id = guild.id if guild else None
        res = await bot.autonomy.autonomous_self_review(guild_id, force=True)
        act = res.get("action")
        refl = res.get("reflection") or ""
        if act == "create_table" and res.get("ok"):
            tbl = res["table"]
            await _reply(
                f"{refl}\n\nCreé por mi cuenta la tabla `{tbl['table_name']}` — {tbl['purpose']}.",
                speak_in_voice=from_voice,
            )
        elif act == "add_column" and res.get("ok"):
            tbl = res["table"]
            await _reply(
                f"{refl}\n\nAmplié mi tabla `{tbl['table_name']}` con una nueva columna.",
                speak_in_voice=from_voice,
            )
        elif act == "create_skill" and res.get("ok"):
            sk = res["skill"]
            await _reply(
                f"{refl}\n\nMe creé y activé la habilidad `{sk['name']}`: {sk['description']}.",
                speak_in_voice=from_voice,
            )
        elif act == "none":
            await _reply(
                refl or "Revisé el chat y lo que ya tengo armado; por ahora no veo nada urgente que falte crear.",
                speak_in_voice=from_voice,
            )
        else:
            await _reply(
                f"Intenté automejorarme ({act}) pero la sandbox lo frenó: {res.get('error') or res.get('reason')}",
                speak_in_voice=from_voice,
            )
        return True

    if kind == "self_toggle_skill":
        sk_name = str(intent_data.get("skill_name") or "").strip()
        enable_flag = bool(intent_data.get("enable"))
        new_st = "active" if enable_flag else "disabled"
        try:
            changed = await asyncio.to_thread(database.set_ultron_skill_status, sk_name, new_st)
        except ValueError as exc:
            await _reply(str(exc), speak_in_voice=from_voice)
            return True
        bot.autonomy.invalidate_cache(guild.id if guild else None)
        if changed:
            await _reply(
                f"Habilidad `{sk_name}` {'reactivada' if enable_flag else 'desactivada'}.",
                speak_in_voice=from_voice,
            )
        else:
            await _reply(f"No tengo ninguna habilidad llamada `{sk_name}`.", speak_in_voice=from_voice)
        return True

    if kind == "toggle_reactions":
        bot.reactions_enabled = bool(intent_data.get("enable"))
        state_lbl = "activadas (selectivas según el contexto)" if bot.reactions_enabled else "desactivadas"
        await _reply(f"Listo: reacciones contextuales **{state_lbl}**.", speak_in_voice=from_voice)
        return True

    if kind == "toggle_image_gen":
        en_img = bot.set_image_gen_enabled(bool(intent_data.get("enable")))
        if en_img and bot.image_gen is not None:
            await _reply(
                f"Listo: generación de imágenes **ACTIVADA** (`{bot.image_gen.model_id}`). "
                "Ya puedes pedirme `ultron dibuja ...` o `!imagina ...`.",
                speak_in_voice=from_voice,
            )
        else:
            await _reply("Listo: generación de imágenes **desactivada**.", speak_in_voice=from_voice)
        return True

    return False


async def _handle_voice_intent_dispatch(
    guild: discord.Guild,
    member: discord.Member,
    text_channel: discord.abc.Messageable | None,
    intent_data: dict[str, Any],
) -> bool:
    return await handle_natural_intent(
        intent_data,
        guild=guild,
        text_channel=text_channel,
        author=member,
        mentions=[],
        from_voice=True,
    )


if bot.voice_manager is not None:
    bot.voice_manager.intent_callback = _handle_voice_intent_dispatch


async def _bootstrap_guild_kg_bg(guild_id: int, guild_name: str) -> None:
    try:
        boot_stats = await asyncio.to_thread(bot.kg.bootstrap_from_existing_db, guild_id)
        seeded_edges = await asyncio.to_thread(
            bot.kg.seed_edges_from_existing_memory, guild_id, 80
        )
        logger.info(
            "Red de conocimientos inicializada en %s: %d nodos persona, %d alias nuevos, %d aristas semilla.",
            guild_name,
            boot_stats.get("nodes", 0),
            boot_stats.get("aliases", 0),
            seeded_edges,
        )
    except Exception:
        logger.exception("Error inicializando red de conocimientos en %s", guild_name)


@bot.event
async def on_ready() -> None:
    if bot.user is not None:
        logger.info("Ultron conectado como %s (ID: %s)", bot.user, bot.user.id)
    for guild in bot.guilds:
        try:
            await bot.presence.sync_guild_on_ready(guild)
        except Exception:
            logger.exception("Error sincronizando presencia/voz inicial en %s", guild.name)
        if guild.id not in bot._kg_bootstrapped_guilds:
            bot._kg_bootstrapped_guilds.add(guild.id)
            bot._track_task(_bootstrap_guild_kg_bg(guild.id, guild.name))
        if bot._gaming_mode_auto and bot.gaming_host_user_id:
            playing = bot.presence.is_member_playing_game(guild, bot.gaming_host_user_id)
            desired = bool(playing)
            if desired != bot._gaming_mode:
                await bot.set_gaming_mode(desired, persist=True, unload_now=desired)
                logger.info(
                    "Modo Juego auto sincronizado al iniciar -> %s (host jugando=%s)",
                    "ON" if desired else "OFF",
                    playing,
                )


@bot.event
async def on_presence_update(before: discord.Member, after: discord.Member) -> None:
    await bot.presence.on_presence_update(before, after)
    if bot._gaming_mode_auto and bot.gaming_host_user_id and after.id == bot.gaming_host_user_id:
        was_playing = any(
            getattr(act, "type", None) == discord.ActivityType.playing and getattr(act, "name", None)
            for act in (getattr(before, "activities", ()) or ())
        )
        now_game = None
        for act in getattr(after, "activities", ()) or ():
            if getattr(act, "type", None) == discord.ActivityType.playing:
                nm = str(getattr(act, "name", "") or "").strip()
                if nm:
                    now_game = nm
                    break
        now_playing = bool(now_game)
        if now_playing != was_playing or now_playing != bot._gaming_mode:
            await bot.set_gaming_mode(now_playing, persist=True, unload_now=now_playing)
            logger.info(
                "Modo Juego automático %s (%s)",
                "ACTIVADO" if now_playing else "DESACTIVADO",
                now_game or "sin juego activo",
            )


@bot.event
async def on_message_edit(before: discord.Message, after: discord.Message) -> None:
    if getattr(after.author, "bot", False) or bot.user is None:
        return
    if before.content == after.content:
        return
    new_content = clean_discord_content(after, bot.user)
    if not new_content:
        labels: list[str] = []
        for att in (after.attachments or []):
            if getattr(att, "filename", None):
                labels.append(f"[Adjunto: {att.filename}]")
        for emb in (after.embeds or []):
            parts = [p for p in (getattr(emb, "title", None), getattr(emb, "description", None)) if p]
            if parts:
                labels.append(f"[Embed: {' - '.join(parts)[:180]}]")
        new_content = " ".join(labels).strip()
    if not new_content:
        return
    edited_dt = (
        after.edited_at.astimezone().replace(tzinfo=None)
        if getattr(after, "edited_at", None)
        else datetime.now()
    )
    await asyncio.to_thread(
        database.update_message_content,
        after.id,
        new_content,
        edited_dt,
    )


@bot.event
async def on_voice_state_update(
    member: discord.Member,
    before: discord.VoiceState,
    after: discord.VoiceState,
) -> None:
    await bot.presence.on_voice_state_update(member, before, after)


async def _should_reply_spontaneously(
    channel_id: int,
    channel_cfg: dict,
    cleaned_content: str,
) -> bool:
    if has_ultron_wake_word(cleaned_content):
        return True
    if _is_filler_message(cleaned_content):
        return False

    min_msgs = int(channel_cfg.get("min_messages_between") or 4)
    min_secs = int(channel_cfg.get("min_seconds_between") or 120)
    chance = float(channel_cfg.get("spontaneous_chance") or 0.35)

    last_bot_at = channel_cfg.get("last_bot_message_at")
    if isinstance(last_bot_at, datetime):
        elapsed = (datetime.now() - last_bot_at).total_seconds()
        if elapsed < min_secs:
            return False

    human_msgs = await asyncio.to_thread(
        database.count_human_messages_since_last_bot, channel_id
    )
    if human_msgs < min_msgs:
        return False

    return random.random() < chance


@bot.event
async def on_message(message: discord.Message) -> None:
    if message.author.bot:
        return

    if message.content.startswith("!"):
        await bot.process_commands(message)
        return

    if bot.user is None:
        return

    is_mentioned = bot.user in message.mentions
    reply_target = await bot._get_reply_target_kind(message)
    is_reply_to_bot = reply_target == "bot"
    is_reply_to_other_human = reply_target == "human"
    channel_cfg = await get_effective_channel_settings(message.channel)

    enabled = bool(channel_cfg and channel_cfg.get("enabled"))
    mode = str(channel_cfg.get("mode") or "off") if channel_cfg else "off"
    channel_speaking = enabled and mode in ("always", "spontaneous")

    cleaned_content = clean_discord_content(message, bot.user)
    guild_id = message.guild.id if message.guild else None
    pending_sess = (
        bot.voice_manager.get_pending_training_for_user(guild_id, message.author.id)
        if (bot.voice_enabled and bot.voice_manager is not None)
        else None
    )
    pending_consent_for_author = bool(
        pending_sess and pending_sess.state == "awaiting_consent"
    )
    pend_intent = (
        intent_router.detect_natural_intent(
            cleaned_content, pending_voice_training_for_speaker=True
        )
        if pending_consent_for_author
        else None
    )

    mentioned_ids = [
        u.id for u in message.mentions if not u.bot and u.id != bot.user.id
    ]
    has_other_mentions = len(mentioned_ids) > 0
    called_by_name = has_ultron_wake_word(cleaned_content)
    addressed_directly = (
        is_mentioned
        or is_reply_to_bot
        or (called_by_name and mode != "listen")
        or (pend_intent is not None)
    )

    followup_state = (
        None
        if mode == "listen"
        else bot.get_followup_state(message.channel.id, message.author.id)
    )
    has_active_followup = followup_state is not None

    silence_requested = is_silence_request_for_bot(
        cleaned_content,
        is_mentioned=is_mentioned,
        is_reply_to_bot=is_reply_to_bot,
        has_other_mentions=has_other_mentions,
        channel_speaking=(channel_speaking or has_active_followup),
    )
    unmute_requested = is_unmute_request_for_bot(
        cleaned_content,
        is_mentioned=is_mentioned,
        is_reply_to_bot=is_reply_to_bot,
    )

    should_listen = (
        addressed_directly
        or has_active_followup
        or (enabled and mode in ("always", "spontaneous", "listen"))
        or silence_requested
        or unmute_requested
    )
    if not should_listen:
        return

    has_direct_images = bool(
        bot.vision_enabled
        and bot.vision is not None
        and any(bot.vision.is_image_attachment(att) for att in (message.attachments or []))
    )
    media_labels: list[str] = []
    for att in (message.attachments or []):
        is_img = bool(
            bot.vision_enabled
            and bot.vision is not None
            and bot.vision.is_image_attachment(att)
        )
        if not is_img and getattr(att, "filename", None):
            media_labels.append(f"[Adjunto: {att.filename}]")
    for emb in (message.embeds or []):
        emb_parts = [p for p in (getattr(emb, "title", None), getattr(emb, "description", None)) if p]
        if emb_parts:
            media_labels.append(f"[Embed: {' - '.join(emb_parts)[:180]}]")

    initial_parts = [p for p in (cleaned_content, " ".join(media_labels).strip()) if p]
    initial_stored_content = "\n".join(initial_parts).strip()
    if not initial_stored_content and has_direct_images:
        initial_stored_content = "[Imagen adjunta]"

    if not initial_stored_content:
        if is_mentioned or is_reply_to_bot:
            cleaned_content = "(te mencionó sin escribir texto)"
            initial_stored_content = cleaned_content
        else:
            return

    guild_id = message.guild.id if message.guild else None
    created_dt = message.created_at.astimezone().replace(tzinfo=None)
    channel_name = getattr(message.channel, "name", str(message.channel.id))
    reply_to_msg_id = (
        message.reference.message_id
        if (message.reference and message.reference.message_id)
        else None
    )
    is_thread_ch = isinstance(message.channel, discord.Thread)
    parent_ch_id = getattr(message.channel, "parent_id", None) if is_thread_ch else None

    await asyncio.to_thread(
        database.upsert_user,
        message.author.id,
        message.author.name,
        message.author.display_name,
    )
    for mentioned in message.mentions:
        if not mentioned.bot and mentioned.id != bot.user.id:
            await asyncio.to_thread(
                database.upsert_user,
                mentioned.id,
                mentioned.name,
                mentioned.display_name,
            )

    saved_msg_row_id = await asyncio.to_thread(
        database.save_message,
        guild_id,
        message.channel.id,
        message.author.id,
        message.author.display_name,
        "user",
        initial_stored_content,
        message.id,
        created_dt,
        reply_to_message_id=reply_to_msg_id,
        parent_channel_id=parent_ch_id,
        is_thread=is_thread_ch,
    )

    stored_content = initial_stored_content
    lock = bot.channel_locks[message.channel.id]
    try:
        async with lock:
            should_analyze_ref_image = addressed_directly and message.reference is not None
            if (
                bot.vision_enabled
                and bot.vision is not None
                and (has_direct_images or should_analyze_ref_image)
            ):
                image_descs = await bot.vision.analyze_discord_message_images(
                    message,
                    user_hint=cleaned_content,
                )
                if image_descs:
                    img_block = "\n".join(f"[Imagen adjunta: {d}]" for d in image_descs)
                    enriched_parts = [
                        p for p in (cleaned_content, " ".join(media_labels).strip(), img_block) if p
                    ]
                    stored_content = "\n".join(enriched_parts).strip()
                    if stored_content and stored_content != initial_stored_content:
                        await asyncio.to_thread(
                            database.update_message_content,
                            message.id,
                            stored_content,
                        )

            should_reply = False
            smart_addressed = False
            if silence_requested:
                await asyncio.to_thread(
                    database.set_channel_mode, message.channel.id, "listen", True
                )
                await asyncio.to_thread(
                    database.set_channel_proactive, message.channel.id, False, None
                )
                bot.clear_channel_followup(message.channel.id)
                try:
                    await message.add_reaction("🤐")
                except discord.HTTPException:
                    pass
            elif mode in ("listen", "off") and unmute_requested:
                await asyncio.to_thread(
                    database.set_channel_mode, message.channel.id, "spontaneous", True
                )
                should_reply = True
            elif addressed_directly:
                should_reply = True
            elif enabled and mode == "always":
                should_reply = True
            elif mode != "listen":
                addressed_to_other_human = (
                    has_other_mentions
                    or is_reply_to_other_human
                    or _is_addressed_to_another_member(
                        cleaned_content,
                        message.guild,
                        message.author.id,
                        bot.user.id,
                        allow_bare_name_answer=bool(
                            has_active_followup
                            and followup_state is not None
                            and followup_state.get("same_user")
                            and followup_state.get("bot_asked_question")
                        ),
                    )
                )
                if addressed_to_other_human:
                    if has_active_followup:
                        bot.record_non_bot_human_turn(
                            message.channel.id,
                            message.author.id,
                            switched_to_human=True,
                        )
                elif bot.smart_followup_enabled and not _is_pure_noise_message(cleaned_content):
                    should_run_classifier = has_active_followup or (
                        enabled
                        and mode == "spontaneous"
                        and len(cleaned_content.strip()) >= 8
                        and bool(_EXPLICIT_SOFT_BOT_HINT_RE.search(cleaned_content))
                    )
                    if should_run_classifier:
                        recent_msgs = await asyncio.to_thread(
                            database.get_recent_messages, message.channel.id, 9
                        )
                        prior_msgs = list(recent_msgs)
                        if prior_msgs:
                            tail = prior_msgs[-1]
                            if (
                                tail.get("discord_message_id") == message.id
                                or (
                                    tail.get("role") == "user"
                                    and tail.get("discord_user_id") == message.author.id
                                    and (tail.get("content") or "").strip() == stored_content.strip()
                                )
                            ):
                                prior_msgs = prior_msgs[:-1]

                        other_members = list(
                            dict.fromkeys(
                                m.get("username")
                                for m in prior_msgs
                                if m.get("role") == "user"
                                and m.get("discord_user_id") != message.author.id
                                and m.get("username")
                            )
                        )[:6]

                        last_bot_pos = next(
                            (i for i in range(len(prior_msgs) - 1, -1, -1) if prior_msgs[i].get("role") == "assistant"),
                            -1,
                        )
                        other_human_intervened = (
                            last_bot_pos == -1
                            or any(
                                m.get("role") == "user"
                                and m.get("discord_user_id") is not None
                                and int(m["discord_user_id"]) != int(message.author.id)
                                and len((m.get("content") or "").strip()) > 4
                                and not _is_pure_noise_message(m.get("content") or "")
                                for m in prior_msgs[last_bot_pos + 1 :]
                            )
                        )
                        norm_follow = _normalize_intent_text(cleaned_content)
                        is_bare_url = bool(re.fullmatch(r"https?://\S+", cleaned_content.strip()))
                        is_closer_msg = bool(_CONVERSATION_CLOSER_RE.match(norm_follow))
                        bot_asked_q = bool(followup_state and followup_state.get("bot_asked_question"))
                        fast_window = 150.0 if bot_asked_q else 120.0
                        is_short_ack = len(cleaned_content.strip()) <= 3 and not bot_asked_q

                        if (
                            has_active_followup
                            and followup_state is not None
                            and followup_state.get("same_user")
                            and not other_human_intervened
                            and followup_state["seconds_since_bot"] <= fast_window
                            and not is_bare_url
                            and not is_closer_msg
                            and not is_short_ack
                        ):
                            should_reply = True
                            smart_addressed = True
                            logger.info(
                                "[Seguimiento directo #%s] %s -> continuar hilo (%.0fs, mismo interlocutor)",
                                channel_name,
                                message.author.display_name,
                                followup_state["seconds_since_bot"],
                            )
                        else:
                            decision = await bot.llm.classify_message_for_bot(
                                author_name=message.author.display_name,
                                message_content=cleaned_content,
                                recent_messages=prior_msgs[-7:],
                                followup_active=has_active_followup,
                                seconds_since_bot=(
                                    followup_state["seconds_since_bot"] if followup_state else None
                                ),
                                same_interlocutor=(
                                    followup_state["same_user"] if followup_state else False
                                ),
                                bot_asked_question=bot_asked_q,
                                other_members=other_members,
                            )
                            if decision.get("reply"):
                                should_reply = True
                                smart_addressed = True
                                logger.info(
                                    "[Seguimiento #%s] %s -> responder (%s)",
                                    channel_name,
                                    message.author.display_name,
                                    decision.get("reason", ""),
                                )
                            elif has_active_followup:
                                bot.record_non_bot_human_turn(
                                    message.channel.id,
                                    message.author.id,
                                    switched_to_human=False,
                                )

                if (
                    not should_reply
                    and enabled
                    and mode == "spontaneous"
                    and channel_cfg is not None
                    and not has_active_followup
                    and not addressed_to_other_human
                ):
                    should_reply = await _should_reply_spontaneously(
                        message.channel.id, channel_cfg, stored_content
                    )

            if should_reply:
                allowed_ids = get_author_allowed_channel_ids(message.guild, message.author)
                effectively_addressed = addressed_directly or smart_addressed
                img_gen_prompt = (
                    extract_image_gen_prompt(cleaned_content)
                    if (effectively_addressed or (bot.image_gen_enabled and mode == "always"))
                    else None
                )
                natural_intent = (
                    pend_intent
                    if pend_intent is not None
                    else (
                        intent_router.detect_natural_intent(cleaned_content)
                        if effectively_addressed
                        else None
                    )
                )
                if natural_intent is not None:
                    intent_replies: list[str] = []
                    async with message.channel.typing():
                        handled = await handle_natural_intent(
                            natural_intent,
                            guild=message.guild,
                            text_channel=message.channel,
                            author=message.author,
                            mentions=list(message.mentions),
                            from_voice=False,
                            addressed_directly=addressed_directly,
                            raw_text=cleaned_content,
                            allowed_channel_ids=allowed_ids,
                            out_reply=intent_replies,
                        )
                    if handled:
                        intent_reply_text = "\n".join(r for r in intent_replies if r).strip()
                        if intent_reply_text and bot.user is not None:
                            await asyncio.to_thread(
                                database.save_message,
                                guild_id,
                                message.channel.id,
                                bot.user.id,
                                bot.user.display_name,
                                "assistant",
                                intent_reply_text[:1950],
                                None,
                                reply_to_message_id=message.id,
                                parent_channel_id=parent_ch_id,
                                is_thread=is_thread_ch,
                            )
                        await asyncio.to_thread(
                            database.touch_channel_bot_activity,
                            message.channel.id,
                            False,
                        )
                        bot.record_bot_turn(
                            message.channel.id,
                            message.author.id,
                            intent_replies[-1] if intent_replies else "",
                        )
                        bot._last_replied_user_msg[(message.channel.id, message.author.id)] = (
                            _normalize_intent_text(cleaned_content),
                            time.monotonic(),
                        )
                        natural_handled = True
                    else:
                        natural_handled = False
                else:
                    natural_handled = False

                if not natural_handled and img_gen_prompt:
                    if bot.image_gen_enabled:
                        if bot.image_gen is None:
                            bot.set_image_gen_enabled(True)
                        async with message.channel.typing():
                            try:
                                png_bytes, en_prompt = await bot.image_gen.generate_image(
                                    img_gen_prompt,
                                    openai_client=bot.llm.client,
                                    chat_model=bot.llm.model,
                                )
                                file_obj = discord.File(
                                    io.BytesIO(png_bytes), filename="ultron_gen.png"
                                )
                                caption = f"Aquí tienes: **{img_gen_prompt}**"
                                sent_msg = await message.reply(
                                    caption[:1950], file=file_obj, mention_author=False
                                )
                                await asyncio.to_thread(
                                    database.save_message,
                                    guild_id,
                                    message.channel.id,
                                    bot.user.id,
                                    bot.user.display_name,
                                    "assistant",
                                    f"[Imagen generada: {img_gen_prompt} ({en_prompt})]",
                                    sent_msg.id if sent_msg else None,
                                    reply_to_message_id=message.id,
                                    parent_channel_id=parent_ch_id,
                                    is_thread=is_thread_ch,
                                )
                                await asyncio.to_thread(
                                    database.touch_channel_bot_activity,
                                    message.channel.id,
                                    False,
                                )
                                bot.record_bot_turn(message.channel.id, message.author.id, "")
                            except Exception:
                                logger.exception("Error generando imagen natural para '%s'", img_gen_prompt)
                                await message.reply(
                                    "Falló la generación de la imagen en GPU. Revisa la consola de `bot.py`.",
                                    mention_author=False,
                                )
                        natural_handled = True
                    elif addressed_directly:
                        disabled_msg = (
                            "La generación de imágenes está deshabilitada por ahora. "
                            "Actívala con `!imagenes on` o poniendo `IMAGE_GEN_ENABLED=true` en `.env`."
                        )
                        await send_chunked_reply(
                            message,
                            disabled_msg,
                            reply_to_message=(is_mentioned or is_reply_to_bot or called_by_name),
                        )
                        await asyncio.to_thread(
                            database.touch_channel_bot_activity,
                            message.channel.id,
                            False,
                        )
                        bot.record_bot_turn(message.channel.id, message.author.id, disabled_msg)
                        natural_handled = True

                if not natural_handled:
                    norm_cur_u = _normalize_intent_text(cleaned_content)
                    prev_replied = bot._last_replied_user_msg.get((message.channel.id, message.author.id))
                    if (
                        prev_replied is not None
                        and norm_cur_u
                        and norm_cur_u == prev_replied[0]
                        and (time.monotonic() - prev_replied[1]) <= 6.0
                        and not is_reply_to_bot
                    ):
                        logger.info(
                            "[Anti-duplicado #%s] Ignorando reenvío idéntico inmediato de %s: %r",
                            channel_name,
                            message.author.display_name,
                            cleaned_content[:60],
                        )
                        natural_handled = True

                if not natural_handled:
                    async with message.channel.typing():
                        g_members = list(message.guild.members) if message.guild else None
                        web_context = ""
                        saved_web_id: int | None = None
                        if bot.web.enabled:
                            urls = bot.web.extract_urls(cleaned_content)
                            explicit_search, is_news = bot.web.should_auto_search(cleaned_content)
                            web_res = await bot.llm.research_and_learn_detailed(
                                user_message=cleaned_content,
                                channel_id=message.channel.id,
                                guild_id=guild_id,
                                urls=urls,
                                force_search=explicit_search,
                                explicit_news=is_news,
                                guild_members=g_members,
                            )
                            web_context = str(web_res.get("context") or "")
                            raw_web_id = web_res.get("saved_web_id")
                            saved_web_id = int(raw_web_id) if raw_web_id is not None else None

                        active_vc_id = (
                            bot.voice_manager.get_active_voice_channel_id(guild_id)
                            if (bot.voice_enabled and bot.voice_manager is not None)
                            else None
                        )
                        live_ctx = await bot.presence.build_live_context_for_llm(
                            guild=message.guild,
                            participant_ids=list(
                                dict.fromkeys([message.author.id] + mentioned_ids)
                            ),
                            active_voice_channel_id=active_vc_id,
                            include_voice=bot.voice_enabled,
                            allowed_channel_ids=(
                                set(allowed_ids) if allowed_ids is not None else None
                            ),
                        )

                        skill_ctx = ""
                        skill_direct_reply: str | None = None
                        if bot.autonomy.enabled:
                            skill_res = await bot.autonomy.match_and_run_skill(
                                guild_id=guild_id,
                                channel_id=message.channel.id,
                                author_id=message.author.id,
                                author_name=message.author.display_name,
                                message_text=cleaned_content,
                                addressed=effectively_addressed,
                            )
                            if skill_res and skill_res.get("ok") and skill_res.get("output"):
                                if skill_res.get("direct_reply"):
                                    skill_direct_reply = str(skill_res["output"])
                                else:
                                    skill_ctx = str(skill_res.get("context_text") or skill_res["output"])

                        if skill_direct_reply:
                            reply_text = skill_direct_reply
                        else:
                            reply_text = await bot.llm.generate_reply(
                                channel_id=message.channel.id,
                                current_user_id=message.author.id,
                                extra_user_ids=mentioned_ids,
                                bot_user_id=bot.user.id,
                                guild_id=guild_id,
                                web_context=web_context,
                                live_server_context=live_ctx,
                                vision_enabled=bot.vision_enabled,
                                image_gen_enabled=bot.image_gen_enabled,
                                voice_enabled=bot.voice_enabled,
                                guild_members=g_members,
                                allowed_channel_ids=allowed_ids,
                                exclude_web_ids=({saved_web_id} if saved_web_id else None),
                                current_message_id=message.id,
                                skill_context=skill_ctx,
                            )

                        prev_reply_uid = bot._last_bot_reply_user_id.get(message.channel.id)
                        switched_speaker = prev_reply_uid is not None and prev_reply_uid != message.author.id
                        sent_msg = await send_chunked_reply(
                            message,
                            reply_text,
                            reply_to_message=(is_mentioned or is_reply_to_bot or called_by_name or switched_speaker),
                        )
                        bot._last_bot_reply_user_id[message.channel.id] = message.author.id

                        if (
                            bot.voice_enabled
                            and bot.voice_manager is not None
                            and active_vc_id is not None
                            and guild_id is not None
                            and addressed_directly
                            and _TEXT_SPEAK_IN_VOICE_RE.match(
                                intent_router._strip_vocatives(
                                    intent_router.normalize_text(cleaned_content)
                                )
                            )
                        ):
                            await bot.voice_manager.speak(guild_id, reply_text)

                        await asyncio.to_thread(
                            database.save_message,
                            guild_id,
                            message.channel.id,
                            bot.user.id,
                            bot.user.display_name,
                            "assistant",
                            reply_text,
                            sent_msg.id if sent_msg else None,
                            reply_to_message_id=message.id,
                            parent_channel_id=parent_ch_id,
                            is_thread=is_thread_ch,
                        )
                        await asyncio.to_thread(
                            database.touch_channel_bot_activity,
                            message.channel.id,
                            False,
                        )
                        bot.record_bot_turn(
                            message.channel.id,
                            message.author.id,
                            reply_text,
                        )
                        bot._last_replied_user_msg[(message.channel.id, message.author.id)] = (
                            _normalize_intent_text(cleaned_content),
                            time.monotonic(),
                        )

        if not silence_requested and (addressed_directly or has_active_followup or (enabled and mode in ("always", "spontaneous", "listen"))):
            has_any_media = bool(message.attachments or message.embeds)
            bot.schedule_contextual_reaction(
                message=message,
                cleaned_content=cleaned_content,
                has_media=has_any_media,
                addressed_directly=addressed_directly,
            )

        bot.schedule_fact_extraction(
            discord_user_id=message.author.id,
            display_name=message.author.display_name,
            message_content=stored_content,
            guild_id=guild_id,
            guild_members=(list(message.guild.members) if message.guild else None),
            channel_id=message.channel.id,
            source_message_id=saved_msg_row_id,
        )
        bot.schedule_incremental_consolidation(
            guild_id=guild_id,
            channel_id=message.channel.id,
            channel_name=channel_name,
        )
        bot.schedule_evolution_check(guild_id=guild_id, channel_id=message.channel.id)
    except Exception:
        logger.exception("Error procesando mensaje en canal %s", message.channel.id)
        if is_mentioned or is_reply_to_bot or (enabled and mode == "always"):
            try:
                await message.channel.send(
                    "Se me cruzaron los cables intentando responder. Revisa que Ollama y PostgreSQL estén vivos."
                )
            except discord.HTTPException:
                pass


@bot.command(name="activar_canal")
async def activar_canal(ctx: commands.Context) -> None:
    """Activa respuestas automáticas a todo en el canal actual (modo siempre)."""
    await asyncio.to_thread(database.set_channel_active, ctx.channel.id, True)
    await ctx.send(
        f"Listo. Ya quedé encendido en <#{ctx.channel.id}> (modo **siempre**) y voy a responder todo por aquí."
    )


@bot.command(name="desactivar_canal")
async def desactivar_canal(ctx: commands.Context) -> None:
    """Desactiva las respuestas automáticas en el canal actual."""
    await asyncio.to_thread(database.set_channel_active, ctx.channel.id, False)
    bot.clear_channel_followup(ctx.channel.id)
    await ctx.send(
        f"Entendido, me callo en <#{ctx.channel.id}>. Si me necesitas, mencióname o respóndeme."
    )


@bot.command(name="callate", aliases=["silencio", "no_hables", "solo_lee"])
async def callate(ctx: commands.Context) -> None:
    """Pasa el canal a modo solo lectura (listen) y apaga proactivo sin hablar."""
    await asyncio.to_thread(database.set_channel_mode, ctx.channel.id, "listen", True)
    await asyncio.to_thread(database.set_channel_proactive, ctx.channel.id, False, None)
    bot.clear_channel_followup(ctx.channel.id)
    try:
        await ctx.message.add_reaction("🤐")
    except discord.HTTPException:
        pass


@bot.command(name="habla", aliases=["vuelve", "despierta"])
async def habla(ctx: commands.Context) -> None:
    """Reactiva el modo espontáneo en el canal actual."""
    await asyncio.to_thread(database.set_channel_mode, ctx.channel.id, "spontaneous", True)
    await ctx.send(f"Ya volví a hablar en <#{ctx.channel.id}> (modo **espontáneo**).")


@bot.command(name="autonomo")
async def autonomo(ctx: commands.Context, accion: str | None = None) -> None:
    """Activa o desactiva la autonomía completa (espontáneo + proactivo) en el canal."""
    if accion is None:
        cfg = await asyncio.to_thread(database.get_channel_settings, ctx.channel.id)
        if not cfg:
            await ctx.send(
                "Este canal no tiene configuración autónoma aún. Usa `!autonomo on` para encenderlo."
            )
            return
        mode_lbl = MODE_LABELS_ES.get(cfg["mode"], cfg["mode"])
        proact = "ON" if cfg["proactive_enabled"] else "OFF"
        pct = int(round(float(cfg["spontaneous_chance"]) * 100))
        await ctx.send(
            f"**Estado autónomo en <#{ctx.channel.id}>:**\n"
            f"- Modo: **{mode_lbl}** (activo: `{cfg['enabled']}`)\n"
            f"- Probabilidad espontánea: `{pct}%` (mín `{cfg['min_messages_between']}` msgs y `{cfg['min_seconds_between']}s`)\n"
            f"- Proactivo por silencio: **{proact}** (`{cfg['proactive_silence_minutes']} min`)"
        )
        return

    norm = accion.strip().lower()
    if norm in ("on", "activar", "si", "sí", "1", "true"):
        await asyncio.to_thread(database.set_channel_mode, ctx.channel.id, "spontaneous", True)
        cfg = await asyncio.to_thread(database.set_channel_proactive, ctx.channel.id, True, None)
        pct = int(round(float(cfg["spontaneous_chance"]) * 100))
        await ctx.send(
            f"Modo **autónomo ACTIVADO** en <#{ctx.channel.id}>.\n"
            f"Ahora escucharé todo, me meteré de forma espontánea (`{pct}%`, cooldown `{cfg['min_messages_between']}` msgs / `{cfg['min_seconds_between']}s`) "
            f"y reviviré el chat tras `{cfg['proactive_silence_minutes']} min` de silencio."
        )
    elif norm in ("off", "desactivar", "no", "0", "false"):
        await asyncio.to_thread(database.set_channel_mode, ctx.channel.id, "listen", True)
        await asyncio.to_thread(database.set_channel_proactive, ctx.channel.id, False, None)
        await ctx.send(
            f"Modo autónomo **desactivado** en <#{ctx.channel.id}>. "
            "Sigo memorizando en modo `escucha`, pero solo responderé cuando me mencionen o me respondan."
        )
    else:
        await ctx.send("Usa `!autonomo on`, `!autonomo off` o `!autonomo` para ver el estado.")


@bot.command(name="modo")
async def modo(ctx: commands.Context, nombre_modo: str) -> None:
    """Cambia el modo del canal: siempre, espontaneo, escucha u off."""
    key = nombre_modo.strip().lower()
    internal_mode = MODE_ALIASES.get(key)
    if not internal_mode:
        await ctx.send(
            "Modo no válido. Opciones: `siempre`, `espontaneo`, `escucha` o `off`."
        )
        return

    cfg = await asyncio.to_thread(
        database.set_channel_mode, ctx.channel.id, internal_mode, internal_mode != "off"
    )
    if internal_mode in ("listen", "off"):
        bot.clear_channel_followup(ctx.channel.id)
    label = MODE_LABELS_ES.get(cfg["mode"], cfg["mode"])
    await ctx.send(f"Modo de <#{ctx.channel.id}> cambiado a **{label}**.")


@bot.command(name="frecuencia")
async def frecuencia(
    ctx: commands.Context,
    probabilidad: float,
    min_mensajes: int | None = None,
    min_segundos: int | None = None,
) -> None:
    """Ajusta probabilidad (0-100%) y cooldowns para el modo espontáneo."""
    chance = probabilidad / 100.0 if probabilidad > 1.0 else probabilidad
    if not (0.0 <= chance <= 1.0):
        await ctx.send("Indica una probabilidad entre `0` y `100` (por ejemplo `!frecuencia 35 4 120`).")
        return

    cfg = await asyncio.to_thread(
        database.update_channel_spontaneous_config,
        ctx.channel.id,
        chance,
        min_mensajes,
        min_segundos,
    )
    pct = int(round(float(cfg["spontaneous_chance"]) * 100))
    await ctx.send(
        f"Frecuencia espontánea en <#{ctx.channel.id}> actualizada: "
        f"**{pct}%** | mínimo `{cfg['min_messages_between']}` mensajes | cooldown `{cfg['min_seconds_between']}s`."
    )


@bot.command(name="proactivo")
async def proactivo(
    ctx: commands.Context,
    estado: str,
    minutos_silencio: int | None = None,
) -> None:
    """Activa o desactiva que Ultron inicie conversación tras silencio."""
    norm = estado.strip().lower()
    if norm in ("on", "activar", "si", "sí", "1", "true"):
        enabled = True
    elif norm in ("off", "desactivar", "no", "0", "false"):
        enabled = False
    else:
        await ctx.send("Usa `!proactivo on [minutos]` o `!proactivo off`.")
        return

    cfg = await asyncio.to_thread(
        database.set_channel_proactive, ctx.channel.id, enabled, minutos_silencio
    )
    if enabled:
        await ctx.send(
            f"Mensajes proactivos **ACTIVADOS** en <#{ctx.channel.id}> tras `{cfg['proactive_silence_minutes']}` minutos de silencio."
        )
    else:
        await ctx.send(f"Mensajes proactivos **desactivados** en <#{ctx.channel.id}>.")


@bot.command(name="horario")
async def horario(ctx: commands.Context, hora_inicio: int, hora_fin: int) -> None:
    """Define el horario (0-23) en que Ultron puede enviar mensajes proactivos."""
    if not (0 <= hora_inicio <= 23 and 0 <= hora_fin <= 23):
        await ctx.send("Las horas deben estar entre `0` y `23` (ejemplo: `!horario 9 2` para 9 AM a 2 AM).")
        return

    await asyncio.to_thread(database.set_proactive_hours, hora_inicio, hora_fin)
    await ctx.send(
        f"Horario proactivo guardado: de **{hora_inicio:02d}:00** a **{hora_fin:02d}:00**."
    )


@bot.command(name="estado")
async def estado(ctx: commands.Context) -> None:
    """Muestra la configuración del canal, Modo Juego y estadísticas de memoria histórica."""
    guild_id = ctx.guild.id if ctx.guild else None
    msg = await _build_estado_text(ctx.channel.id, guild_id)
    await send_chunked_ctx(ctx, msg)


@bot.command(name="modo_juego", aliases=["gaming", "modojuego"])
async def modo_juego(ctx: commands.Context, *, accion: str | None = None) -> None:
    """Activa, desactiva o ajusta el Modo Juego y la política de recursos para BGE-M3 y Qwen."""
    norm = (accion or "").strip().lower()
    if not norm or norm in ("estado", "status", "ver"):
        metrics = ollama_client.get_ollama_metrics()
        host_lbl = f"`{bot.gaming_host_user_id}`" if bot.gaming_host_user_id else "no configurado (`GAMING_HOST_USER_ID` en `.env`)"
        await ctx.send(
            f"**Modo Juego:** `{'ON' if bot._gaming_mode else 'OFF'}` | "
            f"**Política memoria (Proceso 2):** `{bot._gaming_memory_policy}` | "
            f"**Auto-detección:** `{'ON' if bot._gaming_mode_auto else 'OFF'}` (host: {host_lbl})\n"
            f"- Proceso 1 (Captura PG + Presencia + Voz + Seguimiento): `SIEMPRE ON`\n"
            f"- Proceso 2 (BGE-M3 ctx `{metrics.get('embed_num_ctx')}`): activos `{metrics.get('active_embed', 0)}` (cola helper `{metrics.get('queued_helper', 0)}`)\n"
            f"- Proceso 3 (Qwen ctx `{metrics.get('chat_num_ctx')}`): activos `{metrics.get('active_chat', 0)}` (cola int/bg `{metrics.get('queued_interactive', 0)}`/`{metrics.get('queued_background', 0)}`)\n"
            "Usa `!modo_juego [on|off|throttle|defer|normal|auto on|auto off|estado]`."
        )
        return

    if not _has_admin_or_host_permission(ctx.author, allow_gaming_host=True):
        await ctx.send("Necesitas permiso `Manage Server` o ser el usuario `GAMING_HOST_USER_ID` para cambiar el Modo Juego.")
        return

    if norm in ("on", "activar", "si", "sí", "1", "true"):
        state = await bot.set_gaming_mode(True, persist=True, unload_now=True)
        await ctx.send(
            f"**Modo Juego ACTIVADO** (política `{state['policy']}`, auto: `{'ON' if state['auto'] else 'OFF'}`). "
            "Modelos inactivos descargados; captura PostgreSQL, voz, presencia y seguimiento permanecen activos con prioridad y límites para BGE-M3 y Qwen."
        )
    elif norm in ("off", "desactivar", "no", "0", "false"):
        state = await bot.set_gaming_mode(False, persist=True, unload_now=False)
        await ctx.send(
            f"**Modo Juego desactivado** (política `{state['policy']}`, auto: `{'ON' if state['auto'] else 'OFF'}`). "
            "BGE-M3 y Qwen vuelven a cadencias y contextos normales."
        )
    elif norm in ("throttle", "throttling", "bajo"):
        state = await bot.set_gaming_mode(bot._gaming_mode, persist=True, unload_now=False, policy="throttle")
        await ctx.send(
            f"Política de memoria en Modo Juego fijada en **`{state['policy']}`**: "
            "BGE-M3 (`1024` ctx + cooldown) y consolidación/evolución siguen corriendo en prioridad baja."
        )
    elif norm in ("defer", "diferir", "pausa"):
        state = await bot.set_gaming_mode(bot._gaming_mode, persist=True, unload_now=False, policy="defer")
        await ctx.send(
            f"Política de memoria en Modo Juego fijada en **`{state['policy']}`**: "
            "difiere consolidación/extracción en segundo plano durante el juego manteniendo captura PostgreSQL, RAG interactivo, voz y presencia."
        )
    elif norm == "normal":
        state = await bot.set_gaming_mode(bot._gaming_mode, persist=True, unload_now=False, policy="normal")
        await ctx.send(f"Política de memoria en Modo Juego fijada en **`{state['policy']}`**.")
    elif norm in ("auto on", "auto_on", "auto activar", "auto si", "auto sí"):
        state = await bot.set_gaming_mode(bot._gaming_mode, persist=True, unload_now=False, auto=True)
        extra = "" if bot.gaming_host_user_id else " *(Nota: define `GAMING_HOST_USER_ID` en `.env` y activa Presence Intent para auto-detección por juego)*."
        await ctx.send(f"Detección automática de Modo Juego **ACTIVADA** (actual: `{'ON' if state['enabled'] else 'OFF'}`).{extra}")
    elif norm in ("auto off", "auto_off", "auto desactivar", "auto no"):
        state = await bot.set_gaming_mode(bot._gaming_mode, persist=True, unload_now=False, auto=False)
        await ctx.send(f"Detección automática de Modo Juego **desactivada** (actual: `{'ON' if state['enabled'] else 'OFF'}`).")
    elif norm == "auto":
        new_auto = not bot._gaming_mode_auto
        await bot.set_gaming_mode(bot._gaming_mode, persist=True, unload_now=False, auto=new_auto)
        await ctx.send(f"Detección automática de Modo Juego **{'ACTIVADA' if new_auto else 'desactivada'}**.")
    else:
        await ctx.send("Usa `!modo_juego [on|off|throttle|defer|normal|auto on|auto off|estado]`.")


@bot.command(name="aprender_canal")
async def aprender_canal(ctx: commands.Context, limite: int | None = None) -> None:
    """Lee el historial completo (o últimos N mensajes) del canal y sus hilos."""
    if limite is not None and limite <= 0:
        await ctx.send("El límite debe ser un número mayor que 0 (o déjalo vacío para leer todo).")
        return
    if bot.memory.is_global_ingestion_busy() or bot._server_ingestion_active:
        await ctx.send("Ya hay un aprendizaje histórico en curso. Usa `!detener_aprendizaje` si deseas detenerlo primero.")
        return
    await _run_learn_channel_core(ctx.channel, ctx.channel, limite=limite)


@bot.command(name="aprender_servidor")
@commands.has_permissions(manage_guild=True)
async def aprender_servidor(
    ctx: commands.Context,
    limite_por_canal: int | None = None,
) -> None:
    """Lee y consolida el historial de todos los canales y foros accesibles del servidor."""
    if ctx.guild is None:
        await ctx.send("Este comando solo funciona dentro de un servidor.")
        return
    if limite_por_canal is not None and limite_por_canal <= 0:
        await ctx.send("El límite por canal debe ser mayor que 0.")
        return
    await _run_learn_server_core(ctx.guild, ctx.channel, limite_por_canal=limite_por_canal)


@bot.command(name="detener_aprendizaje", aliases=["parar_aprendizaje", "cancelar_aprendizaje"])
async def detener_aprendizaje(ctx: commands.Context) -> None:
    """Detiene limpiamente el aprendizaje histórico en curso conservando todo el avance."""
    if not (bot.memory.is_global_ingestion_busy() or bot._server_ingestion_active):
        await ctx.send("No hay ningún aprendizaje histórico corriendo ahora mismo.")
        return
    bot.memory.request_cancel()
    await ctx.send(
        "Entendido. Deteniendo el aprendizaje apenas termine el bloque actual (todo lo ya procesado queda guardado en PostgreSQL)."
    )


@bot.command(name="resumen")
async def resumen(ctx: commands.Context) -> None:
    """Muestra el resumen panorámico consolidado del canal actual."""
    profile = await asyncio.to_thread(database.get_channel_profile, ctx.channel.id)
    episodes = await asyncio.to_thread(database.get_channel_episodes, ctx.channel.id, 5, True)
    if not profile:
        await ctx.send(
            f"Todavía no hay perfil consolidado para <#{ctx.channel.id}>. "
            "Ejecuta `!aprender_canal` para que lea y ordene todo el historial."
        )
        return

    lines = [
        f"**Resumen panorámico de <#{ctx.channel.id}>** (`{profile['total_messages_analyzed']}` msgs analizados):",
        profile["overall_summary"],
        "",
        f"**Temas principales:** {profile.get('main_topics') or 'N/A'}",
        f"**Chistes/dinámicas frecuentes:** {profile.get('running_jokes') or 'N/A'}",
    ]
    if episodes:
        lines.append("\n**Últimos episodios ordenados:**")
        for ep in episodes:
            dt = ep.get("end_time") or ep.get("start_time")
            dt_str = dt.strftime("%Y-%m-%d") if isinstance(dt, datetime) else "sin fecha"
            lines.append(f"- `[{dt_str}]` **{ep['topic']}**: {ep['summary']}")

    await send_chunked_ctx(ctx, "\n".join(lines))


@bot.command(name="lore")
async def lore(ctx: commands.Context) -> None:
    """Lista la cultura, apodos y chistes internos guardados del servidor."""
    guild_id = ctx.guild.id if ctx.guild else None
    allowed_ids = get_author_allowed_channel_ids(ctx.guild, ctx.author)
    items = await asyncio.to_thread(
        database.get_server_lore, guild_id, 50, None, allowed_ids
    )
    if not items:
        await ctx.send(
            "Todavía no hay lore guardado en este servidor. "
            "Usa `!aprender_canal` o `!agregar_lore Título | Descripción`."
        )
        return

    lines = ["**Lore y chistes internos del servidor:**"]
    for item in items:
        lines.append(
            f"`#{item['id']}` `[{item['category']}]` **{item['title']}** — {item['description']} _({item['source']})_"
        )
    await send_chunked_ctx(ctx, "\n".join(lines))


@bot.command(name="agregar_lore")
async def agregar_lore(ctx: commands.Context, *, contenido: str) -> None:
    """Guarda manualmente un chiste interno o tradición: !agregar_lore Título | Descripción"""
    if "|" not in contenido:
        await ctx.send("Usa el formato: `!agregar_lore Título | Descripción del chiste o historia`.")
        return

    title_raw, desc_raw = contenido.split("|", 1)
    title = title_raw.strip()
    desc = desc_raw.strip()
    if not title or not desc:
        await ctx.send("Tanto el título como la descripción deben tener texto.")
        return

    guild_id = ctx.guild.id if ctx.guild else None
    emb, dim = await bot.memory.get_embedding(f"{title}: {desc}")
    lore_id = await asyncio.to_thread(
        database.add_server_lore,
        guild_id,
        ctx.channel.id,
        "manual",
        title[:120],
        desc,
        "manual",
        emb,
        dim,
    )
    if lore_id is None:
        await ctx.send("Ya tenía guardado un lore prácticamente igual a ese.")
        return
    await ctx.send(f"Lore guardado con ID `#{lore_id}`: **{title}** — {desc}")


@bot.command(name="olvidar_lore")
async def olvidar_lore(ctx: commands.Context, lore_id: int) -> None:
    """Elimina un registro de server_lore por su ID."""
    deleted = await asyncio.to_thread(database.delete_server_lore, lore_id)
    if not deleted:
        await ctx.send(f"No existe ningún registro de lore con el ID `#{lore_id}`.")
        return
    await ctx.send(f"Olvidado el lore `#{deleted['id']}`: **{deleted['title']}**")


@bot.command(name="buscar_memoria")
async def buscar_memoria(ctx: commands.Context, *, consulta: str) -> None:
    """Busca en episodios históricos, mensajes originales y lore usando embeddings bge-m3 + FTS."""
    guild_id = ctx.guild.id if ctx.guild else None
    allowed_ids = get_author_allowed_channel_ids(ctx.guild, ctx.author)
    res = await bot.memory.retrieve_relevant_memory(
        channel_id=ctx.channel.id,
        guild_id=guild_id,
        query_text=consulta,
        top_episodes=5,
        top_lore=5,
        min_episode_score=0.18,
        allowed_channel_ids=allowed_ids,
        current_user_id=ctx.author.id,
    )

    episodes = res.get("episodes") or []
    lore_items = res.get("lore") or []
    raw_msgs = res.get("raw_messages") or []
    if not episodes and not lore_items and not raw_msgs:
        await ctx.send(f"No encontré recuerdos históricos relevantes para: _{consulta}_")
        return

    lines = [f"**Resultados en memoria para:** `{consulta}`"]
    if episodes:
        lines.append("\n**Episodios históricos:**")
        for ep in episodes:
            dt = ep.get("end_time") or ep.get("start_time")
            dt_str = dt.strftime("%Y-%m-%d") if isinstance(dt, datetime) else "pasado"
            lines.append(
                f"- `[{dt_str}]` (score `{ep['score']:.2f}`) **{ep['topic']}**: {ep['summary']}"
            )
    if lore_items:
        lines.append("\n**Lore relacionado:**")
        for item in lore_items:
            lines.append(
                f"- `#{item['id']}` (score `{item['score']:.2f}`) **{item['title']}**: {item['description']}"
            )
    if raw_msgs:
        lines.append("\n**Mensajes históricos encontrados:**")
        for rm in raw_msgs[:3]:
            dt = rm.get("created_at")
            dt_str = dt.strftime("%Y-%m-%d") if isinstance(dt, datetime) else "pasado"
            ch_lbl = rm.get("channel_name") or str(rm.get("channel_id") or "")
            snippet = str(rm.get("content") or "").replace("\n", " ")[:180]
            lines.append(f"- `[{dt_str}]` (<#{rm.get('channel_id')}>) **{rm.get('username')}**: {snippet}")

    await send_chunked_ctx(ctx, "\n".join(lines))


@bot.command(name="personalidad")
@commands.has_permissions(manage_guild=True)
async def personalidad(ctx: commands.Context, *, nuevo_prompt: str) -> None:
    """Cambia y guarda en PostgreSQL el system_prompt del bot."""
    clean_prompt = nuevo_prompt.strip()
    if not clean_prompt:
        await ctx.send("Pásame el nuevo prompt después de `!personalidad`.")
        return

    await asyncio.to_thread(database.set_system_prompt, clean_prompt)
    await ctx.send("Personalidad actualizada y guardada en PostgreSQL.")


@bot.command(name="ver_personalidad")
async def ver_personalidad(ctx: commands.Context) -> None:
    """Muestra el system_prompt actual guardado en bot_config."""
    prompt = await asyncio.to_thread(database.get_system_prompt)
    await send_chunked_ctx(ctx, f"**Personalidad actual (`system_prompt`):**\n```\n{prompt}\n```")


async def _resolve_target_user(
    ctx: commands.Context,
    user_id: int,
) -> discord.Member | discord.User:
    if ctx.guild is not None:
        member = ctx.guild.get_member(user_id)
        if member is not None:
            return member
        try:
            return await ctx.guild.fetch_member(user_id)
        except (discord.NotFound, discord.HTTPException):
            pass

    cached = bot.get_user(user_id)
    if cached is not None:
        return cached
    return await bot.fetch_user(user_id)


@bot.command(name="recuerda")
async def recuerda(ctx: commands.Context, *, contenido: str) -> None:
    """Guarda un dato permanente para ti o para un usuario mencionado."""
    target_user: discord.Member | discord.User = ctx.author
    fact_text = contenido.strip()

    match = _USER_MENTION_PREFIX_RE.match(fact_text)
    if match:
        target_id = int(match.group(1))
        fact_text = match.group(2).strip()
        try:
            target_user = await _resolve_target_user(ctx, target_id)
        except (discord.NotFound, discord.HTTPException):
            await ctx.send("No pude encontrar a ese usuario para guardarle el dato.")
            return

    if not fact_text:
        await ctx.send("Dime qué quieres que recuerde después de `!recuerda`.")
        return

    await asyncio.to_thread(
        database.upsert_user,
        target_user.id,
        target_user.name,
        target_user.display_name,
    )
    fact_id = await asyncio.to_thread(
        database.add_user_fact,
        target_user.id,
        fact_text,
        "manual",
        guild_id=(ctx.guild.id if ctx.guild else None),
        channel_id=ctx.channel.id,
        status="confirmed",
        asserted_by_user_id=ctx.author.id,
    )
    if fact_id is None:
        await ctx.send(
            f"Eso ya lo tenía guardado para **{target_user.display_name}** (o era casi idéntico)."
        )
        return

    await ctx.send(
        f"Anotado para **{target_user.display_name}** con ID `#{fact_id}`: {fact_text}"
    )


@bot.command(name="memoria")
async def memoria(
    ctx: commands.Context,
    usuario: discord.Member | discord.User | None = None,
) -> None:
    """Lista los recuerdos guardados en user_facts con su ID."""
    target = usuario or ctx.author
    guild_id = ctx.guild.id if ctx.guild else None
    allowed_ids = get_author_allowed_channel_ids(ctx.guild, ctx.author)
    facts_map = await asyncio.to_thread(
        database.get_facts_for_users,
        [target.id],
        guild_id=guild_id,
        allowed_channel_ids=allowed_ids,
    )
    facts = facts_map.get(target.id, [])
    if not facts:
        await ctx.send(f"No tengo recuerdos guardados de **{target.display_name}** todavía.")
        return

    lines = [f"**Memoria guardada de {target.display_name}:**"]
    for item in facts:
        st = item.get("status") or "confirmed"
        tag = f", {st}" if st != "confirmed" else ""
        lines.append(f"`#{item['id']}` — {item['fact']} _({item['source']}{tag})_")

    await send_chunked_ctx(ctx, "\n".join(lines))


@bot.command(name="olvida")
async def olvida(ctx: commands.Context, fact_id: int) -> None:
    """Elimina un dato de user_facts por su ID."""
    deleted = await asyncio.to_thread(database.delete_user_fact, fact_id)
    if not deleted:
        await ctx.send(f"No existe ningún recuerdo con el ID `#{fact_id}`.")
        return

    await ctx.send(f"Olvidado el recuerdo `#{deleted['id']}`: _{deleted['fact']}_")


@bot.command(name="reset")
@commands.has_permissions(manage_guild=True)
async def reset(ctx: commands.Context) -> None:
    """Borra solo el historial reciente de este canal sin tocar user_facts ni memoria consolidada."""
    deleted_count = await asyncio.to_thread(
        database.clear_channel_messages, ctx.channel.id
    )
    bot.clear_channel_followup(ctx.channel.id)
    await ctx.send(
        f"Historial reciente borrado ({deleted_count} mensajes en este canal). "
        "La memoria a largo plazo (`user_facts`, episodios y lore) sigue intacta."
    )


@bot.command(name="ver")
async def ver(ctx: commands.Context, *, pregunta: str = "") -> None:
    """Analiza la imagen adjunta (o del mensaje respondido) con visión local."""
    if not bot.vision_enabled or bot.vision is None:
        await ctx.send(
            "La lectura de imágenes (visión) está deshabilitada por ahora (modo ligero sin imágenes). "
            "Puedes reactivarla en `.env` con `VISION_ENABLED=true`."
        )
        return

    async with ctx.channel.typing():
        descs = await bot.vision.analyze_discord_message_images(
            ctx.message, user_hint=pregunta
        )
        if not descs:
            await ctx.send(
                "No encontré ninguna imagen adjunta ni en el mensaje al que respondes."
            )
            return

        guild_id = ctx.guild.id if ctx.guild else None
        await asyncio.to_thread(
            database.upsert_user,
            ctx.author.id,
            ctx.author.name,
            ctx.author.display_name,
        )
        img_block = "\n".join(f"[Imagen adjunta: {d}]" for d in descs)
        content = f"{pregunta.strip()}\n{img_block}".strip()
        await asyncio.to_thread(
            database.save_message,
            guild_id,
            ctx.channel.id,
            ctx.author.id,
            ctx.author.display_name,
            "user",
            content,
            ctx.message.id,
            ctx.message.created_at.astimezone().replace(tzinfo=None),
        )
        reply = await bot.llm.generate_reply(
            channel_id=ctx.channel.id,
            current_user_id=ctx.author.id,
            bot_user_id=bot.user.id if bot.user else None,
            guild_id=guild_id,
        )
        sent = await send_chunked_reply(ctx.message, reply, reply_to_message=True)
        if bot.user:
            await asyncio.to_thread(
                database.save_message,
                guild_id,
                ctx.channel.id,
                bot.user.id,
                bot.user.display_name,
                "assistant",
                reply,
                sent.id if sent else None,
            )


@bot.command(name="reacciones", aliases=["reaccion"])
async def reacciones(ctx: commands.Context, estado: str = "estado") -> None:
    """Activa, desactiva o muestra el estado de las reacciones contextuales con emojis."""
    norm = estado.strip().lower()
    if norm in ("on", "activar", "si", "sí", "1", "true", "enabled"):
        bot.reactions_enabled = True
        await ctx.send(
            f"Reacciones contextuales **ACTIVADAS** (selectivas según el contexto, cooldown `{bot.reaction_cooldown_seconds}s`, máx `{bot.reaction_max_per_10min}` cada 10 min)."
        )
    elif norm in ("off", "desactivar", "no", "0", "false", "disabled"):
        bot.reactions_enabled = False
        await ctx.send("Reacciones contextuales **desactivadas**.")
    else:
        st = "ON" if bot.reactions_enabled else "OFF"
        await ctx.send(
            f"Reacciones contextuales: **{st}** (cooldown `{bot.reaction_cooldown_seconds}s`, máx `{bot.reaction_max_per_10min}` cada 10 min). Usa `!reacciones on` o `!reacciones off`."
        )


@bot.command(name="imagenes", aliases=["imágenes"])
async def imagenes(ctx: commands.Context, estado: str = "estado") -> None:
    """Activa, desactiva o muestra el estado de la generación local de imágenes (SDXL-Turbo)."""
    norm = estado.strip().lower()
    if norm in ("on", "activar", "si", "sí", "1", "true", "enabled"):
        bot.set_image_gen_enabled(True)
        model_lbl = bot.image_gen.model_id if bot.image_gen is not None else "stabilityai/sdxl-turbo"
        await ctx.send(
            f"Generación de imágenes **ACTIVADA** (`{model_lbl}`). Usa `!imagina <descripción>` o `ultron dibuja <descripción>`."
        )
    elif norm in ("off", "desactivar", "no", "0", "false", "disabled"):
        bot.set_image_gen_enabled(False)
        await ctx.send("Generación de imágenes **desactivada**.")
    else:
        st = f"ON ({bot.image_gen.model_id})" if (bot.image_gen_enabled and bot.image_gen is not None) else "OFF"
        await ctx.send(
            f"Generación de imágenes: **{st}**. Usa `!imagenes on`, `!imagenes off`, `!imagina <prompt>` o `ultron dibuja <prompt>`."
        )


@bot.command(name="imagina", aliases=["generar", "dibuja", "imagen"])
async def imagina(ctx: commands.Context, *, prompt: str) -> None:
    """Genera una imagen localmente en tu RTX 5060 Ti con SDXL-Turbo."""
    if not bot.image_gen_enabled or bot.image_gen is None:
        await ctx.send(
            "La generación de imágenes está deshabilitada por ahora (modo ligero sin imágenes). "
            "Puedes reactivarla en `.env` con `IMAGE_GEN_ENABLED=true`."
        )
        return

    clean_p = prompt.strip()
    if not clean_p:
        await ctx.send("Dime qué quieres que dibuje después de `!imagina`.")
        return

    status_msg = await ctx.send(f"Generando imagen para: **{clean_p}** ...")
    try:
        async with ctx.channel.typing():
            png_bytes, en_prompt = await bot.image_gen.generate_image(
                clean_p,
                openai_client=bot.llm.client,
                chat_model=bot.llm.model,
            )
            file_obj = discord.File(io.BytesIO(png_bytes), filename="ultron_gen.png")
            sent = await ctx.reply(
                f"Listo (`{clean_p}`)", file=file_obj, mention_author=False
            )
            try:
                await status_msg.delete()
            except discord.HTTPException:
                pass
            if bot.user:
                await asyncio.to_thread(
                    database.save_message,
                    ctx.guild.id if ctx.guild else None,
                    ctx.channel.id,
                    bot.user.id,
                    bot.user.display_name,
                    "assistant",
                    f"[Imagen generada: {clean_p} ({en_prompt})]",
                    sent.id if sent else None,
                )
    except Exception:
        logger.exception("Error generando imagen para '%s'", clean_p)
        await status_msg.edit(content="Falló la generación de imagen en GPU. Revisa la consola.")


@bot.command(name="buscar", aliases=["web", "internet"])
async def buscar(ctx: commands.Context, *, consulta: str) -> None:
    """Busca a fondo en internet, guarda/enriquece conocimiento en BD y responde como Ultron."""
    q = consulta.strip()
    if not q:
        await ctx.send("Escribe lo que quieres buscar después de `!buscar`.")
        return

    async with ctx.channel.typing():
        guild_id = ctx.guild.id if ctx.guild else None
        _, is_news = bot.web.should_auto_search(q)
        web_ctx = await bot.llm.research_and_learn(
            user_message=q,
            channel_id=ctx.channel.id,
            guild_id=guild_id,
            force_search=True,
            explicit_news=is_news,
        )
        if not web_ctx:
            await ctx.send("No encontré resultados en internet para esa búsqueda.")
            return

        await asyncio.to_thread(
            database.upsert_user,
            ctx.author.id,
            ctx.author.name,
            ctx.author.display_name,
        )
        await asyncio.to_thread(
            database.save_message,
            guild_id,
            ctx.channel.id,
            ctx.author.id,
            ctx.author.display_name,
            "user",
            f"[Búsqueda web]: {q}",
            ctx.message.id,
            ctx.message.created_at.astimezone().replace(tzinfo=None),
        )
        reply = await bot.llm.generate_reply(
            channel_id=ctx.channel.id,
            current_user_id=ctx.author.id,
            bot_user_id=bot.user.id if bot.user else None,
            guild_id=guild_id,
            web_context=web_ctx,
            vision_enabled=bot.vision_enabled,
            image_gen_enabled=bot.image_gen_enabled,
            voice_enabled=bot.voice_enabled,
        )
        sent = await send_chunked_reply(ctx.message, reply, reply_to_message=True)
        if bot.user:
            await asyncio.to_thread(
                database.save_message,
                guild_id,
                ctx.channel.id,
                bot.user.id,
                bot.user.display_name,
                "assistant",
                reply,
                sent.id if sent else None,
            )


@bot.command(name="leer_web")
async def leer_web(ctx: commands.Context, url: str) -> None:
    """Lee una página web pública, guarda lo aprendido en BD y la comenta/resume."""
    async with ctx.channel.typing():
        page = await bot.web.fetch_url_text(url.strip(), max_chars=2400)
        if not page or not page.get("text"):
            await ctx.send("No pude leer esa URL (verifica que sea un enlace público http/https válido).")
            return

        guild_id = ctx.guild.id if ctx.guild else None
        await asyncio.to_thread(
            database.upsert_user,
            ctx.author.id,
            ctx.author.name,
            ctx.author.display_name,
        )
        await asyncio.to_thread(
            database.save_message,
            guild_id,
            ctx.channel.id,
            ctx.author.id,
            ctx.author.display_name,
            "user",
            f"Resume y comenta esta web: {url.strip()}",
            ctx.message.id,
            ctx.message.created_at.astimezone().replace(tzinfo=None),
        )
        web_ctx = f"[Contenido de {page['title']} ({page['url']})]:\n{page['text']}"
        await bot.llm.distill_and_save_web_knowledge(
            guild_id=guild_id,
            topic=page["title"],
            user_question=f"Lectura de {page['url']}",
            research_data={
                "distill_context": web_ctx,
                "reply_context": web_ctx,
                "source_urls": [page["url"]],
                "queries": [],
            },
            category="general",
            time_sensitive=False,
        )
        reply = await bot.llm.generate_reply(
            channel_id=ctx.channel.id,
            current_user_id=ctx.author.id,
            bot_user_id=bot.user.id if bot.user else None,
            guild_id=guild_id,
            web_context=web_ctx,
            vision_enabled=bot.vision_enabled,
            image_gen_enabled=bot.image_gen_enabled,
            voice_enabled=bot.voice_enabled,
        )
        sent = await send_chunked_reply(ctx.message, reply, reply_to_message=True)
        if bot.user:
            await asyncio.to_thread(
                database.save_message,
                guild_id,
                ctx.channel.id,
                bot.user.id,
                bot.user.display_name,
                "assistant",
                reply,
                sent.id if sent else None,
            )


@bot.command(name="conocimiento", aliases=["conocimiento_web", "saber"])
async def conocimiento(ctx: commands.Context, *, consulta: str = "") -> None:
    """Lista o busca el conocimiento web verificado guardado en PostgreSQL."""
    guild_id = ctx.guild.id if ctx.guild else None
    text = await _build_web_knowledge_text(guild_id, consulta)
    await send_chunked_ctx(ctx, text)


@bot.command(name="olvidar_web")
@commands.has_permissions(manage_guild=True)
async def olvidar_web(ctx: commands.Context, knowledge_id: int) -> None:
    """Elimina un registro de web_knowledge por su ID."""
    deleted = await asyncio.to_thread(database.delete_web_knowledge, knowledge_id)
    if not deleted:
        await ctx.send(f"No existe ningún conocimiento web con el ID `#{knowledge_id}`.")
        return
    await ctx.send(f"Olvidado el conocimiento web `#{deleted['id']}`: **{deleted['topic']}**")


@bot.command(name="alias", aliases=["apodo"])
async def cmd_alias(ctx: commands.Context, usuario: discord.Member, *, apodo: str) -> None:
    """Enlaza un apodo o nombre real con un miembro del servidor."""
    clean_alias = apodo.strip()
    if len(clean_alias) < 2:
        await ctx.send("Indica un apodo o nombre real válido después de la mención.")
        return
    guild_id = ctx.guild.id if ctx.guild else None
    await asyncio.to_thread(
        database.upsert_user, usuario.id, usuario.name, usuario.display_name
    )
    await asyncio.to_thread(
        database.upsert_kg_node, guild_id, usuario.display_name, "person", usuario.id, None, None
    )
    await asyncio.to_thread(
        database.add_user_alias, guild_id, usuario.id, clean_alias, "nickname", "manual"
    )
    bot.kg.invalidate_cache(guild_id)
    await ctx.send(
        f"Listo: enlazado **{clean_alias}** -> **{usuario.display_name}** en identidades y red de conocimientos."
    )


@bot.command(name="quien_es", aliases=["quienes"])
async def cmd_quien_es(ctx: commands.Context, *, nombre: str) -> None:
    """Muestra qué sabe Ultron de un miembro, sus apodos y conexiones en la red."""
    guild_id = ctx.guild.id if ctx.guild else None
    g_members = list(ctx.guild.members) if ctx.guild else None
    allowed_ids = get_author_allowed_channel_ids(ctx.guild, ctx.author)
    dossier = await asyncio.to_thread(
        bot.kg.format_entity_dossier, guild_id, nombre, g_members, allowed_ids
    )
    await send_chunked_ctx(ctx, dossier)


@bot.command(name="red", aliases=["grafo", "conocimientos"])
async def cmd_red(ctx: commands.Context, *, entidad: str = "") -> None:
    """Muestra la red de conocimientos completa o filtrada por una persona/tema."""
    guild_id = ctx.guild.id if ctx.guild else None
    g_members = list(ctx.guild.members) if ctx.guild else None
    allowed_ids = get_author_allowed_channel_ids(ctx.guild, ctx.author)
    dossier = await asyncio.to_thread(
        bot.kg.format_entity_dossier, guild_id, entidad, g_members, allowed_ids
    )
    await send_chunked_ctx(ctx, dossier)


@bot.command(name="evolucion", aliases=["pensamientos", "mente"])
async def evolucion(ctx: commands.Context) -> None:
    """Muestra la personalidad evolutiva actual, ánimo, jerga y pensamientos propios."""
    evo = await asyncio.to_thread(database.get_evolution_settings)
    thoughts = await asyncio.to_thread(database.get_recent_thoughts, 4)
    history = await asyncio.to_thread(database.get_personality_history, 3)

    lines = [
        f"**Mente y Evolución de Ultron (v{evo['version']})**",
        f"- Auto-evolución: `{'ON' if evo['enabled'] else 'OFF'}` (cada `{evo['interval']}` mensajes humanos)",
        f"- Estado de ánimo actual: **{evo['mood']}**",
        f"- Jerga absorbida del server: `{evo['slang'] or 'ninguna todavía'}`",
    ]
    if thoughts:
        lines.append("\n**Últimos pensamientos propios:**")
        for t in thoughts:
            dt = t.get("created_at")
            dt_str = dt.strftime("%Y-%m-%d %H:%M") if isinstance(dt, datetime) else ""
            lines.append(f"- `[{dt_str}]` {t['content']}")
    if history:
        lines.append("\n**Cambios recientes en `bot_config`:**")
        for h in history:
            lines.append(f"- **v{h['version']}** _({h['source']})_: {h['reflection']}")

    await send_chunked_ctx(ctx, "\n".join(lines))


@bot.command(name="evolucionar", aliases=["reflexionar"])
async def evolucionar(ctx: commands.Context) -> None:
    """Fuerza a Ultron a reflexionar ahora mismo y actualizar su personalidad en bot_config."""
    status_msg = await ctx.send("Reflexionando sobre lo que ha pasado en el servidor...")
    async with ctx.channel.typing():
        guild_id = ctx.guild.id if ctx.guild else None
        res = await bot.evolution.reflect_and_evolve(
            guild_id=guild_id, channel_id=ctx.channel.id, force=True
        )
        updated_profiles = await bot.evolution.refresh_user_profiles(
            max_users=4, guild_id=guild_id, force=True
        )

    if not res.get("evolved"):
        await status_msg.edit(
            content=f"No pude completar la reflexión (`{res.get('reason')}`)."
        )
        return

    msg = (
        f"Reflexión terminada -> Personalidad **v{res['version']}** "
        f"(`bot_config` actualizado: `{res['prompt_updated']}`, perfiles actualizados: `{updated_profiles}`)\n"
        f"- **Pensamiento:** _{res.get('thought') or 'N/A'}_\n"
        f"- **Nuevo ánimo:** {res.get('mood')}\n"
        f"- **Jerga absorbida:** {res.get('slang') or 'ninguna'}"
    )
    await status_msg.edit(content=msg[:1950])


@bot.command(name="auto_evolucion")
@commands.has_permissions(manage_guild=True)
async def auto_evolucion(
    ctx: commands.Context,
    estado: str,
    cada_n_mensajes: int | None = None,
) -> None:
    """Activa o desactiva la evolución automática de bot_config."""
    norm = estado.strip().lower()
    if norm in ("on", "activar", "si", "sí", "1", "true"):
        enabled = True
    elif norm in ("off", "desactivar", "no", "0", "false"):
        enabled = False
    else:
        await ctx.send("Usa `!auto_evolucion on [cada_n_mensajes]` o `!auto_evolucion off`.")
        return

    evo = await asyncio.to_thread(
        database.set_evolution_enabled, enabled, cada_n_mensajes
    )
    await ctx.send(
        f"Auto-evolución **{'ACTIVADA' if evo['enabled'] else 'desactivada'}** "
        f"(reflexiona cada `{evo['interval']}` mensajes humanos)."
    )


@bot.command(name="revertir_personalidad")
@commands.has_permissions(manage_guild=True)
async def revertir_personalidad(ctx: commands.Context, version: int) -> None:
    """Restaura una versión previa de personality_history en bot_config."""
    row = await asyncio.to_thread(database.get_personality_version, version)
    if not row:
        await ctx.send(f"No encontré la versión `v{version}` en el historial.")
        return

    current = await asyncio.to_thread(database.get_system_prompt)
    new_ver = await asyncio.to_thread(
        database.record_personality_evolution,
        current,
        row["new_prompt"],
        f"Reversión manual a versión v{version}",
        row.get("learned_slang") or "",
        row.get("current_mood") or "normal",
        0,
        "revert",
    )
    await ctx.send(f"Personalidad restaurada desde `v{version}` como nueva **v{new_ver}**.")


@bot.command(name="ensena", aliases=["enseña", "entrenar"])
async def ensena(ctx: commands.Context, *, contenido: str) -> None:
    """Enseña a Ultron cómo responder: !ensena situación o pregunta | respuesta ideal"""
    if "|" not in contenido:
        await ctx.send("Usa el formato: `!ensena situación o frase | respuesta o estilo ideal`.")
        return

    inp, out = contenido.split("|", 1)
    inp = inp.strip()
    out = out.strip()
    if not inp or not out:
        await ctx.send("Tanto la entrada como la respuesta ideal deben tener texto.")
        return

    guild_id = ctx.guild.id if ctx.guild else None
    await asyncio.to_thread(
        database.upsert_user,
        ctx.author.id,
        ctx.author.name,
        ctx.author.display_name,
    )
    emb, dim = await bot.memory.get_embedding(f"{inp}\n{out}")
    ex_id = await asyncio.to_thread(
        database.add_training_example,
        guild_id,
        ctx.channel.id,
        ctx.author.id,
        ctx.author.display_name,
        inp,
        out,
        "user_taught",
        emb,
        dim,
    )
    if ex_id is None:
        await ctx.send("Ya tenía guardado un entrenamiento prácticamente idéntico.")
        return

    await ctx.send(
        f"Aprendido de **{ctx.author.display_name}** (ID `#{ex_id}`):\n"
        f"- Cuando digan: _{inp}_\n- Estilo/respuesta: _{out}_"
    )


@bot.command(name="corregir")
async def corregir(ctx: commands.Context, *, como_responder: str) -> None:
    """Corrige la última respuesta de Ultron (o la que estás respondiendo) para que aprenda."""
    ideal = como_responder.strip()
    if not ideal:
        await ctx.send("Dime cómo debí haber respondido después de `!corregir`.")
        return

    trigger_text = ""
    if ctx.message.reference and ctx.message.reference.message_id:
        try:
            ref_msg = await ctx.channel.fetch_message(ctx.message.reference.message_id)
            if ref_msg.author.bot:
                recent = await asyncio.to_thread(database.get_recent_messages, ctx.channel.id, 10)
                for m in reversed(recent):
                    if m["role"] == "user":
                        trigger_text = m["content"]
                        break
            else:
                trigger_text = clean_discord_content(ref_msg, bot.user)
        except discord.HTTPException:
            pass

    if not trigger_text:
        recent = await asyncio.to_thread(database.get_recent_messages, ctx.channel.id, 10)
        for m in reversed(recent):
            if m["role"] == "user":
                trigger_text = m["content"]
                break

    if not trigger_text:
        trigger_text = "Conversación general en este canal"

    guild_id = ctx.guild.id if ctx.guild else None
    await asyncio.to_thread(
        database.upsert_user,
        ctx.author.id,
        ctx.author.name,
        ctx.author.display_name,
    )
    emb, dim = await bot.memory.get_embedding(f"{trigger_text}\n{ideal}")
    ex_id = await asyncio.to_thread(
        database.add_training_example,
        guild_id,
        ctx.channel.id,
        ctx.author.id,
        ctx.author.display_name,
        trigger_text[:400],
        ideal,
        "correction",
        emb,
        dim,
    )
    if ex_id is None:
        await ctx.send("Ya tenía anotada una corrección casi igual.")
        return

    await ctx.send(
        f"Corrección guardada por **{ctx.author.display_name}** (ID `#{ex_id}`). "
        f"La próxima vez ante algo parecido a _{trigger_text[:100]}_ lo haré así."
    )


@bot.command(name="entrenamientos")
async def entrenamientos(ctx: commands.Context) -> None:
    """Lista los ejemplos enseñados y correcciones guardadas en el servidor."""
    guild_id = ctx.guild.id if ctx.guild else None
    items = await asyncio.to_thread(database.get_training_examples, guild_id, 30)
    if not items:
        await ctx.send("Todavía no me han enseñado ejemplos. Usa `!ensena situación | respuesta`.")
        return

    lines = ["**Ejemplos enseñados por el servidor:**"]
    for item in items:
        by_who = item.get("taught_by_name") or "Usuario"
        lines.append(
            f"`#{item['id']}` ({by_who}) `{item['category']}` — **{item['input_text'][:80]}** -> {item['ideal_response'][:120]}"
        )
    await send_chunked_ctx(ctx, "\n".join(lines))


@bot.command(name="borrar_entrenamiento")
@commands.has_permissions(manage_guild=True)
async def borrar_entrenamiento(ctx: commands.Context, example_id: int) -> None:
    """Elimina un ejemplo de training_examples por su ID."""
    deleted = await asyncio.to_thread(database.delete_training_example, example_id)
    if not deleted:
        await ctx.send(f"No existe ningún entrenamiento con ID `#{example_id}`.")
        return
    await ctx.send(f"Eliminado entrenamiento `#{deleted['id']}`.")


@bot.command(name="escuchar_servidor")
@commands.has_permissions(manage_guild=True)
async def escuchar_servidor(ctx: commands.Context, estado: str = "on") -> None:
    """Activa modo escucha en todos los canales y foros accesibles del servidor."""
    if ctx.guild is None:
        await ctx.send("Este comando solo funciona en un servidor.")
        return

    norm = estado.strip().lower()
    enable_listen = norm in ("on", "activar", "si", "sí", "1", "true")
    changed = await _apply_listen_server(ctx.guild, enable_listen)

    if enable_listen:
        await ctx.send(
            f"Modo **escucha** activado en `{changed}` canales/foros adicionales de **{ctx.guild.name}** "
            "(los canales que ya tenían modo `siempre` o `espontáneo` se respetaron sin cambios)."
        )
    else:
        await ctx.send(f"Modo **escucha** apagado en `{changed}` canales/foros.")


@bot.command(name="perfil")
async def perfil(
    ctx: commands.Context,
    usuario: discord.Member | discord.User | None = None,
) -> None:
    """Muestra el perfil consolidado que Ultron aprendió sobre un usuario."""
    target = usuario or ctx.author
    profiles = await asyncio.to_thread(database.get_user_profiles, [target.id])
    prof = profiles.get(target.id)
    if not prof:
        await ctx.send(
            f"Todavía no tengo perfil consolidado de **{target.display_name}**. "
            "Usa `!actualizar_perfiles` cuando tenga al menos 5 mensajes guardados."
        )
        return

    msg = (
        f"**Perfil aprendido de {target.display_name}** (`{prof['message_count']}` msgs):\n"
        f"- **Personalidad:** {prof['personality_summary']}\n"
        f"- **Cómo habla:** {prof.get('communication_style') or 'N/A'}\n"
        f"- **Dinámica con Ultron:** {prof.get('relationship_with_ultron') or 'N/A'}"
    )
    await send_chunked_ctx(ctx, msg)


@bot.command(name="actualizar_perfiles")
async def actualizar_perfiles(ctx: commands.Context) -> None:
    """Analiza mensajes y consolida perfiles de personalidad de los usuarios del servidor."""
    status_msg = await ctx.send("Analizando mensajes de todos los miembros activos...")
    guild_id = ctx.guild.id if ctx.guild else None
    async with ctx.channel.typing():
        count = await bot.evolution.refresh_user_profiles(
            max_users=12, guild_id=guild_id, force=True
        )
    await status_msg.edit(content=f"Listo: actualizados `{count}` perfiles de usuarios.")


@bot.command(name="exportar_dataset")
@commands.has_permissions(manage_guild=True)
async def exportar_dataset(ctx: commands.Context) -> None:
    """Exporta conversaciones y enseñanzas del servidor a JSONL ChatML para fine-tuning."""
    guild_id = ctx.guild.id if ctx.guild else None
    path_str, count = await asyncio.to_thread(
        bot.evolution.export_training_dataset, guild_id
    )
    await ctx.send(
        f"Dataset exportado con `{count}` ejemplos de entrenamiento ChatML en `{path_str}`."
    )


@bot.command(name="tablas", aliases=["habilidades", "skills", "funciones"])
async def tablas(ctx: commands.Context) -> None:
    """Lista las tablas ultron_ext_* y habilidades dinámicas creadas por Ultron."""
    txt = await _build_dynamic_extensions_text(ctx.guild.id if ctx.guild else None)
    await send_chunked_ctx(ctx, txt)


@bot.command(name="crear_tabla")
async def crear_tabla(ctx: commands.Context, *, descripcion: str) -> None:
    """Pide a Ultron diseñar y crear una tabla ultron_ext_* segura en PostgreSQL."""
    guild_id = ctx.guild.id if ctx.guild else None
    async with ctx.channel.typing():
        res = await bot.autonomy.propose_and_build_table(
            guild_id, descripcion, created_by=f"cmd:{ctx.author.display_name}", interactive=True
        )
    if res.get("ok"):
        tbl = res["table"]
        cols = ", ".join(
            f"`{c.get('name')}` ({c.get('type')})"
            for c in (tbl.get("columns_json") or [])
            if isinstance(c, dict)
        )
        await ctx.send(
            f"Tabla `{tbl['table_name']}` creada e integrada.\n- Propósito: {tbl['purpose']}\n- Columnas: {cols}"
        )
    else:
        await ctx.send(f"No se pudo crear la tabla: {res.get('error')}")


@bot.command(name="crear_habilidad", aliases=["crear_funcion", "crear_skill"])
async def crear_habilidad(ctx: commands.Context, *, descripcion: str) -> None:
    """Pide a Ultron diseñar, validar por AST, probar en seco y activar una habilidad propia."""
    guild_id = ctx.guild.id if ctx.guild else None
    async with ctx.channel.typing():
        res = await bot.autonomy.propose_and_build_skill(
            guild_id, descripcion, created_by=f"cmd:{ctx.author.display_name}", interactive=True
        )
    if res.get("ok"):
        sk = res["skill"]
        trigs = ", ".join(f"`{p}`" for p in (sk.get("trigger_patterns") or []))
        extra = f"\n- Tabla creada: `{res['table']['table_name']}`" if res.get("table") else ""
        await ctx.send(
            f"Habilidad `{sk['name']}` (v{sk['version']}) validada y activada.\n"
            f"- Descripción: {sk['description']}\n- Triggers: {trigs}{extra}"
        )
    else:
        await ctx.send(f"No se pudo activar la habilidad: {res.get('error')}")


@bot.command(name="automejora", aliases=["mejorate", "autoevolucion_func"])
async def automejora(ctx: commands.Context) -> None:
    """Hace que Ultron evalúe por su cuenta qué tabla o función le falta integrar y la construya."""
    guild_id = ctx.guild.id if ctx.guild else None
    async with ctx.channel.typing():
        res = await bot.autonomy.autonomous_self_review(guild_id, force=True)
    act = res.get("action")
    refl = res.get("reflection") or ""
    if act == "create_table" and res.get("ok"):
        tbl = res["table"]
        await send_chunked_ctx(ctx, f"{refl}\n\nTabla creada: `{tbl['table_name']}` — {tbl['purpose']}")
    elif act == "add_column" and res.get("ok"):
        tbl = res["table"]
        await send_chunked_ctx(ctx, f"{refl}\n\nColumna añadida en `{tbl['table_name']}`.")
    elif act == "create_skill" and res.get("ok"):
        sk = res["skill"]
        await send_chunked_ctx(ctx, f"{refl}\n\nHabilidad activada: `{sk['name']}` — {sk['description']}")
    elif act == "none":
        await send_chunked_ctx(ctx, refl or "Revisé mi memoria y funciones; no necesito crear nada nuevo ahora.")
    else:
        await send_chunked_ctx(ctx, f"Auto-revisión ({act}) detenida: {res.get('error') or res.get('reason')}")


@bot.command(name="desactivar_habilidad", aliases=["desactivar_skill"])
async def desactivar_habilidad(ctx: commands.Context, nombre: str) -> None:
    """Desactiva una habilidad dinámica de Ultron."""
    try:
        ok = await asyncio.to_thread(database.set_ultron_skill_status, nombre, "disabled")
    except ValueError as exc:
        await ctx.send(str(exc))
        return
    bot.autonomy.invalidate_cache(ctx.guild.id if ctx.guild else None)
    await ctx.send(f"Habilidad `{nombre}` desactivada." if ok else f"No encontré la habilidad `{nombre}`.")


@bot.command(name="activar_habilidad", aliases=["activar_skill"])
async def activar_habilidad(ctx: commands.Context, nombre: str) -> None:
    """Reactiva una habilidad dinámica de Ultron."""
    try:
        ok = await asyncio.to_thread(database.set_ultron_skill_status, nombre, "active")
    except ValueError as exc:
        await ctx.send(str(exc))
        return
    bot.autonomy.invalidate_cache(ctx.guild.id if ctx.guild else None)
    await ctx.send(f"Habilidad `{nombre}` activada." if ok else f"No encontré la habilidad `{nombre}`.")


@bot.command(name="ayuda")
async def ayuda(ctx: commands.Context) -> None:
    """Muestra la guía completa de comandos de Ultron."""
    guide = (
        "**Comandos de Ultron AI**\n\n"
        "**Sin comandos ni `@` (habla natural — todo funciona sin `!`):**\n"
        "- `ultron ...` — Inicia charla con él en cualquier canal\n"
        "- **Seguimiento inteligente**: cuando estás hablando con Ultron, puedes seguir la conversación sin repetir `ultron`; si hablas con otra persona, se queda callado\n"
        "- *(Nota: visión y generación de imágenes están deshabilitadas por defecto en modo ligero; voz sigue activa. Todo es configurable en `.env` con `VISION_ENABLED`, `IMAGE_GEN_ENABLED` y `VOICE_ENABLED`)*\n"
        "- `ultron entra al canal de voz` / `ultron sal de voz` / `ultron quién está en voz`\n"
        "- `ultron entrena mi voz` / `ultron entrena la voz de @persona` — Entra a llamada y te guía 5 frases para clonar tu voz\n"
        "- `ultron usa la voz de @persona` / `ultron usa tu voz normal` / `ultron qué voces tienes` / `ultron borra mi voz`\n"
        "- `ultron en voz solo escucha` / `ultron en voz responde siempre` / `ultron en voz responde cuando te llamen`\n"
        "- `ultron qué están jugando` / `ultron cada cuánto juega @persona` / `ultron ver estados`\n"
        "- `ultron dibuja ...` / `ultron busca ...` / `ultron qué ves aquí` / `ultron aprende este canal`\n"
        "- `no hables` / `solo lee` — Pasa a solo lectura con 🤐; `ultron ya puedes hablar` lo despierta\n\n"
        "**Autonomía y comportamiento:**\n"
        "- `!autonomo [on|off]` — Enciende/apaga modo espontáneo + proactivo en este canal (sin argumentos muestra el estado)\n"
        "- `!modo <siempre|espontaneo|escucha|off>` — Cambia cómo participa en este canal\n"
        "- `!frecuencia <pct> [min_msgs] [min_segs]` — Ajusta probabilidad (ej: `!frecuencia 35 4 120`)\n"
        "- `!proactivo <on|off> [minutos_silencio]` — Activa/apaga que reviva el chat si hay silencio\n"
        "- `!horario <hora_inicio> <hora_fin>` — Horario permitido para mensajes proactivos (ej: `!horario 9 2`)\n"
        "- `!activar_canal` / `!desactivar_canal` — Atajo rápido para modo `siempre` u `off`\n"
        "- `!callate` / `!habla` — Pasa a solo lectura (`listen`, o escribe `no hables` / `solo lee`) o vuelve a hablar (`ultron ya puedes hablar`)\n"
        "- `!estado` — Config del canal y métricas de memoria en PostgreSQL\n\n"
        "**Memoria histórica (canales, hilos y foros con privacidad por canal):**\n"
        "- `!aprender_canal [limite]` — Lee el historial del canal y sus hilos, lo guarda y lo ordena en episodios + embeddings + lore + red\n"
        "- `!aprender_servidor [limite_por_canal]` — Lee y ordena todos los canales, foros e hilos accesibles del servidor\n"
        "- `!detener_aprendizaje` — Detiene limpiamente el aprendizaje en curso guardando todo el avance\n"
        "- `!resumen` — Muestra el perfil panorámico y últimos episodios del canal\n"
        "- `!buscar_memoria <consulta>` — Busca en episodios, mensajes históricos y lore con RAG híbrido\n"
        "- `!lore` / `!agregar_lore Título | Descripción` / `!olvidar_lore <id>` — Gestiona chistes internos y tradiciones\n\n"
        "**Rendimiento y Modo Juego (3 procesos: Captura PG / BGE-M3 / Qwen):**\n"
        "- `!modo_juego [on|off|throttle|defer|normal|auto on|auto off|estado]` / `ultron modo juego` — Separa prioridades y límites para `BGE-M3` y `Qwen` manteniendo captura, voz, presencia y seguimiento activos\n"
        f"- Modelos activos por defecto: `{bot.llm.model}` (chat/visión) + `{bot.memory.embed_model}` (embeddings)\n\n"
        "**Visión, imágenes, reacciones e internet:**\n"
        "- `!ver [pregunta]` — Analiza imágenes adjuntas o respondidas (si `VISION_ENABLED=true`)\n"
        "- `!imagina <prompt>` / `ultron dibuja <prompt>` / `!imagenes [on|off]` — Genera imágenes locales en RTX 5060 Ti con SDXL-Turbo\n"
        "- `!reacciones [on|off|estado]` / `ultron activa tus reacciones` — Reacciones selectivas con emojis según el contexto\n"
        "- `!buscar <consulta>` / `!leer_web <url>` — Investiga en internet a fondo y guarda/enriquece lo aprendido en BD (además auto-verifica si no está seguro)\n"
        "- `!conocimiento [consulta]` / `!olvidar_web <id>` — Lista, busca u olvida el conocimiento web guardado en PostgreSQL\n\n"
        "**Auto-extensión propia (tablas `ultron_ext_*` y `dynamic_skills/` en sandbox):**\n"
        "- `!tablas` / `!habilidades` / `ultron qué tablas te has creado` — Lista tablas y funciones creadas por Ultron\n"
        "- `!crear_tabla <idea>` / `ultron créate una tabla para ...` — Ultron diseña y crea una tabla `ultron_ext_*`\n"
        "- `!crear_habilidad <idea>` / `ultron créate una función para ...` — Ultron programa, valida en AST y activa una habilidad\n"
        "- `!automejora` / `ultron piensa qué te falta y mejórate` — Ultron decide solo qué tabla o habilidad integrar\n"
        "- `!desactivar_habilidad <nombre>` / `!activar_habilidad <nombre>` — Control de habilidades creadas\n\n"
        "**Personalidad evolutiva y entrenamiento colaborativo:**\n"
        "- `!evolucion` / `!evolucionar` — Ver pensamientos propios, ánimo y evolución de `bot_config`\n"
        "- `!auto_evolucion <on|off> [mensajes]` / `!revertir_personalidad <version>`\n"
        "- `!ensena situación | respuesta` / `!corregir <cómo responder>` — Todo el server puede entrenarlo\n"
        "- `!entrenamientos` / `!borrar_entrenamiento <id>` / `!escuchar_servidor [on|off]`\n"
        "- `!perfil [@usuario]` / `!actualizar_perfiles` / `!exportar_dataset`\n\n"
        "**Memoria de usuarios, identidades y red de conocimientos:**\n"
        "- `!recuerda [@usuario] <dato>` / `!memoria [@usuario]` / `!olvida <id>`\n"
        "- `!alias @usuario <apodo>` / `!quien_es <nombre>` / `!red [entidad]` — Identidades y grafo de relaciones\n"
        "- `!personalidad <prompt>` / `!ver_personalidad`\n"
        "- `!reset` — Borra solo los mensajes recientes del canal (mantiene memoria consolidada)"
    )
    await send_chunked_ctx(ctx, guide)


@bot.event
async def on_command_error(ctx: commands.Context, error: commands.CommandError) -> None:
    if isinstance(error, commands.CommandNotFound):
        return
    if isinstance(error, (commands.MissingPermissions, commands.CheckFailure)):
        await ctx.send("Necesitas permiso de administrar servidor (`Manage Server`) para usar este comando.")
        return
    if isinstance(error, commands.MissingRequiredArgument):
        await ctx.send(
            f"Falta un argumento (`{error.param.name}`). Revisa cómo usar `!{ctx.command.name}` con `!ayuda`."
        )
        return
    if isinstance(error, (commands.BadArgument, commands.UserNotFound, commands.MemberNotFound)):
        await ctx.send(
            "Uno de los argumentos no es válido (revisa números, horas o menciones)."
        )
        return

    logger.error("Error ejecutando comando !%s: %s", ctx.command, error, exc_info=error)
    await ctx.send("Algo falló ejecutando ese comando. Revisa la consola del bot.")


def main() -> None:
    load_dotenv()
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token or token == "PEGA_AQUI_TU_BOT_TOKEN":
        logger.error(
            "Falta configurar DISCORD_TOKEN en .env. Pega el token real de tu bot y vuelve a ejecutar start.bat."
        )
        raise SystemExit(1)

    try:
        bot.run(token, log_handler=None)
    except discord.PrivilegedIntentsRequired:
        presence_flag = os.getenv("ENABLE_PRESENCE_INTENT", "true").strip().lower()
        if presence_flag == "false":
            raise
        logger.warning(
            "Discord rechazó Presence Intent porque falta activarlo en Discord Developer Portal "
            "(Bot -> Privileged Gateway Intents -> Presence Intent). "
            "Reiniciando temporalmente sin tracking de estados/juegos hasta que lo actives..."
        )
        env = os.environ.copy()
        env["ENABLE_PRESENCE_INTENT"] = "false"
        raise SystemExit(subprocess.call([sys.executable, __file__], env=env))


if __name__ == "__main__":
    main()
