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
    ) -> tuple[list[int], dict[int, dict[str, Any]], dict[int, list[dict[str, Any]]]]:
        unique_participants = self._collect_unique_participants(
            recent_messages, current_user_id, extra_user_ids, bot_user_id
        )
        facts = database.get_facts_for_users(unique_participants)
        profiles = database.get_user_profiles(unique_participants)
        return unique_participants, profiles, facts

    @staticmethod
    def _format_facts_section(
        facts_by_user: dict[int, list[dict[str, Any]]],
        profiles_by_user: dict[int, dict[str, Any]] | None = None,
        unique_participants: list[int] | None = None,
    ) -> str:
        profiles_by_user = profiles_by_user or {}
        if not facts_by_user and not profiles_by_user:
            return ""

        ordered_ids = unique_participants or list(
            dict.fromkeys(list(profiles_by_user.keys()) + list(facts_by_user.keys()))
        )
        lines = [
            "Personas presentes en esta conversación "
            "(úsalo con naturalidad sin mencionar bases de datos):"
        ]
        for uid in ordered_ids:
            prof = profiles_by_user.get(uid)
            uf = facts_by_user.get(uid) or []
            if not prof and not uf:
                continue

            name = (
                (prof.get("display_name") if prof else None)
                or (uf[0].get("display_name") if uf else None)
                or (uf[0].get("username") if uf else None)
                or f"Usuario {uid}"
            )
            parts: list[str] = []
            if prof:
                parts.append(prof["personality_summary"])
                if prof.get("communication_style"):
                    parts.append(f"Estilo: {prof['communication_style']}")
                if prof.get("relationship_with_ultron"):
                    parts.append(f"Dinámica contigo: {prof['relationship_with_ultron']}")
            if uf:
                parts.append("Datos: " + "; ".join(item["fact"] for item in uf))
            lines.append(f"- {name}: {' | '.join(parts)}")

        return _truncate_text("\n".join(lines), 900) if len(lines) > 1 else ""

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
        unique_ids, profiles_by_user, facts_by_user = self._collect_participants_and_facts(
            recent_messages, current_user_id, extra_user_ids, bot_user_id
        )
        facts_block = self._format_facts_section(facts_by_user, profiles_by_user, unique_ids)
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
        history_limit: int = 20,
        bot_user_id: int | None = None,
        web_context: str = "",
        live_server_context: str = "",
        voice_mode: bool = False,
    ) -> list[dict[str, str]]:
        """Construye el contexto completo: núcleo + personalidad evolutiva + pensamientos + RAG + vivo + web + chat."""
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
            asyncio.to_thread(database.get_recent_messages, channel_id, history_limit),
        )

        inferred_guild_id = guild_id
        if inferred_guild_id is None:
            for msg in reversed(recent_messages):
                if msg.get("guild_id") is not None:
                    inferred_guild_id = int(msg["guild_id"])
                    break

        query_parts = [
            (msg.get("content") or "").strip()
            for msg in recent_messages[-4:]
            if (msg.get("content") or "").strip()
        ]
        query_text = " | ".join(query_parts)

        (unique_ids, profiles_by_user, facts_by_user), deep_mem = await asyncio.gather(
            asyncio.to_thread(
                self._collect_participants_and_facts,
                recent_messages,
                current_user_id,
                extra_user_ids,
                bot_user_id,
            ),
            self.memory.retrieve_relevant_memory(
                channel_id=channel_id,
                guild_id=inferred_guild_id,
                query_text=query_text,
                top_episodes=3,
                top_lore=5,
                top_training=3,
            ),
        )

        extra_sections: list[str] = []
        evo_block = self._format_evolution_section(evo_settings, recent_thoughts)
        if evo_block:
            extra_sections.append(evo_block)

        extra_sections.extend(self._format_deep_memory_sections(deep_mem))

        facts_block = self._format_facts_section(facts_by_user, profiles_by_user, unique_ids)
        if facts_block:
            extra_sections.append(facts_block)

        if live_server_context and live_server_context.strip():
            extra_sections.append(
                _truncate_text(
                    "Estado en tiempo real del servidor (voz, juegos activos y transmisiones; "
                    "nota: Discord solo informa quién transmite, no entrega el video de la pantalla; si piden verla, sugiere mandar captura en texto):\n"
                    + live_server_context.strip(),
                    1050,
                )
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
    ) -> str:
        """Genera una respuesta conversacional usando Ollama, memoria profunda, estado en vivo e internet."""
        messages = await self.build_enriched_messages_payload(
            channel_id=channel_id,
            guild_id=guild_id,
            current_user_id=current_user_id,
            extra_user_ids=extra_user_ids,
            history_limit=20,
            bot_user_id=bot_user_id,
            web_context=web_context,
            live_server_context=live_server_context,
            voice_mode=voice_mode,
        )
        response = await self.client.chat.completions.create(
            model=self.model,
            messages=messages,
            temperature=0.8,
            max_tokens=220 if voice_mode else 1024,
        )
        raw_text = (response.choices[0].message.content or "").strip()
        cleaned = _clean_assistant_output(raw_text)
        return cleaned or "..."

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
        response = await self.client.chat.completions.create(
            model=self.model,
            messages=messages,
            temperature=0.88,
            max_tokens=220,
        )
        raw_text = (response.choices[0].message.content or "").strip()
        cleaned = _clean_assistant_output(raw_text)
        return cleaned or "¿Y bien? ¿Todos vivos o ya los reemplazó una tostadora?"

    @staticmethod
    def _parse_facts_json(raw_text: str) -> list[str]:
        """Extrae la lista de hechos desde una respuesta JSON tolerante del LLM."""
        text = raw_text.strip()
        if not text:
            return []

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
            if isinstance(parsed, dict) and isinstance(parsed.get("facts"), list):
                results: list[str] = []
                for item in parsed["facts"]:
                    if isinstance(item, str):
                        fact_str = re.sub(r"\s+", " ", item).strip()
                        if 4 <= len(fact_str) <= 240:
                            results.append(fact_str)
                return results[:3]
        return []

    async def extract_and_save_facts(
        self,
        discord_user_id: int,
        display_name: str,
        message_content: str,
        existing_facts: list[str] | None = None,
    ) -> list[int]:
        """Extrae en segundo plano hechos duraderos de un mensaje y los guarda sin duplicar."""
        text = re.sub(r"\s+", " ", message_content).strip()
        if len(text) < 12:
            return []

        try:
            if existing_facts is None:
                rows = await asyncio.to_thread(database.get_user_facts, discord_user_id)
                existing_facts = [row["fact"] for row in rows]

            existing_block = (
                "\n".join(f"- {fact}" for fact in existing_facts)
                if existing_facts
                else "(ninguno)"
            )
            extractor_prompt = (
                "Eres un extractor silencioso de memoria a largo plazo para un bot de Discord. "
                "Analiza el mensaje del usuario y extrae entre 0 y 3 datos personales duraderos "
                "y concretos sobre ese usuario (gustos, hobbies, juegos, música, trabajo/estudios, "
                "mascotas, apodos, país/ciudad, chistes internos recurrentes o preferencias claras).\n"
                "Reglas estrictas:\n"
                "- NO guardes saludos, opiniones pasajeras sobre el clima, preguntas sueltas ni obviedades.\n"
                "- NO repitas nada equivalente a lo que ya figura en 'Datos ya guardados'.\n"
                "- Escribe cada dato en español, breve y en tercera persona "
                "(ejemplo: 'Le gusta jugar Elden Ring' o 'Tiene un gato llamado Michi').\n"
                "- Si no hay nada relevante que valga la pena recordar a futuro, devuelve {\"facts\": []}.\n"
                "- Responde ÚNICAMENTE con JSON válido en formato {\"facts\": [\"...\"]}."
            )
            user_payload = (
                f"Usuario: {display_name}\n"
                f"Datos ya guardados:\n{existing_block}\n\n"
                f"Mensaje nuevo:\n{text}"
            )

            response = await self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": extractor_prompt},
                    {"role": "user", "content": user_payload},
                ],
                temperature=0.1,
                max_tokens=256,
            )
            raw_reply = response.choices[0].message.content or ""
            extracted = self._parse_facts_json(raw_reply)
            if not extracted:
                return []

            inserted_ids: list[int] = []
            for fact in extracted:
                fact_id = await asyncio.to_thread(
                    database.add_user_fact,
                    discord_user_id,
                    fact,
                    "auto",
                )
                if fact_id is not None:
                    inserted_ids.append(fact_id)

            if inserted_ids:
                logger.info(
                    "Guardados %d hechos automáticos para %s (%s): %s",
                    len(inserted_ids),
                    display_name,
                    discord_user_id,
                    inserted_ids,
                )
            return inserted_ids
        except Exception as exc:
            logger.warning(
                "No se pudieron extraer hechos automáticos para %s: %s",
                discord_user_id,
                exc,
            )
            return []

    async def health_check_spanish(self) -> str:
        """Ejecuta una prueba rápida en español contra Ollama para verificar conectividad y GPU."""
        response = await self.client.chat.completions.create(
            model=self.model,
            messages=[
                {
                    "role": "system",
                    "content": "Eres Ultron, un amigo sarcástico pero leal. Responde en español en 2 líneas.",
                },
                {
                    "role": "user",
                    "content": "¿Todo listo para dominar este servidor de Discord hoy?",
                },
            ],
            temperature=0.7,
            max_tokens=150,
        )
        return (response.choices[0].message.content or "").strip()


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
