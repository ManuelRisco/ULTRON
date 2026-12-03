import asyncio
import json
import logging
import os
import re
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable

import aiohttp
import discord
import numpy as np
from dotenv import load_dotenv
from openai import AsyncOpenAI

import database
from ollama_client import ollama_chat, ollama_embed

load_dotenv()

logger = logging.getLogger(__name__)

_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)
_JSON_OBJECT_RE = re.compile(r"\{.*\}", re.DOTALL)

ProgressCallback = Callable[[str], Awaitable[None]]


def _clean_discord_history_text(msg: Any) -> str:
    """Normaliza menciones de un mensaje de Discord para almacenamiento histórico."""
    content = (getattr(msg, "content", None) or "").strip()
    if not content:
        return ""

    for user in getattr(msg, "mentions", []) or []:
        display = getattr(user, "display_name", None) or getattr(user, "name", "Usuario")
        content = re.sub(rf"<@!?{user.id}>", f"@{display}", content)

    for channel in getattr(msg, "channel_mentions", []) or []:
        content = content.replace(f"<#{channel.id}>", f"#{channel.name}")

    for role in getattr(msg, "role_mentions", []) or []:
        content = content.replace(f"<@&{role.id}>", f"@{role.name}")

    return re.sub(r"[ \t]{2,}", " ", content).strip()


def _parse_json_object(raw_text: str) -> dict[str, Any] | None:
    """Extrae un diccionario JSON válido de una salida del LLM."""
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
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue
    return None


def _as_clean_text(value: Any) -> str:
    """Convierte strings o listas devueltas por el LLM en texto plano limpio."""
    if isinstance(value, str):
        return re.sub(r"\s+", " ", value).strip()
    if isinstance(value, list):
        items = [re.sub(r"\s+", " ", str(v)).strip() for v in value if str(v).strip()]
        return "; ".join(items)
    return ""


