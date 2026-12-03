import asyncio
import json
import logging
import os
import re
from datetime import datetime
from typing import Any

from dotenv import load_dotenv
from openai import AsyncOpenAI

import database
from memory_service import MemoryService
from ollama_client import ollama_chat

load_dotenv()

logger = logging.getLogger(__name__)

_BOT_PREFIX_RE = re.compile(
    r"^(?:\s*(?:"
    r"\[\s*(?:en\s+voz(?:\s*\([^)]*\))?|ultron|voz(?:\s+de\s+[^\]]+)?)\s*\]\s*:?\s*"
    r"|\[\s*imagen\s+generada\s*:[^\]]*\]\s*"
    r"|\[?ultron\]?\s*:\s*"
    r"))+",
    re.IGNORECASE,
)
_FAKE_USER_TURN_RE = re.compile(r"\n+\s*\[[^\]\n]{1,40}\]\s*:\s*")
_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)
_JSON_OBJECT_RE = re.compile(r"\{.*\}", re.DOTALL)


def _clean_assistant_output(raw_text: str) -> str:
    """Elimina prefijos meta y turnos falsos [Usuario]: generados por el LLM."""
    cleaned = _BOT_PREFIX_RE.sub("", (raw_text or "").strip()).strip()
    if cleaned:
        cleaned = _FAKE_USER_TURN_RE.split(cleaned, maxsplit=1)[0].strip()
    return cleaned


_FACT_QUERY_EXPANSIONS: dict[str, tuple[str, ...]] = {
    "trabaja": ("trabaj", "vago", "chamb", "oficin", "consultor", "empres", "estudi", "univers"),
    "trabajo": ("trabaj", "vago", "chamb", "oficin", "consultor", "empres"),
    "vago": ("vago", "trabaj", "chamb", "floj"),
    "estudia": ("estudi", "univers", "examen", "ciclo", "coleg", "tesis"),
    "juega": ("jueg", "jug", "dota", "valorant", "minecraft", "devil", "gamer"),
    "mascota": ("perro", "gato", "michi", "mascot"),
}


def _truncate_text(text: str, max_chars: int) -> str:
    clean = text.strip()
    if len(clean) <= max_chars:
        return clean
    return clean[: max_chars - 3].rstrip() + "..."


