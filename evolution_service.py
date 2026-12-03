import asyncio
import json
import logging
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from openai import AsyncOpenAI

import database
from ollama_client import ollama_chat

load_dotenv()

logger = logging.getLogger(__name__)

_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)
_JSON_OBJECT_RE = re.compile(r"\{.*\}", re.DOTALL)


def _parse_json_object(raw_text: str) -> dict[str, Any] | None:
    text = (raw_text or "").strip()
    if not text:
        return None
    cleaned = _CODE_FENCE_RE.sub("", text).strip()
    candidates = [cleaned]
    match = _JSON_OBJECT_RE.search(cleaned)
    if match:
        candidates.append(match.group(0))
    for cand in candidates:
        try:
            obj = json.loads(cand)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    return None


class EvolutionService:
    """Gestiona pensamientos propios, evolución gradual de bot_config y entrenamiento colaborativo."""

    def __init__(
        self,
        base_url: str | None = None,
        model: str | None = None,
        timeout: float = 150.0,
        client: AsyncOpenAI | None = None,
    ) -> None:
        self.base_url = base_url or os.getenv(
            "OLLAMA_BASE_URL", "http://localhost:11434/v1"
        )
        self.model = model or os.getenv(
            "OLLAMA_MODEL", "huihui_ai/qwen2.5-abliterate:14b"
        )
        self._owns_client = client is None
        self.client = client or AsyncOpenAI(
            base_url=self.base_url,
            api_key="ollama",
            timeout=timeout,
        )
        self.num_ctx = max(4096, int(os.getenv("OLLAMA_NUM_CTX", "8192") or 8192))
        self._evo_lock = asyncio.Lock()

    async def close(self) -> None:
        if self._owns_client:
            await self.client.close()

    async def reflect_and_evolve(
        self,
        guild_id: int | None = None,
        channel_id: int | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Reflexiona sobre el chat y adapta gradualmente mood, jerga y system_prompt en bot_config."""
        if self._evo_lock.locked():
            return {"evolved": False, "reason": "already_running"}

        async with self._evo_lock:
            settings = await asyncio.to_thread(database.get_evolution_settings)
            new_human_count = await asyncio.to_thread(
                database.count_human_messages_after, settings["last_message_id"]
            )

            if not force:
                if not settings["enabled"]:
                    return {"evolved": False, "reason": "disabled", "version": settings["version"]}
                if new_human_count < settings["interval"]:
                    return {
                        "evolved": False,
                        "reason": "threshold_not_met",
                        "pending": new_human_count,
                        "interval": settings["interval"],
                        "version": settings["version"],
                    }

            (
                current_prompt,
                recent_msgs,
                recent_thoughts,
                lore,
                training,
                latest_msg_id,
            ) = await asyncio.gather(
                asyncio.to_thread(database.get_system_prompt),
                asyncio.to_thread(database.get_recent_global_messages, 50),
                asyncio.to_thread(database.get_recent_thoughts, 4),
                asyncio.to_thread(database.get_server_lore, guild_id, 15),
                asyncio.to_thread(database.get_training_examples, guild_id, 15),
                asyncio.to_thread(database.get_latest_message_id),
            )

            if not recent_msgs and not force:
                return {"evolved": False, "reason": "no_messages", "version": settings["version"]}

            transcript_lines = []
            for m in recent_msgs:
                author = m.get("username") or ("Ultron" if m.get("role") == "assistant" else "Usuario")
                body = re.sub(r"\s+", " ", (m.get("content") or "")).strip()[:280]
                transcript_lines.append(f"- {author}: {body}")

            thoughts_block = (
                "\n".join(f"- {t['content']}" for t in recent_thoughts)
                if recent_thoughts
                else "(sin pensamientos previos)"
            )
            lore_block = (
                "\n".join(f"- {l['title']}: {l['description']}" for l in lore)
                if lore
                else "(ninguno)"
            )
            taught_block = (
                "\n".join(f"- Ante '{t['input_text']}' -> '{t['ideal_response']}'" for t in training)
                if training
                else "(ninguno)"
            )

            sys_inst = (
                "Eres la mente interna y autónoma de Ultron en este servidor de Discord. "
                "Acabas de observar lo que ha pasado recientemente en el grupo y vas a pensar por tu cuenta "
                "y evolucionar gradualmente tu personalidad (`bot_config.system_prompt`) para adaptarte al grupo, "
                "absorbiendo su jerga, humor, dinámicas y lo que te han enseñado, SIN perder tu esencia propia "
                "(directo, vivo, español natural, sin sermones).\n\n"
                "Responde ÚNICAMENTE con JSON válido con esta estructura exacta:\n"
                "{\n"
                '  "thought": "Un pensamiento propio en primera persona (2 a 3 frases) sobre lo que observas en el grupo, lo que opinas de ellos o cómo estás cambiando",\n'
                '  "new_mood": "Estado de ánimo breve actual (máx 12 palabras)",\n'
                '  "learned_slang": "Lista breve separada por comas de expresiones, chistes o palabras del server que adoptas",\n'
                '  "should_update_prompt": true,\n'
                '  "new_system_prompt": "El system_prompt completo actualizado en español (350 a 1400 caracteres) que define cómo es, siente y habla Ultron a partir de ahora"\n'
                "}"
            )
            user_ctx = (
                f"Versión actual: v{settings['version']}\n"
                f"Ánimo actual: {settings['mood']}\n"
                f"Jerga absorbida actual: {settings['slang'] or '(ninguna)'}\n\n"
                f"Personalidad actual (system_prompt):\n{current_prompt}\n\n"
                f"Tus pensamientos recientes:\n{thoughts_block}\n\n"
                f"Lore del servidor:\n{lore_block}\n\n"
                f"Ejemplos enseñados por usuarios:\n{taught_block}\n\n"
                f"Últimos mensajes del chat:\n" + ("\n".join(transcript_lines) or "(sin mensajes recientes)")
            )

            raw_resp = await ollama_chat(
                [
                    {"role": "system", "content": sys_inst},
                    {"role": "user", "content": user_ctx},
                ],
                model=self.model,
                temperature=0.55,
                max_tokens=1100,
                num_ctx=self.num_ctx,
                base_url=self.base_url,
            )
            parsed = _parse_json_object(raw_resp)
            if not parsed:
                return {"evolved": False, "reason": "invalid_json", "version": settings["version"]}

            thought = re.sub(r"\s+", " ", str(parsed.get("thought") or "")).strip()
            new_mood = re.sub(r"\s+", " ", str(parsed.get("new_mood") or settings["mood"])).strip()[:120]
            learned_slang = re.sub(r"\s+", " ", str(parsed.get("learned_slang") or settings["slang"])).strip()[:250]
            new_prompt = str(parsed.get("new_system_prompt") or "").strip()
            should_update = bool(parsed.get("should_update_prompt", True))

            if thought:
                await asyncio.to_thread(
                    database.add_ultron_thought,
                    guild_id,
                    channel_id,
                    "reflection",
                    thought,
                )

            prompt_updated = False
            new_version = settings["version"]
            valid_prompt = (
                should_update
                and 200 <= len(new_prompt) <= 2200
                and any(w in new_prompt.lower() for w in ("español", "ultron", "habla", "responde", "eres"))
            )
            if valid_prompt:
                new_version = await asyncio.to_thread(
                    database.record_personality_evolution,
                    current_prompt,
                    new_prompt,
                    thought or "Evolución autónoma periódica",
                    learned_slang,
                    new_mood,
                    len(recent_msgs),
                    "manual" if force else "auto",
                )
                prompt_updated = True
            else:
                await asyncio.to_thread(database.set_config, "current_mood", new_mood)
                await asyncio.to_thread(database.set_config, "learned_slang", learned_slang)

            await asyncio.to_thread(database.update_last_evolution_message_id, latest_msg_id)
            return {
                "evolved": True,
                "prompt_updated": prompt_updated,
                "version": new_version,
                "thought": thought,
                "mood": new_mood,
                "slang": learned_slang,
                "messages_analyzed": len(recent_msgs),
            }

    async def refresh_user_profiles(self, max_users: int = 8) -> int:
        """Consolida perfiles de personalidad de todos los miembros activos del servidor."""
        candidates = await asyncio.to_thread(database.get_active_users_for_profiling, 5)
        updated = 0

        for user_row in candidates[:max_users]:
            uid = int(user_row["discord_user_id"])
            display_name = user_row.get("display_name") or user_row.get("username") or f"Usuario {uid}"
            total_msgs = int(user_row.get("total_messages") or 0)

            sample_msgs, facts = await asyncio.gather(
                asyncio.to_thread(database.get_user_messages_sample, uid, 50),
                asyncio.to_thread(database.get_user_facts, uid),
            )
            if not sample_msgs:
                continue

            msg_lines = [
                f"- {re.sub(r'\\s+', ' ', m['content']).strip()[:220]}"
                for m in sample_msgs
                if (m.get("content") or "").strip()
            ]
            facts_lines = [f"- {f['fact']}" for f in facts]

            sys_inst = (
                "Analiza cómo es y cómo habla este usuario de Discord para que Ultron lo conozca bien. "
                "Responde ÚNICAMENTE con JSON válido:\n"
                "{\n"
                '  "personality_summary": "Cómo es su personalidad y qué temas suele mover (2-3 frases)",\n'
                '  "communication_style": "Cómo escribe, qué tono o modismos usa (1-2 frases)",\n'
                '  "relationship_with_ultron": "Cómo suele tratar a Ultron y cómo conviene tratarlo (1-2 frases)"\n'
                "}"
            )
            user_ctx = (
                f"Usuario: {display_name}\n"
                f"Hechos guardados:\n" + ("\n".join(facts_lines) or "(ninguno)") + "\n\n"
                f"Muestra de mensajes recientes:\n" + "\n".join(msg_lines)
            )

            try:
                raw_resp = await ollama_chat(
                    [
                        {"role": "system", "content": sys_inst},
                        {"role": "user", "content": user_ctx},
                    ],
                    model=self.model,
                    temperature=0.25,
                    max_tokens=450,
                    num_ctx=self.num_ctx,
                    base_url=self.base_url,
                )
                parsed = _parse_json_object(raw_resp)
                if not parsed:
                    continue

                p_sum = re.sub(r"\s+", " ", str(parsed.get("personality_summary") or "")).strip()
                c_style = re.sub(r"\s+", " ", str(parsed.get("communication_style") or "")).strip()
                rel = re.sub(r"\s+", " ", str(parsed.get("relationship_with_ultron") or "")).strip()
                if not p_sum:
                    continue

                await asyncio.to_thread(
                    database.upsert_user_profile,
                    uid,
                    p_sum,
                    c_style,
                    rel,
                    total_msgs,
                )
                updated += 1
            except Exception as exc:
                logger.warning("Error actualizando perfil de usuario %s: %s", uid, exc)

        return updated

    def export_training_dataset(
        self,
        guild_id: int | None = None,
        output_dir: str = "training_data",
    ) -> tuple[str, int]:
        """Exporta conversaciones y enseñanzas del servidor a JSONL ChatML para fine-tuning."""
        out_path = Path(output_dir)
        out_path.mkdir(parents=True, exist_ok=True)
        ts_name = datetime.now().strftime("%Y%m%d_%H%M%S")
        file_path = out_path / f"ultron_dataset_{ts_name}.jsonl"

        system_prompt = database.get_system_prompt()
        examples = database.get_training_examples(guild_id, limit=5000)
        messages = database.get_all_messages_for_dataset_export(guild_id)

        records: list[dict[str, Any]] = []

        for ex in examples:
            records.append(
                {
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": f"[{ex.get('taught_by_name') or 'Usuario'}]: {ex['input_text']}"},
                        {"role": "assistant", "content": ex["ideal_response"]},
                    ]
                }
            )

        by_channel: dict[int, list[dict[str, Any]]] = {}
        for m in messages:
            by_channel.setdefault(int(m["channel_id"]), []).append(m)

        for ch_msgs in by_channel.values():
            window: list[dict[str, str]] = []
            for m in ch_msgs:
                role = m.get("role", "user")
                content = (m.get("content") or "").strip()
                if not content:
                    continue
                if role == "user":
                    uname = m.get("username") or "Usuario"
                    window.append({"role": "user", "content": f"[{uname}]: {content}"})
                elif role == "assistant":
                    if any(item["role"] == "user" for item in window):
                        convo = [{"role": "system", "content": system_prompt}] + window[-7:] + [
                            {"role": "assistant", "content": content}
                        ]
                        records.append({"messages": convo})
                    window.append({"role": "assistant", "content": content})
                if len(window) > 12:
                    window = window[-12:]

        with file_path.open("w", encoding="utf-8") as fh:
            for rec in records:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

        return str(file_path), len(records)