class MemoryService:
    """Gestiona embeddings bge-m3, consolidación de historial y búsqueda híbrida."""

    def __init__(
        self,
        base_url: str | None = None,
        chat_model: str | None = None,
        embed_model: str | None = None,
        timeout: float = 180.0,
    ) -> None:
        self.base_url = base_url or os.getenv(
            "OLLAMA_BASE_URL", "http://localhost:11434/v1"
        )
        self.chat_model = chat_model or os.getenv(
            "OLLAMA_MODEL", "huihui_ai/qwen2.5-abliterate:14b"
        )
        self.embed_model = embed_model or os.getenv("OLLAMA_EMBED_MODEL", "bge-m3")
        self.num_ctx = max(4096, int(os.getenv("OLLAMA_NUM_CTX", "8192") or 8192))
        self.embed_keep_alive = os.getenv("OLLAMA_EMBED_KEEP_ALIVE", "90s").strip() or "90s"
        raw_root = self.base_url.strip().rstrip("/")
        if raw_root.endswith("/v1"):
            raw_root = raw_root[:-3]
        self.ollama_root = raw_root.rstrip("/")
        self.client = AsyncOpenAI(
            base_url=self.base_url,
            api_key="ollama",
            timeout=timeout,
        )
        self._consolidation_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._ingestion_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._global_ingestion_lock = asyncio.Lock()
        self._bg_consolidation_lock = asyncio.Lock()
        self._cancel_requested = False

    def request_cancel(self) -> None:
        """Solicita detener limpiamente cualquier aprendizaje masivo en curso."""
        self._cancel_requested = True

    def clear_cancel(self) -> None:
        """Limpia la señal de cancelación de aprendizaje."""
        self._cancel_requested = False

    def is_cancel_requested(self) -> bool:
        """Indica si el usuario pidió detener el aprendizaje."""
        return self._cancel_requested

    async def _recycle_ollama_memory(self) -> None:
        """Recicla el runner de chat en Ollama periódicamente para liberar RAM acumulada."""
        timeout = aiohttp.ClientTimeout(total=10.0)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(
                    f"{self.ollama_root}/api/generate",
                    json={"model": self.chat_model, "keep_alive": 0},
                ):
                    pass
            await asyncio.sleep(1.0)
            logger.info("Runner Ollama reciclado para mantener RAM estable (%s).", self.chat_model)
        except Exception as exc:
            logger.warning("No se pudo reciclar runner Ollama: %s", exc)

    async def close(self) -> None:
        """Cierra la sesión HTTP del cliente OpenAI."""
        await self.client.close()

    def is_channel_busy(self, channel_id: int) -> bool:
        """Indica si el canal o el gestor global está en medio de una ingesta/consolidación."""
        return (
            self._global_ingestion_lock.locked()
            or self._ingestion_locks[channel_id].locked()
            or self._consolidation_locks[channel_id].locked()
        )

    def is_global_ingestion_busy(self) -> bool:
        """Indica si hay un aprendizaje masivo en curso en algún canal o servidor."""
        return self._global_ingestion_lock.locked()

    def is_background_consolidation_busy(self) -> bool:
        """Indica si ya hay una consolidación automática en segundo plano en curso."""
        return self._bg_consolidation_lock.locked()

    async def get_embedding(self, text: str) -> tuple[bytes | None, int | None]:
        """Calcula embedding L2-normalizado en float32 usando bge-m3 vía Ollama."""
        clean_text = re.sub(r"\s+", " ", text or "").strip()
        if not clean_text:
            return None, None

        truncated = clean_text[:3000]
        try:
            raw_vec = await ollama_embed(
                truncated,
                model=self.embed_model,
                keep_alive=self.embed_keep_alive,
                base_url=self.base_url,
            )
            vec = np.asarray(raw_vec, dtype=np.float32)
            norm = float(np.linalg.norm(vec))
            if norm > 0.0:
                vec = vec / norm
            return vec.tobytes(), int(vec.size)
        except Exception as exc:
            logger.warning("No se pudo generar embedding con %s: %s", self.embed_model, exc)
            return None, None

    @staticmethod
    def _decode_embedding(raw: bytes | None, dim: int | None) -> np.ndarray | None:
        if not raw or not dim:
            return None
        try:
            arr = np.frombuffer(raw, dtype=np.float32)
            if arr.size != dim:
                return None
            return arr
        except Exception:
            return None

    async def retrieve_web_knowledge(
        self,
        guild_id: int | None,
        query_text: str,
        top_k: int = 4,
        min_score: float = 0.28,
    ) -> list[dict[str, Any]]:
        """Busca conocimiento verificado de internet guardado en PostgreSQL mediante RAG híbrido."""
        clean_query = re.sub(r"\s+", " ", query_text or "").strip()
        if not clean_query:
            return []

        rows_task = asyncio.to_thread(
            database.get_web_knowledge_for_search, guild_id, clean_query
        )
        emb_task = self.get_embedding(clean_query)
        rows, (q_bytes, q_dim) = await asyncio.gather(rows_task, emb_task)
        q_vec = self._decode_embedding(q_bytes, q_dim)

        scored: list[dict[str, Any]] = []
        for row in rows:
            w_vec = self._decode_embedding(row.get("embedding"), row.get("embedding_dim"))
            sem_score = (
                max(0.0, float(np.dot(q_vec, w_vec)))
                if q_vec is not None and w_vec is not None and q_vec.size == w_vec.size
                else 0.0
            )
            lex_score = min(1.0, float(row.get("fts_rank") or 0.0) * 2.5)
            score = (0.75 * sem_score) + (0.25 * lex_score)

            item = dict(row)
            item.pop("embedding", None)
            item["score"] = round(score, 4)
            scored.append(item)

        scored.sort(key=lambda x: x["score"], reverse=True)
        return [item for item in scored if item["score"] >= min_score][:top_k]

    async def retrieve_relevant_memory(
        self,
        channel_id: int,
        guild_id: int | None,
        query_text: str,
        top_episodes: int = 3,
        top_lore: int = 5,
        top_training: int = 3,
        top_web: int = 3,
        min_episode_score: float = 0.28,
    ) -> dict[str, Any]:
        """Recupera perfil del canal, episodios, lore, ejemplos enseñados y conocimiento web con búsqueda híbrida."""
        clean_query = re.sub(r"\s+", " ", query_text or "").strip()

        profile_task = asyncio.to_thread(database.get_channel_profile, channel_id)
        episodes_task = asyncio.to_thread(
            database.get_episodes_for_search, channel_id, guild_id, clean_query
        )
        lore_task = asyncio.to_thread(
            database.get_lore_for_search, guild_id, clean_query
        )
        training_task = asyncio.to_thread(
            database.get_training_examples_for_search, guild_id, clean_query
        )
        web_task = asyncio.to_thread(
            database.get_web_knowledge_for_search, guild_id, clean_query
        )
        emb_task = (
            self.get_embedding(clean_query)
            if clean_query
            else asyncio.sleep(0, result=(None, None))
        )

        channel_profile, ep_rows, lore_rows, training_rows, web_rows, (q_bytes, q_dim) = await asyncio.gather(
            profile_task, episodes_task, lore_task, training_task, web_task, emb_task
        )
        q_vec = self._decode_embedding(q_bytes, q_dim)

        scored_episodes: list[dict[str, Any]] = []
        for row in ep_rows:
            ep_vec = self._decode_embedding(row.get("embedding"), row.get("embedding_dim"))
            sem_score = (
                max(0.0, float(np.dot(q_vec, ep_vec)))
                if q_vec is not None and ep_vec is not None and q_vec.size == ep_vec.size
                else 0.0
            )
            lex_score = min(1.0, float(row.get("fts_rank") or 0.0) * 2.5)
            channel_bonus = 0.05 if row.get("channel_id") == channel_id else 0.0
            score = (0.75 * sem_score) + (0.25 * lex_score) + channel_bonus

            item = dict(row)
            item.pop("embedding", None)
            item["score"] = round(score, 4)
            scored_episodes.append(item)

        if clean_query:
            scored_episodes.sort(key=lambda x: x["score"], reverse=True)
            selected_episodes = [
                ep for ep in scored_episodes if ep["score"] >= min_episode_score
            ][:top_episodes]
        else:
            same_channel = [
                ep for ep in scored_episodes if ep.get("channel_id") == channel_id
            ]
            selected_episodes = same_channel[: min(2, top_episodes)]

        selected_lore: list[dict[str, Any]] = []
        if lore_rows:
            scored_lore: list[dict[str, Any]] = []
            for row in lore_rows:
                l_vec = self._decode_embedding(row.get("embedding"), row.get("embedding_dim"))
                sem_score = (
                    max(0.0, float(np.dot(q_vec, l_vec)))
                    if q_vec is not None and l_vec is not None and q_vec.size == l_vec.size
                    else 0.0
                )
                lex_score = min(1.0, float(row.get("fts_rank") or 0.0) * 2.5)
                score = (0.75 * sem_score) + (0.25 * lex_score)

                item = dict(row)
                item.pop("embedding", None)
                item["score"] = round(score, 4)
                scored_lore.append(item)

            if len(scored_lore) <= top_lore:
                if clean_query:
                    scored_lore.sort(key=lambda x: x["score"], reverse=True)
                selected_lore = scored_lore
            elif clean_query:
                scored_lore.sort(key=lambda x: x["score"], reverse=True)
                selected_lore = [
                    l for l in scored_lore if l["score"] >= 0.25
                ][:top_lore]
                if not selected_lore:
                    selected_lore = scored_lore[: min(3, top_lore)]
            else:
                selected_lore = scored_lore[:top_lore]

        selected_training: list[dict[str, Any]] = []
        if clean_query and training_rows:
            scored_training: list[dict[str, Any]] = []
            for row in training_rows:
                t_vec = self._decode_embedding(row.get("embedding"), row.get("embedding_dim"))
                sem_score = (
                    max(0.0, float(np.dot(q_vec, t_vec)))
                    if q_vec is not None and t_vec is not None and q_vec.size == t_vec.size
                    else 0.0
                )
                lex_score = min(1.0, float(row.get("fts_rank") or 0.0) * 2.5)
                score = (0.75 * sem_score) + (0.25 * lex_score)

                item = dict(row)
                item.pop("embedding", None)
                item["score"] = round(score, 4)
                scored_training.append(item)

            scored_training.sort(key=lambda x: x["score"], reverse=True)
            selected_training = [
                ex for ex in scored_training if ex["score"] >= 0.30
            ][:top_training]

        selected_web: list[dict[str, Any]] = []
        if clean_query and web_rows and top_web > 0:
            scored_web: list[dict[str, Any]] = []
            for row in web_rows:
                w_vec = self._decode_embedding(row.get("embedding"), row.get("embedding_dim"))
                sem_score = (
                    max(0.0, float(np.dot(q_vec, w_vec)))
                    if q_vec is not None and w_vec is not None and q_vec.size == w_vec.size
                    else 0.0
                )
                lex_score = min(1.0, float(row.get("fts_rank") or 0.0) * 2.5)
                score = (0.75 * sem_score) + (0.25 * lex_score)

                item = dict(row)
                item.pop("embedding", None)
                item["score"] = round(score, 4)
                scored_web.append(item)

            scored_web.sort(key=lambda x: x["score"], reverse=True)
            selected_web = [
                wk for wk in scored_web if wk["score"] >= 0.30
            ][:top_web]

        return {
            "channel_profile": channel_profile,
            "episodes": selected_episodes,
            "lore": selected_lore,
            "training_examples": selected_training,
            "web_knowledge": selected_web,
        }

    @staticmethod
    def segment_messages_into_blocks(
        messages: list[dict[str, Any]],
        max_messages: int = 60,
        max_chars: int = 7500,
        gap_hours: float = 24.0,
    ) -> list[list[dict[str, Any]]]:
        """Agrupa mensajes cronológicos en episodios coherentes evitando micro-bloques."""
        non_empty = [m for m in messages if (m.get("content") or "").strip()]
        if not non_empty:
            return []

        raw_blocks: list[list[dict[str, Any]]] = []
        current: list[dict[str, Any]] = []
        current_chars = 0
        gap_delta = timedelta(hours=gap_hours)
        prev_time: datetime | None = None

        for msg in non_empty:
            msg_time = msg.get("created_at")
            msg_len = len((msg.get("content") or "").strip()) + 40
            time_break = (
                isinstance(msg_time, datetime)
                and isinstance(prev_time, datetime)
                and (msg_time - prev_time) > gap_delta
            )
            size_break = len(current) >= max_messages or (
                current and (current_chars + msg_len) > max_chars
            )

            if current and (time_break or size_break):
                raw_blocks.append(current)
                current = []
                current_chars = 0

            current.append(msg)
            current_chars += msg_len
            if isinstance(msg_time, datetime):
                prev_time = msg_time

        if current:
            raw_blocks.append(current)

        def _block_chars(blk: list[dict[str, Any]]) -> int:
            return sum(len((m.get("content") or "").strip()) + 40 for m in blk)

        merged: list[list[dict[str, Any]]] = []
        for blk in raw_blocks:
            if (
                merged
                and (len(merged[-1]) < 6 or len(blk) < 6)
                and (len(merged[-1]) + len(blk) <= max_messages)
                and (_block_chars(merged[-1]) + _block_chars(blk) <= max_chars + 1500)
            ):
                merged[-1].extend(blk)
            else:
                merged.append(blk)

        return merged

    @staticmethod
    def _match_participant_id(
        candidate_name: str,
        participants_meta: list[dict[str, Any]],
    ) -> int | None:
        target = re.sub(r"\s+", " ", (candidate_name or "").strip().lstrip("@").lower())
        if not target:
            return None

        for p in participants_meta:
            dname = (p.get("display_name") or "").strip().lower()
            uname = (p.get("username") or "").strip().lower()
            if target in (dname, uname):
                return int(p["discord_user_id"])

        partial_matches = [
            int(p["discord_user_id"])
            for p in participants_meta
            if target in (p.get("display_name") or "").lower()
            or target in (p.get("username") or "").lower()
        ]
        if len(set(partial_matches)) == 1:
            return partial_matches[0]
        return None

    async def consolidate_block(
        self,
        guild_id: int | None,
        channel_id: int,
        channel_name: str | None,
        block: list[dict[str, Any]],
    ) -> dict[str, int]:
        """Resume un bloque de mensajes en un episodio, hechos de usuarios y lore."""
        user_ids = [
            int(m["discord_user_id"])
            for m in block
            if m.get("discord_user_id") is not None and m.get("role") == "user"
        ]
        users_map = await asyncio.to_thread(database.get_users_by_ids, user_ids)

        participants_meta: list[dict[str, Any]] = []
        participant_names: list[str] = []
        seen_names: set[str] = set()
        for uid in dict.fromkeys(user_ids):
            info = users_map.get(uid)
            dname = (info.get("display_name") if info else None) or f"Usuario {uid}"
            uname = (info.get("username") if info else None) or dname
            participants_meta.append(
                {
                    "discord_user_id": uid,
                    "display_name": dname,
                    "username": uname,
                }
            )
            if dname not in seen_names:
                seen_names.add(dname)
                participant_names.append(dname)

        transcript_lines: list[str] = []
        for m in block:
            ts = m.get("created_at")
            ts_str = ts.strftime("%Y-%m-%d %H:%M") if isinstance(ts, datetime) else "????-??-?? ??:??"
            author = m.get("username") or ("Ultron" if m.get("role") == "assistant" else "Usuario")
            body = re.sub(r"\s+", " ", (m.get("content") or "")).strip()
            if len(body) > 800:
                body = body[:800] + "..."
            transcript_lines.append(f"[{ts_str}] {author}: {body}")

        participants_label = ", ".join(participant_names) if participant_names else "Varios usuarios"
        transcript = "\n".join(transcript_lines)

        system_instruction = (
            "Eres un organizador de memoria histórica para un bot de Discord llamado Ultron. "
            "Tu tarea es ordenar las ideas de un fragmento de chat en español y devolver "
            "ÚNICAMENTE un objeto JSON válido sin texto extra ni explicaciones.\n"
            "Formato exacto requerido:\n"
            "{\n"
            '  "topic": "Título corto del tema principal (máx 12 palabras)",\n'
            '  "summary": "Resumen claro en 2 a 4 frases de qué pasó, qué se decidió o de qué se bromeó",\n'
            '  "key_points": ["punto clave 1", "punto clave 2"],\n'
            '  "user_facts": [{"user": "nombre exacto del usuario", "fact": "dato personal duradero en tercera persona"}],\n'
            '  "server_lore": [{"category": "chiste|apodo|tradicion|evento|general", "title": "nombre corto", "description": "explicación breve"}]\n'
            "}\n"
            "Reglas:\n"
            "- En user_facts guarda SOLO gustos, hobbies, trabajo/estudios, mascotas, apodos o datos reales duraderos (0 a 5).\n"
            "- En server_lore guarda SOLO chistes internos recurrentes, memes del grupo, apodos grupales o eventos memorables del server (0 a 3).\n"
            "- Si no hay nada para user_facts o server_lore, deja esas listas vacías []."
        )
        user_prompt = (
            f"Canal: #{channel_name or channel_id}\n"
            f"Participantes humanos: {participants_label}\n\n"
            f"Conversación:\n{transcript}"
        )

        parsed: dict[str, Any] | None = None
        try:
            raw_resp = await ollama_chat(
                [
                    {"role": "system", "content": system_instruction},
                    {"role": "user", "content": user_prompt},
                ],
                model=self.chat_model,
                temperature=0.2,
                max_tokens=900,
                num_ctx=self.num_ctx,
                base_url=self.base_url,
            )
            parsed = _parse_json_object(raw_resp)
        except Exception as exc:
            logger.warning("Error consolidando bloque en canal %s: %s", channel_id, exc)

        if not parsed:
            parsed = {
                "topic": f"Charla en #{channel_name or channel_id}",
                "summary": f"Conversación de {len(block)} mensajes con {participants_label}.",
                "key_points": [],
                "user_facts": [],
                "server_lore": [],
            }

        topic = _as_clean_text(parsed.get("topic")) or f"Charla en #{channel_name or channel_id}"
        summary = _as_clean_text(parsed.get("summary")) or f"Conversación entre {participants_label}."
        key_points = _as_clean_text(parsed.get("key_points"))

        embed_input = "\n".join(part for part in (topic, summary, key_points) if part)
        emb_bytes, emb_dim = await self.get_embedding(embed_input)

        start_msg = block[0]
        end_msg = block[-1]
        await asyncio.to_thread(
            database.save_memory_episode,
            guild_id,
            channel_id,
            channel_name,
            start_msg.get("id"),
            end_msg.get("id"),
            start_msg.get("created_at"),
            end_msg.get("created_at"),
            len(block),
            participant_names,
            topic[:200],
            summary,
            key_points or None,
            emb_bytes,
            emb_dim,
        )

        facts_added = 0
        raw_facts = parsed.get("user_facts")
        if isinstance(raw_facts, list):
            for entry in raw_facts[:6]:
                if not isinstance(entry, dict):
                    continue
                u_name = str(entry.get("user") or "").strip()
                fact_txt = _as_clean_text(entry.get("fact"))
                if len(fact_txt) < 6:
                    continue
                matched_uid = self._match_participant_id(u_name, participants_meta)
                if matched_uid is None:
                    continue
                inserted_id = await asyncio.to_thread(
                    database.add_user_fact, matched_uid, fact_txt, "history"
                )
                if inserted_id is not None:
                    facts_added += 1

        lore_added = 0
        raw_lore = parsed.get("server_lore")
        if isinstance(raw_lore, list):
            for entry in raw_lore[:4]:
                if not isinstance(entry, dict):
                    continue
                cat = str(entry.get("category") or "general").strip()
                title = _as_clean_text(entry.get("title"))
                desc = _as_clean_text(entry.get("description"))
                if len(title) < 3 or len(desc) < 8:
                    continue
                l_emb, l_dim = await self.get_embedding(f"{title}: {desc}")
                lore_id = await asyncio.to_thread(
                    database.add_server_lore,
                    guild_id,
                    channel_id,
                    cat,
                    title[:120],
                    desc,
                    "history",
                    l_emb,
                    l_dim,
                )
                if lore_id is not None:
                    lore_added += 1

        return {"episodes": 1, "facts": facts_added, "lore": lore_added}

    async def refresh_channel_profile(
        self,
        guild_id: int | None,
        channel_id: int,
        channel_name: str | None,
        last_message_id: int,
        total_messages_analyzed: int,
    ) -> dict[str, Any] | None:
        """Sintetiza el perfil panorámico general del canal a partir de sus episodios."""
        episodes = await asyncio.to_thread(
            database.get_channel_episodes, channel_id, 40, True
        )
        if not episodes:
            return None

        episodes.reverse()
        lines: list[str] = []
        used_chars = 0
        for ep in episodes:
            dt = ep.get("end_time") or ep.get("start_time")
            dt_str = dt.strftime("%Y-%m-%d") if isinstance(dt, datetime) else "sin-fecha"
            line = f"- [{dt_str}] {ep['topic']}: {ep['summary']}"
            if used_chars + len(line) > 8000:
                break
            lines.append(line)
            used_chars += len(line) + 1

        system_instruction = (
            "Eres el archivista de memoria de Ultron en Discord. "
            "A partir de la lista cronológica de episodios de un canal, genera un mapa mental "
            "panorámico del canal en español.\n"
            "Responde ÚNICAMENTE con JSON válido:\n"
            "{\n"
            '  "overall_summary": "Resumen general en 4 a 6 frases sobre la vibra, historia y dinámica del canal",\n'
            '  "main_topics": "Lista separada por comas de los temas principales del canal",\n'
            '  "running_jokes": "Chistes internos, memes o dinámicas frecuentes si las hay (o \'Ninguno destacado todavía\')"\n'
            "}"
        )
        user_prompt = f"Canal: #{channel_name or channel_id}\nEpisodios:\n" + "\n".join(lines)

        parsed: dict[str, Any] | None = None
        try:
            raw_resp = await ollama_chat(
                [
                    {"role": "system", "content": system_instruction},
                    {"role": "user", "content": user_prompt},
                ],
                model=self.chat_model,
                temperature=0.2,
                max_tokens=600,
                num_ctx=self.num_ctx,
                base_url=self.base_url,
            )
            parsed = _parse_json_object(raw_resp)
        except Exception as exc:
            logger.warning("Error actualizando perfil del canal %s: %s", channel_id, exc)

        overall_summary = (
            _as_clean_text(parsed.get("overall_summary")) if parsed else ""
        ) or f"Canal #{channel_name or channel_id} con {len(episodes)} episodios históricos consolidados."
        main_topics = (
            _as_clean_text(parsed.get("main_topics")) if parsed else ""
        ) or ", ".join(ep["topic"] for ep in episodes[-5:])
        running_jokes = (
            _as_clean_text(parsed.get("running_jokes")) if parsed else ""
        ) or "Ninguno destacado todavía."

        await asyncio.to_thread(
            database.upsert_channel_profile,
            channel_id,
            guild_id,
            channel_name,
            overall_summary,
            main_topics,
            running_jokes,
            last_message_id,
            total_messages_analyzed,
        )
        return await asyncio.to_thread(database.get_channel_profile, channel_id)

    async def consolidate_unprocessed_messages(
        self,
        guild_id: int | None,
        channel_id: int,
        channel_name: str | None,
        progress_callback: ProgressCallback | None = None,
        min_messages: int = 3,
        max_blocks: int | None = None,
        yield_to_global_ingestion: bool = False,
    ) -> dict[str, Any]:
        """Consolida en episodios mensajes nuevos no procesados sin reestudiar anteriores."""
        lock = self._consolidation_locks[channel_id]
        async with lock:
            profile = await asyncio.to_thread(database.get_channel_profile, channel_id)
            after_id = int(profile["last_consolidated_message_id"]) if profile else 0
            previous_total = int(profile["total_messages_analyzed"]) if profile else 0

            fetch_limit = (
                max(max_blocks * 65, min_messages)
                if (max_blocks is not None and max_blocks > 0)
                else None
            )
            pending = await asyncio.to_thread(
                database.get_channel_messages_after, channel_id, after_id, fetch_limit
            )
            if len(pending) < min_messages:
                return {
                    "episodes_created": 0,
                    "facts_added": 0,
                    "lore_added": 0,
                    "messages_analyzed": 0,
                    "cancelled": False,
                }

            blocks = self.segment_messages_into_blocks(pending)
            if not blocks:
                return {
                    "episodes_created": 0,
                    "facts_added": 0,
                    "lore_added": 0,
                    "messages_analyzed": 0,
                    "cancelled": False,
                }
            if max_blocks is not None and max_blocks > 0:
                blocks = blocks[:max_blocks]

            episodes_created = 0
            facts_added = 0
            lore_added = 0
            messages_done = 0
            last_done_id = after_id
            total_blocks = len(blocks)
            cancelled = False

            for idx, block in enumerate(blocks, start=1):
                if self._cancel_requested or (
                    yield_to_global_ingestion and self._global_ingestion_lock.locked()
                ):
                    cancelled = True
                    break

                res = await self.consolidate_block(
                    guild_id=guild_id,
                    channel_id=channel_id,
                    channel_name=channel_name,
                    block=block,
                )
                episodes_created += res["episodes"]
                facts_added += res["facts"]
                lore_added += res["lore"]
                messages_done += len(block)
                last_done_id = int(block[-1]["id"])

                await asyncio.to_thread(
                    database.advance_channel_consolidation_checkpoint,
                    channel_id,
                    guild_id,
                    channel_name,
                    last_done_id,
                    len(block),
                )

                if progress_callback and (idx == 1 or idx % 5 == 0 or idx == total_blocks):
                    await progress_callback(
                        f"Ordenando ideas en #{channel_name or channel_id}: bloque {idx}/{total_blocks} "
                        f"({episodes_created} episodios, {facts_added} recuerdos, {lore_added} lore)..."
                    )

                if idx % 25 == 0 and idx < total_blocks and not self._cancel_requested:
                    await self._recycle_ollama_memory()
                else:
                    await asyncio.sleep(0.1)

            if last_done_id > after_id:
                await self.refresh_channel_profile(
                    guild_id=guild_id,
                    channel_id=channel_id,
                    channel_name=channel_name,
                    last_message_id=last_done_id,
                    total_messages_analyzed=previous_total + messages_done,
                )

            return {
                "episodes_created": episodes_created,
                "facts_added": facts_added,
                "lore_added": lore_added,
                "messages_analyzed": messages_done,
                "cancelled": cancelled,
            }

    async def ingest_discord_channel(
        self,
        channel: Any,
        limit: int | None = None,
        progress_callback: ProgressCallback | None = None,
        reset_cancel: bool = True,
    ) -> dict[str, Any]:
        """Lee solo mensajes nuevos de Discord (append-only, nunca borra de BD) y los consolida."""
        channel_id = int(channel.id)
        guild_id = int(channel.guild.id) if getattr(channel, "guild", None) else None
        channel_name = getattr(channel, "name", str(channel_id))

        if self._global_ingestion_lock.locked():
            raise RuntimeError(
                "Ya hay un aprendizaje en curso en el servidor. Espera a que termine o usa `!detener_aprendizaje`."
            )

        lock = self._ingestion_locks[channel_id]
        if lock.locked():
            raise RuntimeError(f"Ya hay una ingesta en curso para #{channel_name}.")

        async with self._global_ingestion_lock:
            if reset_cancel:
                self.clear_cancel()
            async with lock:
                profile = await asyncio.to_thread(database.get_channel_profile, channel_id)
                last_fetched_discord_id = (
                    int(profile.get("last_fetched_discord_message_id") or 0) if profile else 0
                )
                last_consolidated_id = (
                    int(profile.get("last_consolidated_message_id") or 0) if profile else 0
                )
                resumed = last_fetched_discord_id > 0 or last_consolidated_id > 0

                job_id = await asyncio.to_thread(
                    database.create_ingestion_job, guild_id, channel_id, channel_name
                )
                fetched = 0
                inserted = 0
                max_seen_discord_id = last_fetched_discord_id
                users_batch: dict[int, tuple[int, str, str]] = {}
                msg_batch: list[dict[str, Any]] = []

                if progress_callback and resumed:
                    await progress_callback(
                        f"Retomando #{channel_name} desde donde se quedó (sin repetir lo ya aprendido)..."
                    )

                try:
                    history_kwargs: dict[str, Any] = {
                        "limit": limit,
                        "oldest_first": True,
                    }
                    if last_fetched_discord_id > 0:
                        history_kwargs["after"] = discord.Object(id=last_fetched_discord_id)

                    async for msg in channel.history(**history_kwargs):
                        if self._cancel_requested:
                            break
                        fetched += 1
                        if int(msg.id) > max_seen_discord_id:
                            max_seen_discord_id = int(msg.id)

                        raw_content = getattr(msg, "content", None) or ""
                        if raw_content.startswith("!"):
                            continue

                        cleaned = _clean_discord_history_text(msg)
                        if not cleaned:
                            continue

                        author = msg.author
                        is_bot = bool(getattr(author, "bot", False))
                        role = "assistant" if is_bot else "user"
                        author_name = getattr(author, "display_name", None) or getattr(
                            author, "name", "Usuario"
                        )
                        if not is_bot:
                            users_batch[int(author.id)] = (
                                int(author.id),
                                getattr(author, "name", author_name),
                                author_name,
                            )
                        for mentioned in getattr(msg, "mentions", []) or []:
                            if not getattr(mentioned, "bot", False):
                                m_dname = getattr(mentioned, "display_name", None) or getattr(
                                    mentioned, "name", "Usuario"
                                )
                                users_batch[int(mentioned.id)] = (
                                    int(mentioned.id),
                                    getattr(mentioned, "name", m_dname),
                                    m_dname,
                                )

                        created_dt = msg.created_at.astimezone().replace(tzinfo=None)
                        msg_batch.append(
                            {
                                "guild_id": guild_id,
                                "channel_id": channel_id,
                                "discord_user_id": int(author.id),
                                "username": author_name,
                                "role": role,
                                "content": cleaned,
                                "discord_message_id": int(msg.id),
                                "created_at": created_dt,
                            }
                        )

                        if len(msg_batch) >= 200:
                            if users_batch:
                                await asyncio.to_thread(
                                    database.upsert_users_batch, list(users_batch.values())
                                )
                                users_batch.clear()
                            inserted += await asyncio.to_thread(
                                database.save_historical_messages_batch, msg_batch
                            )
                            msg_batch.clear()
                            if max_seen_discord_id > last_fetched_discord_id:
                                await asyncio.to_thread(
                                    database.update_channel_fetch_checkpoint,
                                    channel_id,
                                    guild_id,
                                    channel_name,
                                    max_seen_discord_id,
                                )
                            if progress_callback and fetched % 1000 == 0:
                                await progress_callback(
                                    f"Leyendo mensajes nuevos de #{channel_name}: {fetched} revisados ({inserted} nuevos)..."
                                )

                    if users_batch:
                        await asyncio.to_thread(
                            database.upsert_users_batch, list(users_batch.values())
                        )
                        users_batch.clear()
                    if msg_batch:
                        inserted += await asyncio.to_thread(
                            database.save_historical_messages_batch, msg_batch
                        )
                        msg_batch.clear()

                    if max_seen_discord_id > last_fetched_discord_id:
                        await asyncio.to_thread(
                            database.update_channel_fetch_checkpoint,
                            channel_id,
                            guild_id,
                            channel_name,
                            max_seen_discord_id,
                        )

                    if self._cancel_requested:
                        await asyncio.to_thread(
                            database.update_ingestion_job,
                            job_id,
                            "interrupted",
                            fetched,
                            inserted,
                        )
                        return {
                            "job_id": job_id,
                            "channel_name": channel_name,
                            "messages_fetched": fetched,
                            "messages_inserted": inserted,
                            "episodes_created": 0,
                            "facts_added": 0,
                            "lore_added": 0,
                            "messages_analyzed": 0,
                            "cancelled": True,
                            "resumed": resumed,
                            "up_to_date": False,
                        }

                    pending_count = await asyncio.to_thread(
                        database.get_unconsolidated_message_count, channel_id
                    )
                    if inserted == 0 and pending_count == 0:
                        await asyncio.to_thread(
                            database.update_ingestion_job,
                            job_id,
                            "completed",
                            fetched,
                            inserted,
                            0,
                            0,
                            0,
                        )
                        return {
                            "job_id": job_id,
                            "channel_name": channel_name,
                            "messages_fetched": fetched,
                            "messages_inserted": 0,
                            "episodes_created": 0,
                            "facts_added": 0,
                            "lore_added": 0,
                            "messages_analyzed": 0,
                            "cancelled": False,
                            "resumed": resumed,
                            "up_to_date": True,
                        }

                    await asyncio.to_thread(
                        database.update_ingestion_job,
                        job_id,
                        "consolidating",
                        fetched,
                        inserted,
                    )

                    if progress_callback:
                        await progress_callback(
                            f"Lectura de #{channel_name} lista ({fetched} nuevos revisados, {pending_count} por ordenar). "
                            "Ahora estoy ordenando las ideas en memoria..."
                        )

                    stats = await self.consolidate_unprocessed_messages(
                        guild_id=guild_id,
                        channel_id=channel_id,
                        channel_name=channel_name,
                        progress_callback=progress_callback,
                        min_messages=1,
                    )

                    final_status = "interrupted" if stats.get("cancelled") else "completed"
                    await asyncio.to_thread(
                        database.update_ingestion_job,
                        job_id,
                        final_status,
                        fetched,
                        inserted,
                        stats["episodes_created"],
                        stats["facts_added"],
                        stats["lore_added"],
                    )
                    return {
                        "job_id": job_id,
                        "channel_name": channel_name,
                        "messages_fetched": fetched,
                        "messages_inserted": inserted,
                        "resumed": resumed,
                        "up_to_date": False,
                        **stats,
                    }
                except Exception as exc:
                    await asyncio.to_thread(
                        database.update_ingestion_job,
                        job_id,
                        "failed",
                        fetched,
                        inserted,
                        None,
                        None,
                        None,
                        str(exc),
                    )
                    raise