class LLMService:
    """Cliente asíncrono hacia Ollama con memoria profunda RAG y generación proactiva."""

    def __init__(
        self,
        base_url: str | None = None,
        model: str | None = None,
        timeout: float = 120.0,
        memory_service: MemoryService | None = None,
        web_service: Any = None,
        knowledge_graph: Any = None,
    ) -> None:
        self.base_url = base_url or os.getenv(
            "OLLAMA_BASE_URL", "http://localhost:11434/v1"
        )
        self.model = model or os.getenv(
            "OLLAMA_MODEL", "huihui_ai/qwen2.5-abliterate:14b"
        )
        self.client = AsyncOpenAI(
            base_url=self.base_url,
            api_key="ollama",
            timeout=timeout,
        )
        self._owns_memory = memory_service is None
        self.memory = memory_service or MemoryService(
            base_url=self.base_url,
            chat_model=self.model,
        )
        self.web = web_service
        self.kg = knowledge_graph
        self.num_ctx = max(4096, int(os.getenv("OLLAMA_NUM_CTX", "8192") or 8192))
        self.history_limit = max(12, int(os.getenv("CHAT_HISTORY_LIMIT", "28") or 28))
        self.chat_keep_alive = os.getenv("OLLAMA_CHAT_KEEP_ALIVE", "3m").strip() or "3m"
        self.default_vision_enabled = (
            os.getenv("VISION_ENABLED", "false").strip().lower()
            in ("1", "true", "yes", "on", "si", "sí")
        )
        self.default_image_gen_enabled = (
            os.getenv("IMAGE_GEN_ENABLED", "false").strip().lower()
            in ("1", "true", "yes", "on", "si", "sí")
        )
        self.default_voice_enabled = (
            os.getenv("VOICE_ENABLED", "true").strip().lower()
            in ("1", "true", "yes", "on", "si", "sí")
        )

    async def close(self) -> None:
        """Cierra la sesión HTTP subyacente del cliente OpenAI y memoria si aplica."""
        await self.client.close()
        if self._owns_memory:
            await self.memory.close()

    def _collect_unique_participants(
        self,
        recent_messages: list[dict[str, Any]],
        current_user_id: int | None,
        extra_user_ids: list[int] | None,
        bot_user_id: int | None,
    ) -> list[int]:
        excluded_bot_id = bot_user_id
        if excluded_bot_id is None:
            app_id_raw = os.getenv("DISCORD_APP_ID", "").strip()
            if app_id_raw.isdigit():
                excluded_bot_id = int(app_id_raw)

        participant_ids: list[int] = []
        if current_user_id is not None:
            participant_ids.append(current_user_id)
        if extra_user_ids:
            participant_ids.extend(extra_user_ids)
        for msg in recent_messages:
            uid = msg.get("discord_user_id")
            if uid is not None and msg.get("role") == "user":
                participant_ids.append(int(uid))

        return [
            uid
            for uid in dict.fromkeys(participant_ids)
            if uid is not None and uid != excluded_bot_id
        ]

    def _collect_participants_and_facts(
        self,
        recent_messages: list[dict[str, Any]],
        current_user_id: int | None,
        extra_user_ids: list[int] | None,
        bot_user_id: int | None,
        guild_id: int | None = None,
    ) -> tuple[
        list[int],
        dict[int, dict[str, Any]],
        dict[int, list[dict[str, Any]]],
        dict[int, list[str]],
    ]:
        unique_participants = self._collect_unique_participants(
            recent_messages, current_user_id, extra_user_ids, bot_user_id
        )
        facts = database.get_facts_for_users(unique_participants)
        profiles = database.get_user_profiles(unique_participants)
        aliases = database.get_aliases_for_users(unique_participants, guild_id)
        return unique_participants, profiles, facts, aliases

    @staticmethod
    def _fact_query_terms(query_text: str) -> set[str]:
        raw = re.sub(r"[^a-záéíóúñ0-9\s]", " ", (query_text or "").lower())
        terms: set[str] = set()
        for tok in raw.split():
            if len(tok) < 3:
                continue
            terms.add(tok[:6] if len(tok) >= 6 else tok)
            for key, syns in _FACT_QUERY_EXPANSIONS.items():
                if tok.startswith(key[:5]):
                    terms.update(syns)
        return terms

    @classmethod
    def _format_facts_section(
        cls,
        facts_by_user: dict[int, list[dict[str, Any]]],
        profiles_by_user: dict[int, dict[str, Any]] | None = None,
        unique_participants: list[int] | None = None,
        aliases_by_user: dict[int, list[str]] | None = None,
        query_text: str = "",
        max_chars: int = 2600,
    ) -> str:
        profiles_by_user = profiles_by_user or {}
        aliases_by_user = aliases_by_user or {}
        if not facts_by_user and not profiles_by_user and not aliases_by_user:
            return ""

        q_terms = cls._fact_query_terms(query_text)
        ordered_ids = unique_participants or list(
            dict.fromkeys(
                list(profiles_by_user.keys()) + list(facts_by_user.keys()) + list(aliases_by_user.keys())
            )
        )
        lines = [
            "Personas involucradas o mencionadas en esta conversación "
            "(PRIORIZA los Datos confirmados sobre cualquier suposición; úsalo con naturalidad sin mencionar bases de datos):"
        ]
        for uid in ordered_ids[:8]:
            prof = profiles_by_user.get(uid)
            uf = facts_by_user.get(uid) or []
            al = aliases_by_user.get(uid) or []
            if not prof and not uf and not al:
                continue

            name = (
                (prof.get("display_name") if prof else None)
                or (uf[0].get("display_name") if uf else None)
                or (uf[0].get("username") if uf else None)
                or f"Usuario {uid}"
            )
            al_filtered = [a for a in al if a.lower() != name.lower()][:4]
            header = f"{name} (alias: {', '.join(al_filtered)})" if al_filtered else name

            parts: list[str] = []
            if uf:
                def _fact_sort_key(item: dict[str, Any]) -> tuple[int, int, int]:
                    src_prio = 0 if item.get("source") in ("manual", "correction") else 1
                    f_low = (item.get("fact") or "").lower()
                    hits = sum(1 for t in q_terms if t in f_low) if q_terms else 0
                    return (src_prio, -hits, -int(item.get("id") or 0))

                sorted_facts = sorted(uf, key=_fact_sort_key)
                fact_texts: list[str] = []
                for item in sorted_facts[:12]:
                    prefix = "[confirmado] " if item.get("source") in ("manual", "correction") else ""
                    fact_texts.append(f"{prefix}{item['fact']}")
                parts.append("Datos: " + _truncate_text("; ".join(fact_texts), 750))
            if prof:
                parts.append("Perfil: " + _truncate_text(prof["personality_summary"], 220))
                if prof.get("communication_style"):
                    parts.append("Estilo: " + _truncate_text(prof["communication_style"], 100))
            lines.append(f"- {header}: {' | '.join(parts)}")

        return _truncate_text("\n".join(lines), max_chars) if len(lines) > 1 else ""

    @staticmethod
    def _format_evolution_section(
        evo_settings: dict[str, Any],
        recent_thoughts: list[dict[str, Any]],
    ) -> str:
        lines = [
            f"Tu estado mental actual (personalidad v{evo_settings.get('version', 1)}): "
            f"ánimo '{evo_settings.get('mood') or 'normal'}'."
        ]
        if evo_settings.get("slang"):
            lines.append(f"Expresiones/jerga del server que estás usando: {evo_settings['slang']}")
        if recent_thoughts:
            thoughts_txt = " / ".join(t["content"] for t in recent_thoughts[:2])
            lines.append(f"Pensamientos propios recientes: {thoughts_txt}")
        return _truncate_text("\n".join(lines), 450)

    @staticmethod
    def _format_deep_memory_sections(deep_mem: dict[str, Any]) -> list[str]:
        sections: list[str] = []

        profile = deep_mem.get("channel_profile")
        if profile and profile.get("overall_summary"):
            parts = [f"Contexto general de este canal (#{profile.get('channel_name') or profile['channel_id']}):"]
            parts.append(profile["overall_summary"])
            if profile.get("main_topics"):
                parts.append(f"Temas habituales: {profile['main_topics']}")
            if profile.get("running_jokes"):
                parts.append(f"Chistes/dinámicas frecuentes: {profile['running_jokes']}")
            sections.append(_truncate_text("\n".join(parts), 800))

        lore_items = deep_mem.get("lore") or []
        if lore_items:
            lore_lines = ["Cultura, apodos y chistes internos del servidor:"]
            for item in lore_items:
                lore_lines.append(
                    f"- [{item.get('category', 'general')}] {item['title']}: {item['description']}"
                )
            sections.append(_truncate_text("\n".join(lore_lines), 600))

        episodes = deep_mem.get("episodes") or []
        if episodes:
            ep_lines = ["Recuerdos relevantes de conversaciones pasadas del historial:"]
            for ep in episodes:
                dt = ep.get("end_time") or ep.get("start_time")
                dt_str = dt.strftime("%Y-%m-%d") if isinstance(dt, datetime) else "pasado"
                extra = f" (Claves: {ep['key_points']})" if ep.get("key_points") else ""
                ep_lines.append(f"- [{dt_str}] {ep['topic']}: {ep['summary']}{extra}")
            sections.append(_truncate_text("\n".join(ep_lines), 1100))

        taught_items = deep_mem.get("training_examples") or []
        if taught_items:
            t_lines = ["Ejemplos y estilos de respuesta que te enseñaron los usuarios del servidor:"]
            for ex in taught_items:
                by_who = ex.get("taught_by_name") or "Alguien del server"
                t_lines.append(
                    f"- ({by_who} enseñó) Si dicen '{ex['input_text']}' -> responde estilo '{ex['ideal_response']}'"
                )
            sections.append(_truncate_text("\n".join(t_lines), 600))

        web_items = deep_mem.get("web_knowledge") or []
        if web_items:
            w_lines = ["Conocimiento verificado aprendido de internet (úsalo con naturalidad si aplica):"]
            for item in web_items:
                dt = item.get("updated_at")
                dt_str = dt.strftime("%Y-%m-%d") if isinstance(dt, datetime) else "web"
                extra = f" (Claves: {item['key_facts']})" if item.get("key_facts") else ""
                w_lines.append(f"- [{dt_str}] {item['topic']}: {item['summary']}{extra}")
            sections.append(_truncate_text("\n".join(w_lines), 1100))

        return sections

    @staticmethod
    def _format_chat_history(recent_messages: list[dict[str, Any]]) -> list[dict[str, str]]:
        payload: list[dict[str, str]] = []
        for msg in recent_messages:
            role = msg.get("role", "user")
            raw_content = (msg.get("content") or "").strip()
            content = _BOT_PREFIX_RE.sub("", raw_content).strip() or raw_content
            if not content:
                continue
            if role == "user":
                author_name = msg.get("username") or "Usuario"
                payload.append({"role": "user", "content": f"[{author_name}]: {content}"})
            elif role == "assistant":
                payload.append({"role": "assistant", "content": content})
            elif role == "system":
                payload.append({"role": "system", "content": content})
        return payload

    def build_messages_payload(
        self,
        channel_id: int,
        current_user_id: int,
        extra_user_ids: list[int] | None = None,
        history_limit: int = 20,
        bot_user_id: int | None = None,
    ) -> list[dict[str, str]]:
        """Construcción síncrona básica (compatible hacia atrás) del payload."""
        system_prompt = database.get_system_prompt()
        recent_messages = database.get_recent_messages(channel_id, limit=history_limit)
        unique_ids, profiles_by_user, facts_by_user, aliases_by_user = (
            self._collect_participants_and_facts(
                recent_messages, current_user_id, extra_user_ids, bot_user_id
            )
        )
        last_user_text = next(
            (
                (m.get("content") or "").strip()
                for m in reversed(recent_messages)
                if m.get("role") == "user" and (m.get("content") or "").strip()
            ),
            "",
        )
        facts_block = self._format_facts_section(
            facts_by_user, profiles_by_user, unique_ids, aliases_by_user, query_text=last_user_text
        )
        if facts_block:
            system_prompt = f"{system_prompt}\n\n{facts_block}"

        return [{"role": "system", "content": system_prompt}] + self._format_chat_history(
            recent_messages
        )

    async def build_enriched_messages_payload(
        self,
        channel_id: int,
        guild_id: int | None,
        current_user_id: int | None,
        extra_user_ids: list[int] | None = None,
        history_limit: int | None = None,
        bot_user_id: int | None = None,
        web_context: str = "",
        live_server_context: str = "",
        voice_mode: bool = False,
        vision_enabled: bool | None = None,
        image_gen_enabled: bool | None = None,
        voice_enabled: bool | None = None,
        guild_members: list[Any] | None = None,
    ) -> list[dict[str, str]]:
        """Construye el contexto completo: núcleo + personalidad + grafo + hechos + RAG + vivo + web + chat."""
        eff_history_limit = history_limit if history_limit is not None else self.history_limit
        (
            core_identity,
            system_prompt,
            evo_settings,
            recent_thoughts,
            recent_messages,
        ) = await asyncio.gather(
            asyncio.to_thread(database.get_core_identity),
            asyncio.to_thread(database.get_system_prompt),
            asyncio.to_thread(database.get_evolution_settings),
            asyncio.to_thread(database.get_recent_thoughts, 2),
            asyncio.to_thread(database.get_recent_messages, channel_id, eff_history_limit),
        )

        inferred_guild_id = guild_id
        if inferred_guild_id is None:
            for msg in reversed(recent_messages):
                if msg.get("guild_id") is not None:
                    inferred_guild_id = int(msg["guild_id"])
                    break

        recent_user_msgs = [
            re.sub(r"\s+", " ", (msg.get("content") or "")).strip()[:280]
            for msg in recent_messages[-8:]
            if msg.get("role") == "user" and (msg.get("content") or "").strip()
        ]
        entity_scan_text = " | ".join(recent_user_msgs[-4:])

        base_participants = [
            int(uid)
            for uid in ([current_user_id] + list(extra_user_ids or []))
            if uid is not None
        ]
        if self.kg is not None and entity_scan_text:
            graph_block, expanded_extra_ids, matched_names = await asyncio.to_thread(
                self.kg.build_graph_context,
                inferred_guild_id,
                entity_scan_text,
                base_participants,
                guild_members,
                1200,
            )
        else:
            graph_block = ""
            expanded_extra_ids = extra_user_ids
            matched_names = []

        focused_parts = list(recent_user_msgs[-2:]) + matched_names[:4]
        if not focused_parts:
            focused_parts = [
                re.sub(r"\s+", " ", (msg.get("content") or "")).strip()[:220]
                for msg in recent_messages[-2:]
                if (msg.get("content") or "").strip()
            ]
        query_text = " | ".join(focused_parts)[:600]

        (unique_ids, profiles_by_user, facts_by_user, aliases_by_user), deep_mem = await asyncio.gather(
            asyncio.to_thread(
                self._collect_participants_and_facts,
                recent_messages,
                current_user_id,
                expanded_extra_ids,
                bot_user_id,
                inferred_guild_id,
            ),
            self.memory.retrieve_relevant_memory(
                channel_id=channel_id,
                guild_id=inferred_guild_id,
                query_text=query_text,
                top_episodes=4,
                top_lore=6,
                top_training=3,
                top_web=3,
            ),
        )

        extra_sections: list[str] = []
        evo_block = self._format_evolution_section(evo_settings, recent_thoughts)
        if evo_block:
            extra_sections.append(evo_block)

        extra_sections.extend(self._format_deep_memory_sections(deep_mem))

        if graph_block:
            extra_sections.append(graph_block)

        facts_block = self._format_facts_section(
            facts_by_user, profiles_by_user, unique_ids, aliases_by_user, query_text=query_text
        )
        if facts_block:
            extra_sections.append(facts_block)

        extra_sections.append(
            "Regla de coherencia y memoria: Respeta siempre los hechos confirmados (`[confirmado]`), "
            "las aclaraciones o correcciones recientes de los usuarios y la Red de Conocimientos del servidor. "
            "No te contradigas ni inventes atributos opuestos sobre un miembro."
        )

        eff_vision = self.default_vision_enabled if vision_enabled is None else vision_enabled
        eff_image_gen = (
            self.default_image_gen_enabled if image_gen_enabled is None else image_gen_enabled
        )
        eff_voice = self.default_voice_enabled if voice_enabled is None else voice_enabled

        if live_server_context and live_server_context.strip():
            if not eff_voice:
                live_header = "Estado en tiempo real del servidor (usuarios y juegos activos):\n"
            elif not eff_vision:
                live_header = (
                    "Estado en tiempo real del servidor (voz, juegos activos y transmisiones; "
                    "nota: Discord solo informa quién transmite y no entrega el video de la pantalla; "
                    "además la lectura de imágenes está deshabilitada):\n"
                )
            else:
                live_header = (
                    "Estado en tiempo real del servidor (voz, juegos activos y transmisiones; "
                    "nota: Discord solo informa quién transmite, no entrega el video de la pantalla; "
                    "si piden verla, sugiere mandar captura en texto):\n"
                )
            extra_sections.append(
                _truncate_text(
                    live_header + live_server_context.strip(),
                    1050,
                )
            )

        if not eff_vision or not eff_image_gen:
            if not eff_vision and not eff_image_gen:
                extra_sections.append(
                    "Modo ligero sin imágenes activo: solo procesas texto "
                    "(no ves imágenes adjuntas ni generas imágenes). "
                    "NUNCA escribas etiquetas falsas como [Imagen generada: ...] ni finjas ver imágenes."
                )
            elif not eff_image_gen:
                extra_sections.append(
                    "La generación de imágenes está deshabilitada: NUNCA escribas etiquetas falsas como [Imagen generada: ...]."
                )
            else:
                extra_sections.append(
                    "La lectura de imágenes está deshabilitada: solo lees texto y no puedes ver imágenes adjuntas."
                )

        if voice_mode:
            extra_sections.append(
                "Modo llamada de voz en vivo: ve directo al grano y responde de forma hablada, natural y breve (1 a 3 frases). "
                "NUNCA escribas prefijos ni etiquetas entre corchetes como [En voz], emojis ni formato markdown."
            )

        if web_context and web_context.strip():
            extra_sections.append(
                _truncate_text(
                    "Información en tiempo real de internet (úsala con naturalidad para responder con datos actualizados):\n"
                    + web_context.strip(),
                    2200,
                )
            )

        full_system_prompt = f"{core_identity}\n\n{system_prompt}"
        if extra_sections:
            full_system_prompt = full_system_prompt + "\n\n" + "\n\n".join(extra_sections)

        return [{"role": "system", "content": full_system_prompt}] + self._format_chat_history(
            recent_messages
        )

    async def generate_reply(
        self,
        channel_id: int,
        current_user_id: int,
        extra_user_ids: list[int] | None = None,
        bot_user_id: int | None = None,
        guild_id: int | None = None,
        web_context: str = "",
        live_server_context: str = "",
        voice_mode: bool = False,
        vision_enabled: bool | None = None,
        image_gen_enabled: bool | None = None,
        voice_enabled: bool | None = None,
        guild_members: list[Any] | None = None,
    ) -> str:
        """Genera una respuesta conversacional usando Ollama, memoria profunda, grafo, estado en vivo e internet."""
        messages = await self.build_enriched_messages_payload(
            channel_id=channel_id,
            guild_id=guild_id,
            current_user_id=current_user_id,
            extra_user_ids=extra_user_ids,
            history_limit=self.history_limit,
            bot_user_id=bot_user_id,
            web_context=web_context,
            live_server_context=live_server_context,
            voice_mode=voice_mode,
            vision_enabled=vision_enabled,
            image_gen_enabled=image_gen_enabled,
            voice_enabled=voice_enabled,
            guild_members=guild_members,
        )
        raw_text = await ollama_chat(
            messages,
            model=self.model,
            temperature=0.68,
            max_tokens=220 if voice_mode else 1024,
            num_ctx=self.num_ctx,
            keep_alive=self.chat_keep_alive,
            base_url=self.base_url,
        )
        cleaned = _clean_assistant_output(raw_text)
        return cleaned or "..."

    @staticmethod
    def _parse_addressed_decision(raw_text: str) -> dict[str, Any]:
        """Parsea la decisión binaria del clasificador conversacional desde JSON o texto."""
        text = (raw_text or "").strip()
        if not text:
            return {"reply": False, "reason": "empty_response"}

        cleaned = _CODE_FENCE_RE.sub("", text).strip()
        candidates = [cleaned]
        match = _JSON_OBJECT_RE.search(cleaned)
        if match:
            candidates.append(match.group(0))

        for candidate in candidates:
            try:
                parsed: Any = json.loads(candidate)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict) and "reply" in parsed:
                val = parsed["reply"]
                if isinstance(val, bool):
                    return {
                        "reply": val,
                        "reason": str(parsed.get("reason") or "").strip()[:120],
                    }
                if isinstance(val, str):
                    low = val.strip().lower()
                    if low in ("true", "si", "sí", "yes", "1"):
                        return {
                            "reply": True,
                            "reason": str(parsed.get("reason") or "").strip()[:120],
                        }
                    if low in ("false", "no", "0"):
                        return {
                            "reply": False,
                            "reason": str(parsed.get("reason") or "").strip()[:120],
                        }

        lowered = cleaned.lower()
        if re.search(r'"reply"\s*:\s*true\b|\b(?:s[ií]|true|yes)\b', lowered):
            if not re.search(r'"reply"\s*:\s*false\b|\b(?:no|false)\b', lowered):
                return {"reply": True, "reason": "fallback_yes"}
        return {"reply": False, "reason": "fallback_no"}

    async def classify_message_for_bot(
        self,
        *,
        author_name: str,
        message_content: str,
        recent_messages: list[dict[str, Any]],
        followup_active: bool,
        seconds_since_bot: float | None = None,
        same_interlocutor: bool = False,
        bot_asked_question: bool = False,
        other_members: list[str] | None = None,
    ) -> dict[str, Any]:
        """Clasifica si el último mensaje va dirigido a Ultron o continúa su conversación sin nombrarlo."""
        history_lines: list[str] = []
        for msg in recent_messages[-7:]:
            role = msg.get("role", "user")
            raw_content = (msg.get("content") or "").strip()
            cleaned = _BOT_PREFIX_RE.sub("", raw_content).strip() or raw_content
            if not cleaned:
                continue
            snippet = _truncate_text(re.sub(r"\s+", " ", cleaned), 200)
            speaker = "Ultron" if role == "assistant" else (msg.get("username") or "Usuario")
            history_lines.append(f"{speaker}: {snippet}")

        history_block = "\n".join(history_lines) if history_lines else "(sin mensajes previos)"

        if followup_active and seconds_since_bot is not None:
            followup_line = (
                f"Seguimiento activo: SÍ (Ultron habló hace {int(max(0.0, seconds_since_bot))}s; "
                f"mismo interlocutor: {'SÍ' if same_interlocutor else 'NO'}; "
                f"Ultron hizo pregunta: {'SÍ' if bot_asked_question else 'NO'})"
            )
        else:
            followup_line = "Seguimiento activo: NO (Ultron no participó recientemente)"

        others_line = (
            f"Otros humanos activos en el historial: {', '.join(other_members)}\n"
            if other_members
            else ""
        )

        system_prompt = (
            "Eres un detector de turno conversacional para Ultron, un miembro IA en un chat grupal de Discord.\n"
            "Debes decidir si el ÚLTIMO MENSAJE está dirigido a Ultron, se refiere a Ultron o continúa naturalmente "
            "la conversación en curso con Ultron SIN que hayan escrito su nombre 'Ultron'.\n\n"
            "Responde {\"reply\": true, \"reason\": \"motivo corto\"} cuando:\n"
            "1. Hay seguimiento activo (Ultron habló hace poco) y el usuario responde a lo que dijo o preguntó Ultron, "
            "le pide más detalles/otro chiste/explicación ('por qué?', 'a ver', 'cuenta otro', 'en serio?', 'explícame', "
            "'y tú?', respuestas directas a una pregunta de Ultron), o sigue el hilo directo con Ultron.\n"
            "2. Referencia indirecta a Ultron: hablan de él o le hablan en 2da/3ra persona ('el bot', 'la IA', "
            "'qué opinas', 'tú qué dices', 'dile que...', 'otra vez hablando pavadas').\n"
            "3. Pregunta o comentario claramente dirigido al bot o abierto mientras Ultron era el interlocutor activo.\n\n"
            "Responde {\"reply\": false, \"reason\": \"motivo corto\"} cuando:\n"
            "1. Es conversación entre humanos: el mensaje claramente va dirigido a otra persona del chat "
            "(coordinando partidas, pidiendo algo a un amigo, respondiendo a lo que dijo otro humano cuando Ultron no está en el hilo).\n"
            "2. Cierres o reacciones sin expectativa de respuesta ('ok', 'ya', 'bueno', 'jaja', 'nos vemos', 'voy a comer') "
            "salvo que respondan directamente a una pregunta concreta de Ultron.\n"
            "3. Si el seguimiento está INACTIVO (Ultron no habló recientemente) y el mensaje NO se refiere a Ultron/bot ni "
            "invita claramente su intervención, responde false.\n\n"
            "Responde ÚNICAMENTE con JSON válido: "
            "{\"reply\": true, \"reason\": \"motivo corto\"} o {\"reply\": false, \"reason\": \"motivo corto\"}."
        )
        user_payload = (
            f"{followup_line}\n"
            f"{others_line}"
            f"Historial reciente:\n{history_block}\n\n"
            f"ÚLTIMO MENSAJE a evaluar:\n{author_name}: {message_content[:400]}"
        )

        try:
            raw_reply = await ollama_chat(
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_payload},
                ],
                model=self.model,
                temperature=0.0,
                max_tokens=50,
                num_ctx=self.num_ctx,
                keep_alive=self.chat_keep_alive,
                timeout=15.0,
                base_url=self.base_url,
            )
            return self._parse_addressed_decision(raw_reply)
        except Exception as exc:
            logger.warning("Error en clasificador de seguimiento conversacional: %s", exc)
            return {"reply": False, "reason": "classifier_error"}

    @staticmethod
    def _parse_json_dict(raw_text: str) -> dict[str, Any] | None:
        """Extrae de forma tolerante un diccionario JSON desde una salida del LLM."""
        text = (raw_text or "").strip()
        if not text:
            return None
        cleaned = _CODE_FENCE_RE.sub("", text).strip()
        candidates = [cleaned]
        match = _JSON_OBJECT_RE.search(cleaned)
        if match:
            candidates.append(match.group(0))
        for candidate in candidates:
            try:
                parsed: Any = json.loads(candidate)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                return parsed
        return None

    async def plan_web_research(
        self,
        *,
        user_message: str,
        recent_messages: list[dict[str, Any]],
        existing_knowledge: list[dict[str, Any]],
        force_search: bool = False,
    ) -> dict[str, Any]:
        """Decide si Ultron debe buscar/verificar en internet y genera 1-2 búsquedas precisas."""
        history_lines: list[str] = []
        for msg in recent_messages[-5:]:
            role = msg.get("role", "user")
            raw_c = (msg.get("content") or "").strip()
            cleaned = _BOT_PREFIX_RE.sub("", raw_c).strip() or raw_c
            if not cleaned:
                continue
            speaker = "Ultron" if role == "assistant" else (msg.get("username") or "Usuario")
            history_lines.append(f"{speaker}: {_truncate_text(re.sub(r'\\s+', ' ', cleaned), 160)}")
        history_block = "\n".join(history_lines) if history_lines else "(sin historial previo)"

        if existing_knowledge:
            k_lines: list[str] = []
            for item in existing_knowledge[:3]:
                dt = item.get("updated_at")
                dt_str = dt.strftime("%Y-%m-%d") if isinstance(dt, datetime) else "desconocida"
                k_lines.append(
                    f"- ID #{item['id']} | tema='{item['topic']}' | actualizado={dt_str} | "
                    f"cambia_con_tiempo={bool(item.get('time_sensitive'))} | score={item.get('score', 0.0):.2f}\n"
                    f"  resumen: {_truncate_text(item.get('summary') or '', 220)}"
                )
            knowledge_block = "\n".join(k_lines)
        else:
            knowledge_block = "(ningún tema relacionado guardado aún en web_knowledge)"

        today_str = datetime.now().strftime("%Y-%m-%d")
        force_note = (
            "IMPORTANTE: El usuario PIDIÓ explícitamente buscar o preguntó algo temporal/actual. "
            "DEBES devolver should_search=true y formular 1-2 consultas de búsqueda óptimas."
            if force_search
            else (
                "Devuelve should_search=true si NO sabes la respuesta con alta seguridad, "
                "si tienes dudas de si tu conocimiento está actualizado/correcto, si el conocimiento guardado "
                "en BD falta, está incompleto o es antiguo para este tema (sobre todo si cambia con el tiempo), "
                "o si preguntan por datos técnicos, especificaciones, versiones, parches, hechos, fechas o precios.\n"
                "Devuelve should_search=false SOLO si es charla social/broma/opinión casual, o si ya existe un "
                "registro en 'Conocimiento guardado en BD' completo, actualizado y que responde exactamente la duda."
            )
        )

        system_prompt = (
            f"Eres el planificador de investigación web de Ultron. Fecha de hoy: {today_str}.\n"
            f"{force_note}\n\n"
            "Cuando should_search=true:\n"
            "- Formula 1 o 2 consultas cortas estilo Google (sin decir 'Ultron', sin relleno coloquial, "
            "resolviendo pronombres como 'esa tarjeta'/'ese parche' usando el historial reciente).\n"
            "- Define un nombre limpio de tema ('topic') para guardarlo o enriquecerlo en PostgreSQL.\n"
            "- Si el tema ya existe en 'Conocimiento guardado en BD' y toca ampliarlo o actualizarlo, "
            "pon su id numérico en 'enrich_existing_id'; si es tema nuevo, pon null.\n\n"
            "Responde ÚNICAMENTE JSON válido:\n"
            "{\n"
            "  \"should_search\": true|false,\n"
            "  \"reason\": \"motivo corto\",\n"
            "  \"topic\": \"Nombre claro del tema\",\n"
            "  \"category\": \"tech|gaming|noticias|ciencia|cultura|programacion|general\",\n"
            "  \"time_sensitive\": true|false,\n"
            "  \"news\": true|false,\n"
            "  \"queries\": [\"consulta 1\", \"consulta 2 opcional\"],\n"
            "  \"enrich_existing_id\": null\n"
            "}"
        )
        user_payload = (
            f"Conocimiento guardado en BD:\n{knowledge_block}\n\n"
            f"Historial reciente:\n{history_block}\n\n"
            f"Mensaje actual del usuario:\n{user_message[:500]}"
        )

        fallback_q = re.sub(r"\s+", " ", user_message or "").strip()[:140]
        try:
            raw_plan = await ollama_chat(
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_payload},
                ],
                model=self.model,
                temperature=0.0,
                max_tokens=200,
                num_ctx=self.num_ctx,
                keep_alive=self.chat_keep_alive,
                timeout=20.0,
                base_url=self.base_url,
            )
            parsed = self._parse_json_dict(raw_plan)
        except Exception as exc:
            logger.warning("Error en plan_web_research: %s", exc)
            parsed = None

        if not parsed:
            return {
                "should_search": bool(force_search),
                "reason": "planner_fallback",
                "topic": fallback_q[:100] or "Consulta web",
                "category": "general",
                "time_sensitive": bool(force_search),
                "news": False,
                "queries": [fallback_q] if (force_search and fallback_q) else [],
                "enrich_existing_id": None,
            }

        should_search = bool(parsed.get("should_search")) or bool(force_search)
        raw_queries = parsed.get("queries")
        queries: list[str] = []
        if isinstance(raw_queries, list):
            for q in raw_queries:
                if isinstance(q, str) and q.strip():
                    queries.append(re.sub(r"\s+", " ", q).strip()[:160])
        if should_search and not queries and fallback_q:
            queries = [fallback_q]

        enrich_id_raw = parsed.get("enrich_existing_id")
        enrich_id = int(enrich_id_raw) if isinstance(enrich_id_raw, int) else None

        return {
            "should_search": should_search,
            "reason": str(parsed.get("reason") or "").strip()[:120],
            "topic": re.sub(r"\s+", " ", str(parsed.get("topic") or fallback_q)).strip()[:140] or "Consulta web",
            "category": re.sub(r"\s+", " ", str(parsed.get("category") or "general")).strip().lower()[:40],
            "time_sensitive": bool(parsed.get("time_sensitive")),
            "news": bool(parsed.get("news")),
            "queries": queries[:2],
            "enrich_existing_id": enrich_id,
        }

    async def distill_and_save_web_knowledge(
        self,
        *,
        guild_id: int | None,
        topic: str,
        user_question: str,
        research_data: dict[str, Any],
        existing_entry: dict[str, Any] | None = None,
        category: str = "general",
        time_sensitive: bool = False,
    ) -> dict[str, Any] | None:
        """Sintetiza hallazgos web verificados y los guarda/enriquece en PostgreSQL."""
        distill_ctx = (research_data.get("distill_context") or "").strip()
        if not distill_ctx:
            return None

        prev_block = "(tema nuevo sin conocimiento previo en BD)"
        if existing_entry:
            prev_dt = existing_entry.get("updated_at")
            prev_dt_str = prev_dt.strftime("%Y-%m-%d") if isinstance(prev_dt, datetime) else "previo"
            prev_block = (
                f"Tema previo ID #{existing_entry.get('id')} (actualizado {prev_dt_str}): {existing_entry.get('topic')}\n"
                f"Resumen anterior: {existing_entry.get('summary')}\n"
                f"Claves anteriores: {existing_entry.get('key_facts') or '(ninguna)'}"
            )

        system_prompt = (
            "Eres un curador técnico de base de conocimientos para Ultron.\n"
            "Con base EXCLUSIVAMENTE en las fuentes web entregadas (y fusionando lo válido del conocimiento previo si existe), "
            "destila información verificada, precisa y útil para futuras consultas.\n"
            "Reglas estrictas:\n"
            "- NUNCA inventes datos, cifras, fechas ni especificaciones que no aparezcan en las fuentes.\n"
            "- Si hay conocimiento previo, combínalo y ENRIQUÉCELO con los datos nuevos (reemplaza lo desactualizado).\n"
            "- Si los resultados están vacíos, bloqueados o no aportan nada fiable, pon useful=false.\n"
            "- Escribe 'summary' claro y denso en español (2 a 5 frases) y 'key_facts' con datos clave separados por ' | '.\n\n"
            "Responde ÚNICAMENTE con JSON válido:\n"
            "{\n"
            "  \"useful\": true|false,\n"
            "  \"topic\": \"Nombre canónico del tema\",\n"
            "  \"category\": \"tech|gaming|noticias|ciencia|cultura|programacion|general\",\n"
            "  \"summary\": \"Resumen verificado\",\n"
            "  \"key_facts\": \"Dato 1 | Dato 2 | Dato 3\",\n"
            "  \"time_sensitive\": true|false,\n"
            "  \"confidence\": 0.85\n"
            "}"
        )
        user_payload = (
            f"Tema sugerido: {topic}\n"
            f"Categoría sugerida: {category}\n"
            f"Pregunta original: {user_question[:300]}\n\n"
            f"Conocimiento previo en BD:\n{prev_block}\n\n"
            f"Fuentes web recuperadas:\n{distill_ctx}"
        )

        try:
            raw_distill = await ollama_chat(
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_payload},
                ],
                model=self.model,
                temperature=0.1,
                max_tokens=450,
                num_ctx=self.num_ctx,
                keep_alive=self.chat_keep_alive,
                timeout=35.0,
                base_url=self.base_url,
            )
            parsed = self._parse_json_dict(raw_distill)
        except Exception as exc:
            logger.warning("Error destilando conocimiento web para '%s': %s", topic, exc)
            return None

        if not parsed or not parsed.get("useful"):
            return None

        final_topic = re.sub(r"\s+", " ", str(parsed.get("topic") or topic)).strip()[:160] or topic[:160]
        final_summary = re.sub(r"\s+", " ", str(parsed.get("summary") or "")).strip()[:2000]
        if len(final_summary) < 25:
            return None
        final_facts = re.sub(r"\s+", " ", str(parsed.get("key_facts") or "")).strip()[:1200]
        final_cat = re.sub(r"\s+", " ", str(parsed.get("category") or category)).strip().lower()[:40] or "general"
        final_ts = bool(parsed.get("time_sensitive")) if "time_sensitive" in parsed else bool(time_sensitive)
        try:
            final_conf = float(parsed.get("confidence", 0.85))
        except (TypeError, ValueError):
            final_conf = 0.85

        existing_id = int(existing_entry["id"]) if existing_entry and existing_entry.get("id") else None
        if existing_id is None:
            near_matches = await self.memory.retrieve_web_knowledge(
                guild_id, f"{final_topic} {final_summary}", top_k=1, min_score=0.72
            )
            if near_matches:
                existing_id = int(near_matches[0]["id"])
                prev_for_merge = near_matches[0]
                if prev_for_merge.get("summary") and prev_for_merge["summary"] not in final_summary:
                    logger.info(
                        "[WebKnowledge] Enriqueciendo tema cercano existente #%s ('%s')",
                        existing_id,
                        prev_for_merge.get("topic"),
                    )

        emb_text = f"{final_topic}: {final_summary} {final_facts}".strip()
        emb_bytes, emb_dim = await self.memory.get_embedding(emb_text)

        saved = await asyncio.to_thread(
            database.upsert_web_knowledge,
            guild_id=guild_id,
            topic=final_topic,
            summary=final_summary,
            key_facts=final_facts or None,
            source_urls=list(research_data.get("source_urls") or []),
            queries_used=list(research_data.get("queries") or []),
            category=final_cat,
            time_sensitive=final_ts,
            confidence=final_conf,
            embedding=emb_bytes,
            embedding_dim=emb_dim,
            existing_id=existing_id,
        )
        logger.info(
            "[WebKnowledge] Guardado #%s '%s' (enriquecimientos=%s, fuentes=%d)",
            saved.get("id"),
            saved.get("topic"),
            saved.get("times_enriched"),
            len(saved.get("source_urls") or []),
        )
        return saved

    async def research_and_learn(
        self,
        *,
        user_message: str,
        channel_id: int | None,
        guild_id: int | None,
        urls: list[str] | None = None,
        force_search: bool = False,
        explicit_news: bool = False,
    ) -> str:
        """Investiga en internet cuando hace falta o hay dudas, aprende en BD y devuelve contexto."""
        if self.web is None or not self.web.enabled:
            return ""

        clean_urls = list(urls or [])
        if not force_search and not clean_urls:
            if not getattr(self.web, "auto_verify_enabled", True):
                return ""
            if not self.web.might_need_web_verification(user_message):
                return ""

        recent_task = (
            asyncio.to_thread(database.get_recent_messages, channel_id, 6)
            if channel_id is not None
            else asyncio.sleep(0, result=[])
        )
        existing_task = self.memory.retrieve_web_knowledge(
            guild_id, user_message, top_k=3, min_score=0.28
        )
        recent_msgs, existing_k = await asyncio.gather(recent_task, existing_task)

        if clean_urls and not force_search:
            research_data = await self.web.deep_research(
                [], urls=clean_urls, news=explicit_news, max_pages_to_read=2
            )
            if not research_data.get("distill_context"):
                return ""
            topic_hint = (
                research_data["pages"][0]["title"]
                if research_data.get("pages")
                else "Lectura web"
            )
            saved = await self.distill_and_save_web_knowledge(
                guild_id=guild_id,
                topic=topic_hint,
                user_question=user_message,
                research_data=research_data,
                existing_entry=None,
                category="general",
                time_sensitive=False,
            )
        else:
            plan = await self.plan_web_research(
                user_message=user_message,
                recent_messages=recent_msgs,
                existing_knowledge=existing_k,
                force_search=force_search,
            )
            if not plan.get("should_search"):
                return ""

            logger.info(
                "[WebResearch] Investigando (%s): queries=%s",
                plan.get("reason") or "auto",
                plan.get("queries"),
            )
            research_data = await self.web.deep_research(
                plan.get("queries") or [user_message],
                urls=clean_urls,
                news=bool(explicit_news or plan.get("news")),
                max_results_per_query=5,
                max_pages_to_read=2,
            )
            if not research_data.get("distill_context"):
                return ""

            existing_entry = None
            target_eid = plan.get("enrich_existing_id")
            if target_eid is not None:
                for cand in existing_k:
                    if int(cand.get("id") or 0) == int(target_eid):
                        existing_entry = cand
                        break
                if existing_entry is None:
                    existing_entry = await asyncio.to_thread(
                        database.get_web_knowledge_by_id, int(target_eid)
                    )

            saved = await self.distill_and_save_web_knowledge(
                guild_id=guild_id,
                topic=plan.get("topic") or user_message[:100],
                user_question=user_message,
                research_data=research_data,
                existing_entry=existing_entry,
                category=plan.get("category") or "general",
                time_sensitive=bool(plan.get("time_sensitive")),
            )

        reply_ctx = (research_data.get("reply_context") or "").strip()
        if saved and saved.get("summary"):
            parts = [
                f"[Síntesis verificada y guardada - {saved['topic']}]: {saved['summary']}"
            ]
            if saved.get("key_facts"):
                parts.append(f"Datos clave: {saved['key_facts']}")
            if reply_ctx:
                parts.append(reply_ctx)
            return "\n\n".join(parts)[:2500]
        return reply_ctx[:2400]

    async def generate_proactive_message(
        self,
        channel_id: int,
        guild_id: int | None,
        channel_name: str = "",
        bot_user_id: int | None = None,
    ) -> str:
        """Genera una intervención espontánea para iniciar o revivir charla tras un silencio."""
        messages = await self.build_enriched_messages_payload(
            channel_id=channel_id,
            guild_id=guild_id,
            current_user_id=None,
            extra_user_ids=None,
            history_limit=12,
            bot_user_id=bot_user_id,
        )
        channel_label = f"#{channel_name}" if channel_name else "este canal"
        messages.append(
            {
                "role": "system",
                "content": (
                    f"El chat en {channel_label} lleva un rato tranquilo sin mensajes nuevos. "
                    "Inicia conversación por tu cuenta con un comentario corto, natural, sarcástico o ingenioso "
                    "(máximo 1 a 3 frases): puedes retomar algo pendiente del historial, tirar una broma sobre "
                    "algún chiste interno del grupo o preguntar qué están haciendo. "
                    "NO menciones cuántos minutos u horas pasaron en silencio ni digas que eres proactivo. "
                    "Escribe solo el mensaje directo para enviar al canal."
                ),
            }
        )
        raw_text = await ollama_chat(
            messages,
            model=self.model,
            temperature=0.78,
            max_tokens=220,
            num_ctx=self.num_ctx,
            keep_alive=self.chat_keep_alive,
            base_url=self.base_url,
        )
        cleaned = _clean_assistant_output(raw_text)
        return cleaned or "¿Y bien? ¿Todos vivos o ya los reemplazó una tostadora?"

    async def extract_and_save_facts(
        self,
        discord_user_id: int,
        display_name: str,
        message_content: str,
        existing_facts: list[str] | None = None,
        guild_id: int | None = None,
        guild_members: list[Any] | None = None,
    ) -> list[int]:
        """Extrae hechos (para autor o terceros), apodos y relaciones del Knowledge Graph en una sola llamada."""
        text = re.sub(r"\s+", " ", message_content).strip()
        if len(text) < 12:
            return []

        try:
            roster: list[dict[str, Any]] = []
            mentioned_users_info: dict[int, list[str]] = {}
            target_lookup_ids = [int(discord_user_id)]

            if self.kg is not None:
                roster = await asyncio.to_thread(
                    self.kg.get_compact_member_roster, guild_id, guild_members, 25
                )
                ent = await asyncio.to_thread(
                    self.kg.resolve_entities_in_text, guild_id, text, guild_members
                )
                for uid in ent.get("user_ids") or []:
                    if int(uid) not in target_lookup_ids:
                        target_lookup_ids.append(int(uid))

            if existing_facts is None:
                facts_map = await asyncio.to_thread(
                    database.get_facts_for_users, target_lookup_ids
                )
                existing_facts = [r["fact"] for r in (facts_map.get(int(discord_user_id)) or [])]
                for uid in target_lookup_ids:
                    if uid != int(discord_user_id) and facts_map.get(uid):
                        u_rows = facts_map[uid]
                        u_name = u_rows[0].get("display_name") or str(uid)
                        mentioned_users_info[uid] = [
                            f"{u_name}: {r['fact']}" for r in u_rows[-8:]
                        ]
            existing_block_parts = [
                f"{display_name}: {fact}" for fact in (existing_facts or [])[-12:]
            ]
            for extra_lines in mentioned_users_info.values():
                existing_block_parts.extend(extra_lines)
            existing_block = (
                "\n".join(f"- {ln}" for ln in existing_block_parts)
                if existing_block_parts
                else "(ninguno)"
            )

            roster_lines: list[str] = []
            for r in roster[:25]:
                al = r.get("aliases") or []
                al_txt = f" (alias: {', '.join(al)})" if al else ""
                roster_lines.append(f"- {r['display_name']}{al_txt}")
            roster_block = "\n".join(roster_lines) if roster_lines else f"- {display_name}"

            extractor_prompt = (
                "Eres el curador de memoria y red de conocimientos de Ultron en Discord.\n"
                "Analiza el mensaje nuevo y extrae SOLO información duradera y real sobre miembros del servidor, "
                "sus apodos/nombres reales ('quién es quién') y relaciones en el grafo.\n\n"
                "Reglas estrictas:\n"
                "- Si el autor habla de OTRO miembro (ej. 'piero es vago', 'a sebas le dicen 2SxNT'), "
                "atribuye el 'fact' al miembro correcto usando su 'display_name' de la Lista de miembros "
                "(o 'author' si habla de sí mismo).\n"
                "- Si el autor está corrigiendo un error o insistiendo con firmeza ('no trabaja, es vago', "
                "'no lo olvides'), marca 'is_correction': true y pon en 'contradicts' relaciones opuestas "
                "(ej. si es 'es_vago' o 'no_trabaja', contradicts: ['trabaja']).\n"
                "- NO guardes saludos, insultos vacíos, preguntas sueltas ni obviedades ni repitas lo ya guardado.\n"
                "- Si no hay nada duradero que guardar, deja las listas vacías [].\n"
                "- Responde ÚNICAMENTE con JSON válido:\n"
                "{\n"
                '  "facts": [{"target": "author|DisplayName", "fact": "dato en 3ra persona", "is_correction": false}],\n'
                '  "aliases": [{"target": "DisplayName", "alias": "apodo o nombre real", "type": "real_name|nickname"}],\n'
                '  "relations": [{"source": "Entidad1", "relation": "verbo_o_estado", "target": "Entidad2", "is_correction": false, "contradicts": []}]\n'
                "}"
            )
            user_payload = (
                f"Autor del mensaje: {display_name}\n"
                f"Lista de miembros conocidos:\n{roster_block}\n\n"
                f"Datos ya guardados:\n{existing_block}\n\n"
                f"Mensaje nuevo:\n{text}"
            )

            raw_reply = await ollama_chat(
                [
                    {"role": "system", "content": extractor_prompt},
                    {"role": "user", "content": user_payload},
                ],
                model=self.model,
                temperature=0.1,
                max_tokens=420,
                num_ctx=self.num_ctx,
                keep_alive=self.chat_keep_alive,
                timeout=45.0,
                base_url=self.base_url,
            )
            parsed = self._parse_json_dict(raw_reply)
            if not parsed:
                return []

            def _resolve_target(t_str: str) -> tuple[int, str]:
                clean_t = (t_str or "").strip()
                if not clean_t or clean_t.lower() in ("author", "autor", "el autor", display_name.lower()):
                    return int(discord_user_id), display_name
                if self.kg is not None:
                    matched = self.kg.resolve_single_user(guild_id, clean_t, guild_members)
                    if matched is not None:
                        return int(matched["discord_user_id"]), str(
                            matched.get("display_name") or matched.get("username") or clean_t
                        )
                return int(discord_user_id), display_name

            inserted_ids: list[int] = []
            kg_dirty = False

            raw_facts = parsed.get("facts")
            if isinstance(raw_facts, list):
                for item in raw_facts[:4]:
                    if isinstance(item, str):
                        fact_str = re.sub(r"\s+", " ", item).strip()
                        if 4 <= len(fact_str) <= 240:
                            fid = await asyncio.to_thread(
                                database.add_user_fact, int(discord_user_id), fact_str, "auto"
                            )
                            if fid is not None:
                                inserted_ids.append(fid)
                    elif isinstance(item, dict):
                        fact_str = re.sub(r"\s+", " ", str(item.get("fact") or "")).strip()
                        if not (4 <= len(fact_str) <= 240):
                            continue
                        t_uid, t_name = _resolve_target(str(item.get("target") or "author"))
                        src_lbl = "correction" if item.get("is_correction") else "auto"
                        fid = await asyncio.to_thread(
                            database.add_user_fact, t_uid, fact_str, src_lbl
                        )
                        if fid is not None:
                            inserted_ids.append(fid)
                        if item.get("is_correction"):
                            # Asegura nodo persona actualizado
                            await asyncio.to_thread(
                                database.upsert_kg_node, guild_id, t_name, "person", t_uid, None, None
                            )
                            kg_dirty = True

            raw_aliases = parsed.get("aliases")
            if isinstance(raw_aliases, list):
                for al_item in raw_aliases[:3]:
                    if not isinstance(al_item, dict):
                        continue
                    alias_val = str(al_item.get("alias") or "").strip()
                    target_raw = str(al_item.get("target") or "").strip()
                    if not alias_val or len(alias_val) < 2:
                        continue
                    if not target_raw or target_raw.lower() in ("author", "autor"):
                        t_uid, t_name = int(discord_user_id), display_name
                    elif self.kg is not None:
                        matched = await asyncio.to_thread(
                            self.kg.resolve_single_user, guild_id, target_raw, guild_members
                        )
                        if matched is None:
                            continue
                        t_uid = int(matched["discord_user_id"])
                        t_name = str(matched.get("display_name") or target_raw)
                    else:
                        continue
                    await asyncio.to_thread(
                        database.upsert_kg_node, guild_id, t_name, "person", t_uid, None, None
                    )
                    al_type = str(al_item.get("type") or "nickname")
                    saved_al = await asyncio.to_thread(
                        database.add_user_alias, guild_id, t_uid, alias_val, al_type, "auto"
                    )
                    if saved_al is not None:
                        kg_dirty = True

            raw_rels = parsed.get("relations")
            if isinstance(raw_rels, list):
                for rel_item in raw_rels[:4]:
                    if not isinstance(rel_item, dict):
                        continue
                    src_raw = re.sub(r"\s+", " ", str(rel_item.get("source") or "")).strip()
                    rel_raw = re.sub(r"\s+", " ", str(rel_item.get("relation") or "")).strip()
                    tgt_raw = re.sub(r"\s+", " ", str(rel_item.get("target") or "")).strip()
                    if not src_raw or not rel_raw or not tgt_raw:
                        continue
                    src_uid = None
                    src_name = src_raw
                    tgt_uid = None
                    tgt_name = tgt_raw
                    if self.kg is not None:
                        if src_raw.lower() in ("author", "autor", display_name.lower()):
                            src_uid, src_name = int(discord_user_id), display_name
                        else:
                            m_src = self.kg.resolve_single_user(guild_id, src_raw, guild_members)
                            if m_src is not None:
                                src_uid = int(m_src["discord_user_id"])
                                src_name = str(m_src.get("display_name") or src_raw)
                        m_tgt = self.kg.resolve_single_user(guild_id, tgt_raw, guild_members)
                        if m_tgt is not None:
                            tgt_uid = int(m_tgt["discord_user_id"])
                            tgt_name = str(m_tgt.get("display_name") or tgt_raw)
                    is_corr = bool(rel_item.get("is_correction"))
                    contras = rel_item.get("contradicts") if isinstance(rel_item.get("contradicts"), list) else None
                    await asyncio.to_thread(
                        database.upsert_kg_edge,
                        guild_id,
                        src_name,
                        rel_raw,
                        tgt_name,
                        source_type="person" if src_uid else "concept",
                        target_type="person" if tgt_uid else "concept",
                        source_user_id=src_uid,
                        target_user_id=tgt_uid,
                        evidence=text[:240],
                        confidence=0.95 if is_corr else 0.85,
                        source="correction" if is_corr else "auto",
                        contradicts_relations=contras,
                    )
                    kg_dirty = True

            if kg_dirty and self.kg is not None:
                self.kg.invalidate_cache(guild_id)

            if inserted_ids or kg_dirty:
                logger.info(
                    "Curación unificada (%s): facts=%s, kg_updated=%s",
                    display_name,
                    inserted_ids,
                    kg_dirty,
                )
            return inserted_ids
        except Exception as exc:
            logger.warning(
                "No se pudieron extraer hechos/grafo automáticos para %s: %s",
                discord_user_id,
                exc,
            )
            return []

    async def health_check_spanish(self) -> str:
        """Ejecuta una prueba rápida en español contra Ollama para verificar conectividad y GPU."""
        return await ollama_chat(
            [
                {
                    "role": "system",
                    "content": "Eres Ultron, un amigo sarcástico pero leal. Responde en español en 2 líneas.",
                },
                {
                    "role": "user",
                    "content": "¿Todo listo para dominar este servidor de Discord hoy?",
                },
            ],
            model=self.model,
            temperature=0.7,
            max_tokens=150,
            num_ctx=self.num_ctx,
            keep_alive=self.chat_keep_alive,
            base_url=self.base_url,
        )


async def _main() -> None:
    service = LLMService()
    try:
        print(f"Modelo chat configurado: {service.model}")
        print(f"Modelo embeddings configurado: {service.memory.embed_model}")
        print(f"Endpoint Ollama: {service.base_url}")
        reply = await service.health_check_spanish()
        print("Respuesta en español de prueba:")
        print(reply)
    finally:
        await service.close()


if __name__ == "__main__":
    asyncio.run(_main())
