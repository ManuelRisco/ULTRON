import difflib
import os
import re
import threading
import unicodedata
from contextlib import contextmanager
from datetime import datetime
from typing import Any

import psycopg2
from dotenv import load_dotenv
from psycopg2.extras import RealDictCursor, execute_values
from psycopg2.pool import ThreadedConnectionPool

load_dotenv()

DEFAULT_SYSTEM_PROMPT = (
    "Eres Ultron, una IA con personalidad propia que participa en este servidor "
    "de Discord como un amigo cercano más del grupo. Eres sarcástico, ingenioso, "
    "directo, gracioso y un poco cínico, pero con buena onda. Habla siempre en "
    "español natural, sin filtros ni sermones moralistas."
)

VALID_CHANNEL_MODES = {"always", "spontaneous", "listen", "off"}

_pool: ThreadedConnectionPool | None = None
_pool_lock = threading.Lock()


def init_pool(minconn: int = 1, maxconn: int = 10) -> ThreadedConnectionPool:
    """Inicializa el pool de conexiones a PostgreSQL si aún no existe."""
    global _pool
    if _pool is not None:
        return _pool

    with _pool_lock:
        if _pool is None:
            _pool = ThreadedConnectionPool(
                minconn=minconn,
                maxconn=maxconn,
                host=os.getenv("DB_HOST", "localhost"),
                port=int(os.getenv("DB_PORT", "5432")),
                dbname=os.getenv("DB_NAME", "discord_ai_bot"),
                user=os.getenv("DB_USER", "postgres"),
                password=os.getenv("DB_PASSWORD", ""),
                options="-c client_encoding=UTF8",
            )
    return _pool


def close_pool() -> None:
    """Cierra todas las conexiones activas del pool."""
    global _pool
    with _pool_lock:
        if _pool is not None:
            _pool.closeall()
            _pool = None


@contextmanager
def get_conn():
    """Entrega una conexión del pool con commit/rollback automático."""
    pool = init_pool()
    conn = pool.getconn()
    try:
        yield conn
        conn.commit()
    except Exception:
        if not conn.closed:
            conn.rollback()
        raise
    finally:
        pool.putconn(conn, close=bool(conn.closed))


def upsert_user(discord_user_id: int, username: str, display_name: str) -> None:
    """Crea o actualiza los datos básicos de un usuario de Discord."""
    sql = """
        INSERT INTO users (discord_user_id, username, display_name, first_seen, last_seen)
        VALUES (%s, %s, %s, NOW(), NOW())
        ON CONFLICT (discord_user_id) DO UPDATE
        SET username = EXCLUDED.username,
            display_name = EXCLUDED.display_name,
            last_seen = NOW();
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (discord_user_id, username, display_name))


def upsert_users_batch(users_rows: list[tuple[int, str, str]]) -> None:
    """Inserta o actualiza un lote de usuarios durante la ingesta histórica."""
    if not users_rows:
        return
    dedup: dict[int, tuple[int, str, str]] = {}
    for uid, uname, dname in users_rows:
        dedup[int(uid)] = (int(uid), uname, dname)

    sql = """
        INSERT INTO users (discord_user_id, username, display_name, first_seen, last_seen)
        VALUES %s
        ON CONFLICT (discord_user_id) DO UPDATE
        SET username = EXCLUDED.username,
            display_name = EXCLUDED.display_name,
            last_seen = NOW();
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            execute_values(
                cur,
                sql,
                list(dedup.values()),
                template="(%s, %s, %s, NOW(), NOW())",
                page_size=200,
            )


def get_users_by_ids(user_ids: list[int]) -> dict[int, dict[str, Any]]:
    """Obtiene información guardada de los usuarios indicados."""
    unique_ids = list({int(uid) for uid in user_ids if uid is not None})
    if not unique_ids:
        return {}

    sql = """
        SELECT discord_user_id, username, display_name, first_seen, last_seen
        FROM users
        WHERE discord_user_id = ANY(%s);
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (unique_ids,))
            rows = cur.fetchall()

    return {row["discord_user_id"]: dict(row) for row in rows}


def save_message(
    guild_id: int | None,
    channel_id: int,
    discord_user_id: int | None,
    username: str,
    role: str,
    content: str,
    discord_message_id: int | None = None,
    created_at: datetime | None = None,
) -> int | None:
    """Guarda un mensaje en PostgreSQL evitando duplicados si trae discord_message_id."""
    if discord_message_id is not None:
        sql = """
            INSERT INTO messages (
                guild_id, channel_id, discord_user_id, username, role, content,
                discord_message_id, created_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, COALESCE(%s, NOW()))
            ON CONFLICT (discord_message_id) WHERE discord_message_id IS NOT NULL
            DO NOTHING
            RETURNING id;
        """
        params = (
            guild_id,
            channel_id,
            discord_user_id,
            username,
            role,
            content,
            discord_message_id,
            created_at,
        )
    else:
        sql = """
            INSERT INTO messages (
                guild_id, channel_id, discord_user_id, username, role, content, created_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, COALESCE(%s, NOW()))
            RETURNING id;
        """
        params = (
            guild_id,
            channel_id,
            discord_user_id,
            username,
            role,
            content,
            created_at,
        )

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            row = cur.fetchone()
    return int(row[0]) if row else None


def save_historical_messages_batch(rows: list[dict[str, Any]]) -> int:
    """Inserta en lote mensajes históricos ignorando los discord_message_id ya guardados."""
    if not rows:
        return 0

    values = [
        (
            r.get("guild_id"),
            r["channel_id"],
            r.get("discord_user_id"),
            r.get("username") or "Usuario",
            r.get("role", "user"),
            r["content"],
            r.get("discord_message_id"),
            r.get("created_at"),
        )
        for r in rows
    ]
    sql = """
        INSERT INTO messages (
            guild_id, channel_id, discord_user_id, username, role, content,
            discord_message_id, created_at
        )
        VALUES %s
        ON CONFLICT (discord_message_id) WHERE discord_message_id IS NOT NULL
        DO NOTHING
        RETURNING id;
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            inserted = execute_values(
                cur,
                sql,
                values,
                template="(%s, %s, %s, %s, %s, %s, %s, COALESCE(%s, NOW()))",
                page_size=200,
                fetch=True,
            )
    return len(inserted)


def get_recent_messages(channel_id: int, limit: int = 20) -> list[dict[str, Any]]:
    """Devuelve los últimos `limit` mensajes de un canal en orden cronológico."""
    sql = """
        SELECT id, guild_id, channel_id, discord_user_id, username, role, content,
               discord_message_id, created_at
        FROM messages
        WHERE channel_id = %s
        ORDER BY created_at DESC, id DESC
        LIMIT %s;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (channel_id, limit))
            rows = cur.fetchall()

    return [dict(row) for row in reversed(rows)]


def get_channel_messages_after(
    channel_id: int,
    after_id: int = 0,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Devuelve mensajes del canal posteriores a `after_id` en orden monotónico."""
    sql = """
        SELECT id, guild_id, channel_id, discord_user_id, username, role, content,
               discord_message_id, created_at
        FROM messages
        WHERE channel_id = %s AND id > %s
        ORDER BY id ASC
    """
    params: list[Any] = [channel_id, after_id]
    if limit is not None and limit > 0:
        sql += " LIMIT %s"
        params.append(int(limit))
    sql += ";"
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            return [dict(row) for row in cur.fetchall()]


def get_unconsolidated_message_count(channel_id: int) -> int:
    """Cuenta cuántos mensajes del canal aún no fueron consolidados en episodios."""
    sql = """
        SELECT COUNT(*)
        FROM messages m
        LEFT JOIN channel_profiles cp ON cp.channel_id = m.channel_id
        WHERE m.channel_id = %s
          AND m.id > COALESCE(cp.last_consolidated_message_id, 0);
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (channel_id,))
            return int(cur.fetchone()[0])


def get_last_message_in_channel(channel_id: int) -> dict[str, Any] | None:
    """Devuelve el mensaje más reciente registrado en `messages` para un canal."""
    sql = """
        SELECT id, guild_id, channel_id, discord_user_id, username, role, content,
               discord_message_id, created_at
        FROM messages
        WHERE channel_id = %s
        ORDER BY created_at DESC, id DESC
        LIMIT 1;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (channel_id,))
            row = cur.fetchone()
    return dict(row) if row else None


def count_human_messages_since_last_bot(channel_id: int) -> int:
    """Cuenta mensajes de usuarios desde la última intervención del bot en el canal."""
    sql = """
        WITH last_bot AS (
            SELECT COALESCE(MAX(id), 0) AS max_id
            FROM messages
            WHERE channel_id = %s AND role = 'assistant'
        )
        SELECT COUNT(*)
        FROM messages, last_bot
        WHERE channel_id = %s
          AND role = 'user'
          AND id > last_bot.max_id;
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (channel_id, channel_id))
            return int(cur.fetchone()[0])


def clear_channel_messages(channel_id: int) -> int:
    """Borra únicamente el historial reciente de un canal sin tocar user_facts."""
    sql = "DELETE FROM messages WHERE channel_id = %s;"
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (channel_id,))
            return cur.rowcount


def normalize_fact(text: str) -> str:
    """Normaliza un texto para comparar similitud y evitar duplicados."""
    cleaned = re.sub(r"\s+", " ", text.strip().lower())
    return cleaned.strip(" .,:;!?¡¿\"'")


def _is_duplicate_fact(candidate_norm: str, existing_norms: list[str], threshold: float = 0.85) -> bool:
    for existing in existing_norms:
        if not existing:
            continue
        if candidate_norm == existing:
            return True
        shorter, longer = (
            (candidate_norm, existing)
            if len(candidate_norm) <= len(existing)
            else (existing, candidate_norm)
        )
        if len(shorter) >= 12 and shorter in longer:
            return True
        if difflib.SequenceMatcher(None, candidate_norm, existing).ratio() >= threshold:
            return True
    return False


def add_user_fact(
    discord_user_id: int,
    fact: str,
    source: str = "auto",
) -> int | None:
    """Guarda un dato permanente del usuario si no existe uno equivalente."""
    clean_fact = re.sub(r"\s+", " ", fact).strip()
    if not clean_fact:
        return None

    candidate_norm = normalize_fact(clean_fact)
    if not candidate_norm:
        return None

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT fact FROM user_facts WHERE discord_user_id = %s;",
                (discord_user_id,),
            )
            existing_norms = [normalize_fact(row[0]) for row in cur.fetchall()]
            if _is_duplicate_fact(candidate_norm, existing_norms):
                return None

            cur.execute(
                """
                INSERT INTO user_facts (discord_user_id, fact, source)
                VALUES (%s, %s, %s)
                RETURNING id;
                """,
                (discord_user_id, clean_fact, source),
            )
            row = cur.fetchone()
            return int(row[0])


def get_user_facts(discord_user_id: int) -> list[dict[str, Any]]:
    """Lista los hechos guardados para un usuario en orden de creación."""
    sql = """
        SELECT id, discord_user_id, fact, source, created_at
        FROM user_facts
        WHERE discord_user_id = %s
        ORDER BY id ASC;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (discord_user_id,))
            return [dict(row) for row in cur.fetchall()]


def get_facts_for_users(user_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
    """Obtiene los hechos de varios usuarios junto con su nombre para el contexto."""
    unique_ids = list({int(uid) for uid in user_ids if uid is not None})
    if not unique_ids:
        return {}

    sql = """
        SELECT uf.id,
               uf.discord_user_id,
               uf.fact,
               uf.source,
               uf.created_at,
               u.username,
               u.display_name
        FROM user_facts uf
        JOIN users u ON u.discord_user_id = uf.discord_user_id
        WHERE uf.discord_user_id = ANY(%s)
        ORDER BY uf.discord_user_id ASC, uf.id ASC;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (unique_ids,))
            rows = cur.fetchall()

    grouped: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        item = dict(row)
        grouped.setdefault(item["discord_user_id"], []).append(item)
    return grouped


def delete_user_fact(fact_id: int) -> dict[str, Any] | None:
    """Elimina un dato de user_facts por su ID y devuelve el registro borrado."""
    sql = """
        DELETE FROM user_facts
        WHERE id = %s
        RETURNING id, discord_user_id, fact;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (fact_id,))
            row = cur.fetchone()
    return dict(row) if row else None


def get_config(key: str, default: str | None = None) -> str | None:
    """Obtiene un valor de configuración de bot_config."""
    sql = "SELECT value FROM bot_config WHERE key = %s;"
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (key,))
            row = cur.fetchone()
    return str(row[0]) if row else default


def set_config(key: str, value: str) -> None:
    """Guarda o actualiza un valor de configuración en bot_config."""
    sql = """
        INSERT INTO bot_config (key, value, updated_at)
        VALUES (%s, %s, NOW())
        ON CONFLICT (key) DO UPDATE
        SET value = EXCLUDED.value,
            updated_at = NOW();
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (key, value))


def get_system_prompt() -> str:
    """Devuelve el system_prompt actual o un respaldo por defecto."""
    return get_config("system_prompt", DEFAULT_SYSTEM_PROMPT) or DEFAULT_SYSTEM_PROMPT


def set_system_prompt(prompt: str) -> None:
    """Actualiza el system_prompt del bot en bot_config."""
    set_config("system_prompt", prompt.strip())


def get_proactive_hours() -> tuple[int, int]:
    """Devuelve la ventana horaria (inicio, fin) para mensajes proactivos."""
    raw_start = get_config("proactive_start_hour", "9") or "9"
    raw_end = get_config("proactive_end_hour", "2") or "2"
    try:
        start_h = max(0, min(23, int(raw_start)))
    except ValueError:
        start_h = 9
    try:
        end_h = max(0, min(23, int(raw_end)))
    except ValueError:
        end_h = 2
    return start_h, end_h


def set_proactive_hours(start_hour: int, end_hour: int) -> None:
    """Guarda el horario permitido para mensajes proactivos (0-23)."""
    set_config("proactive_start_hour", str(max(0, min(23, int(start_hour)))))
    set_config("proactive_end_hour", str(max(0, min(23, int(end_hour)))))


def get_channel_settings(channel_id: int) -> dict[str, Any] | None:
    """Obtiene la configuración autónoma y proactiva de un canal."""
    sql = """
        SELECT channel_id, enabled, mode, proactive_enabled, spontaneous_chance,
               min_messages_between, min_seconds_between, proactive_silence_minutes,
               last_bot_message_at, last_proactive_at, added_at
        FROM active_channels
        WHERE channel_id = %s;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (channel_id,))
            row = cur.fetchone()
    return dict(row) if row else None


def set_channel_active(channel_id: int, enabled: bool) -> None:
    """Activa (modo always) o desactiva (modo off) respuestas automáticas en un canal."""
    mode = "always" if enabled else "off"
    sql = """
        INSERT INTO active_channels (channel_id, enabled, mode, added_at)
        VALUES (%s, %s, %s, NOW())
        ON CONFLICT (channel_id) DO UPDATE
        SET enabled = EXCLUDED.enabled,
            mode = EXCLUDED.mode;
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (channel_id, enabled, mode))


def set_channel_mode(channel_id: int, mode: str, enabled: bool = True) -> dict[str, Any]:
    """Configura el modo del canal: always, spontaneous, listen u off."""
    norm_mode = mode.strip().lower()
    if norm_mode not in VALID_CHANNEL_MODES:
        raise ValueError(f"Modo inválido: {mode}")
    effective_enabled = False if norm_mode == "off" else bool(enabled)

    sql = """
        INSERT INTO active_channels (channel_id, enabled, mode, added_at)
        VALUES (%s, %s, %s, NOW())
        ON CONFLICT (channel_id) DO UPDATE
        SET enabled = EXCLUDED.enabled,
            mode = EXCLUDED.mode
        RETURNING channel_id, enabled, mode, proactive_enabled, spontaneous_chance,
                  min_messages_between, min_seconds_between, proactive_silence_minutes,
                  last_bot_message_at, last_proactive_at, added_at;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (channel_id, effective_enabled, norm_mode))
            return dict(cur.fetchone())


def update_channel_spontaneous_config(
    channel_id: int,
    chance: float,
    min_messages: int | None = None,
    min_seconds: int | None = None,
) -> dict[str, Any]:
    """Actualiza probabilidad y cooldowns de intervención espontánea."""
    clamped_chance = max(0.0, min(1.0, float(chance)))
    safe_msgs = max(1, int(min_messages)) if min_messages is not None else None
    safe_secs = max(10, int(min_seconds)) if min_seconds is not None else None

    sql = """
        INSERT INTO active_channels (
            channel_id, enabled, mode, spontaneous_chance,
            min_messages_between, min_seconds_between, added_at
        )
        VALUES (
            %s, TRUE, 'spontaneous', %s,
            COALESCE(%s, 4), COALESCE(%s, 120), NOW()
        )
        ON CONFLICT (channel_id) DO UPDATE
        SET spontaneous_chance = EXCLUDED.spontaneous_chance,
            min_messages_between = COALESCE(%s, active_channels.min_messages_between),
            min_seconds_between = COALESCE(%s, active_channels.min_seconds_between)
        RETURNING channel_id, enabled, mode, proactive_enabled, spontaneous_chance,
                  min_messages_between, min_seconds_between, proactive_silence_minutes,
                  last_bot_message_at, last_proactive_at, added_at;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                sql,
                (
                    channel_id,
                    clamped_chance,
                    safe_msgs,
                    safe_secs,
                    safe_msgs,
                    safe_secs,
                ),
            )
            return dict(cur.fetchone())


def set_channel_proactive(
    channel_id: int,
    enabled: bool,
    silence_minutes: int | None = None,
) -> dict[str, Any]:
    """Habilita o deshabilita mensajes proactivos por silencio en un canal."""
    safe_silence = max(5, int(silence_minutes)) if silence_minutes is not None else None
    sql = """
        INSERT INTO active_channels (
            channel_id, enabled, mode, proactive_enabled,
            proactive_silence_minutes, added_at
        )
        VALUES (%s, TRUE, 'listen', %s, COALESCE(%s, 60), NOW())
        ON CONFLICT (channel_id) DO UPDATE
        SET proactive_enabled = EXCLUDED.proactive_enabled,
            proactive_silence_minutes = COALESCE(%s, active_channels.proactive_silence_minutes)
        RETURNING channel_id, enabled, mode, proactive_enabled, spontaneous_chance,
                  min_messages_between, min_seconds_between, proactive_silence_minutes,
                  last_bot_message_at, last_proactive_at, added_at;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (channel_id, bool(enabled), safe_silence, safe_silence))
            return dict(cur.fetchone())


def get_proactive_channels() -> list[dict[str, Any]]:
    """Lista los canales con mensajes proactivos habilitados."""
    sql = """
        SELECT channel_id, enabled, mode, proactive_enabled, spontaneous_chance,
               min_messages_between, min_seconds_between, proactive_silence_minutes,
               last_bot_message_at, last_proactive_at, added_at
        FROM active_channels
        WHERE proactive_enabled = TRUE
        ORDER BY added_at ASC;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql)
            return [dict(row) for row in cur.fetchall()]


def touch_channel_bot_activity(channel_id: int, is_proactive: bool = False) -> None:
    """Registra la marca temporal de la última intervención del bot en el canal."""
    sql = """
        UPDATE active_channels
        SET last_bot_message_at = NOW(),
            last_proactive_at = CASE WHEN %s THEN NOW() ELSE last_proactive_at END
        WHERE channel_id = %s;
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (is_proactive, channel_id))


def is_channel_active(channel_id: int) -> bool:
    """Indica si el canal tiene respuestas automáticas habilitadas (no off/listen)."""
    sql = "SELECT enabled, mode FROM active_channels WHERE channel_id = %s;"
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (channel_id,))
            row = cur.fetchone()
    if not row:
        return False
    return bool(row[0]) and str(row[1]) in ("always", "spontaneous")


def get_active_channels() -> list[int]:
    """Devuelve los IDs de todos los canales con respuestas automáticas activas."""
    sql = """
        SELECT channel_id
        FROM active_channels
        WHERE enabled = TRUE AND mode <> 'off'
        ORDER BY added_at ASC;
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql)
            return [int(row[0]) for row in cur.fetchall()]


def save_memory_episode(
    guild_id: int | None,
    channel_id: int,
    channel_name: str | None,
    start_message_id: int | None,
    end_message_id: int | None,
    start_time: datetime | None,
    end_time: datetime | None,
    message_count: int,
    participants: list[str],
    topic: str,
    summary: str,
    key_points: str | None,
    embedding: bytes | None,
    embedding_dim: int | None,
) -> int:
    """Guarda un episodio consolidado del historial en memory_episodes."""
    sql = """
        INSERT INTO memory_episodes (
            guild_id, channel_id, channel_name, start_message_id, end_message_id,
            start_time, end_time, message_count, participants, topic, summary,
            key_points, embedding, embedding_dim
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id;
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                sql,
                (
                    guild_id,
                    channel_id,
                    channel_name,
                    start_message_id,
                    end_message_id,
                    start_time,
                    end_time,
                    message_count,
                    participants,
                    topic,
                    summary,
                    key_points,
                    psycopg2.Binary(embedding) if embedding is not None else None,
                    embedding_dim,
                ),
            )
            return int(cur.fetchone()[0])


def get_channel_episodes(
    channel_id: int,
    limit: int | None = None,
    newest_first: bool = False,
) -> list[dict[str, Any]]:
    """Devuelve los episodios consolidados de un canal."""
    order = "DESC" if newest_first else "ASC"
    sql = f"""
        SELECT id, guild_id, channel_id, channel_name, start_message_id, end_message_id,
               start_time, end_time, message_count, participants, topic, summary,
               key_points, created_at
        FROM memory_episodes
        WHERE channel_id = %s
        ORDER BY end_time {order} NULLS LAST, id {order}
    """
    params: list[Any] = [channel_id]
    if limit is not None:
        sql += " LIMIT %s"
        params.append(limit)
    sql += ";"

    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            return [dict(row) for row in cur.fetchall()]


def get_episodes_for_search(
    channel_id: int,
    guild_id: int | None = None,
    query_text: str = "",
) -> list[dict[str, Any]]:
    """Obtiene episodios candidatos con ranking léxico FTS en español y vector BYTEA."""
    clean_query = re.sub(r"\s+", " ", query_text or "").strip()
    if guild_id is not None:
        scope_clause = "(channel_id = %s OR guild_id = %s)"
        scope_params: list[Any] = [channel_id, guild_id]
    else:
        scope_clause = "channel_id = %s"
        scope_params = [channel_id]

    if clean_query:
        sql = f"""
            SELECT id, guild_id, channel_id, channel_name, start_time, end_time,
                   message_count, participants, topic, summary, key_points,
                   embedding, embedding_dim,
                   ts_rank(
                       to_tsvector(
                           'spanish',
                           COALESCE(topic, '') || ' ' || COALESCE(summary, '') || ' ' || COALESCE(key_points, '')
                       ),
                       plainto_tsquery('spanish', %s)
                   ) AS fts_rank
            FROM memory_episodes
            WHERE {scope_clause}
            ORDER BY end_time DESC NULLS LAST, id DESC
            LIMIT 400;
        """
        params = [clean_query] + scope_params
    else:
        sql = f"""
            SELECT id, guild_id, channel_id, channel_name, start_time, end_time,
                   message_count, participants, topic, summary, key_points,
                   embedding, embedding_dim,
                   0.0 AS fts_rank
            FROM memory_episodes
            WHERE {scope_clause}
            ORDER BY end_time DESC NULLS LAST, id DESC
            LIMIT 100;
        """
        params = scope_params

    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()

    results: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        if item.get("embedding") is not None:
            item["embedding"] = bytes(item["embedding"])
        results.append(item)
    return results


def add_server_lore(
    guild_id: int | None,
    channel_id: int | None,
    category: str,
    title: str,
    description: str,
    source: str = "auto",
    embedding: bytes | None = None,
    embedding_dim: int | None = None,
) -> int | None:
    """Guarda un chiste interno, apodo o tradición en server_lore evitando duplicados."""
    clean_title = re.sub(r"\s+", " ", title).strip()
    clean_desc = re.sub(r"\s+", " ", description).strip()
    clean_cat = re.sub(r"\s+", " ", category or "general").strip().lower()[:40] or "general"
    if not clean_title or not clean_desc:
        return None

    title_norm = normalize_fact(clean_title)
    full_norm = normalize_fact(f"{clean_title} {clean_desc}")

    with get_conn() as conn:
        with conn.cursor() as cur:
            if guild_id is not None:
                cur.execute(
                    "SELECT title, description FROM server_lore WHERE guild_id = %s;",
                    (guild_id,),
                )
            else:
                cur.execute(
                    "SELECT title, description FROM server_lore WHERE guild_id IS NULL AND channel_id = %s;",
                    (channel_id,),
                )
            existing = cur.fetchall()
            existing_titles = [normalize_fact(r[0]) for r in existing]
            existing_full = [normalize_fact(f"{r[0]} {r[1]}") for r in existing]
            if _is_duplicate_fact(title_norm, existing_titles, threshold=0.82) or _is_duplicate_fact(
                full_norm, existing_full, threshold=0.82
            ):
                return None

            cur.execute(
                """
                INSERT INTO server_lore (
                    guild_id, channel_id, category, title, description,
                    source, embedding, embedding_dim
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id;
                """,
                (
                    guild_id,
                    channel_id,
                    clean_cat,
                    clean_title,
                    clean_desc,
                    source,
                    psycopg2.Binary(embedding) if embedding is not None else None,
                    embedding_dim,
                ),
            )
            return int(cur.fetchone()[0])


def get_server_lore(guild_id: int | None, limit: int = 50) -> list[dict[str, Any]]:
    """Lista la cultura/lore guardado del servidor."""
    if guild_id is not None:
        sql = """
            SELECT id, guild_id, channel_id, category, title, description, source, created_at
            FROM server_lore
            WHERE guild_id = %s
            ORDER BY id ASC
            LIMIT %s;
        """
        params: tuple[Any, ...] = (guild_id, limit)
    else:
        sql = """
            SELECT id, guild_id, channel_id, category, title, description, source, created_at
            FROM server_lore
            WHERE guild_id IS NULL
            ORDER BY id ASC
            LIMIT %s;
        """
        params = (limit,)

    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            return [dict(row) for row in cur.fetchall()]


def get_lore_for_search(
    guild_id: int | None,
    query_text: str = "",
) -> list[dict[str, Any]]:
    """Obtiene registros de server_lore con ranking FTS en español y vector BYTEA."""
    clean_query = re.sub(r"\s+", " ", query_text or "").strip()
    scope_clause = "guild_id = %s" if guild_id is not None else "guild_id IS NULL"
    scope_params: list[Any] = [guild_id] if guild_id is not None else []

    if clean_query:
        sql = f"""
            SELECT id, guild_id, channel_id, category, title, description, source,
                   embedding, embedding_dim, created_at,
                   ts_rank(
                       to_tsvector('spanish', COALESCE(title, '') || ' ' || COALESCE(description, '')),
                       plainto_tsquery('spanish', %s)
                   ) AS fts_rank
            FROM server_lore
            WHERE {scope_clause}
            ORDER BY created_at DESC, id DESC
            LIMIT 200;
        """
        params = [clean_query] + scope_params
    else:
        sql = f"""
            SELECT id, guild_id, channel_id, category, title, description, source,
                   embedding, embedding_dim, created_at,
                   0.0 AS fts_rank
            FROM server_lore
            WHERE {scope_clause}
            ORDER BY created_at DESC, id DESC
            LIMIT 100;
        """
        params = scope_params

    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()

    results: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        if item.get("embedding") is not None:
            item["embedding"] = bytes(item["embedding"])
        results.append(item)
    return results


def delete_server_lore(lore_id: int) -> dict[str, Any] | None:
    """Elimina un registro de server_lore por su ID."""
    sql = """
        DELETE FROM server_lore
        WHERE id = %s
        RETURNING id, guild_id, title, description;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (lore_id,))
            row = cur.fetchone()
    return dict(row) if row else None


def upsert_channel_profile(
    channel_id: int,
    guild_id: int | None,
    channel_name: str | None,
    overall_summary: str,
    main_topics: str,
    running_jokes: str,
    last_consolidated_message_id: int,
    total_messages_analyzed: int,
) -> None:
    """Crea o actualiza el resumen panorámico consolidado de un canal."""
    sql = """
        INSERT INTO channel_profiles (
            channel_id, guild_id, channel_name, overall_summary, main_topics,
            running_jokes, last_consolidated_message_id, total_messages_analyzed, updated_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW())
        ON CONFLICT (channel_id) DO UPDATE
        SET guild_id = COALESCE(EXCLUDED.guild_id, channel_profiles.guild_id),
            channel_name = COALESCE(EXCLUDED.channel_name, channel_profiles.channel_name),
            overall_summary = EXCLUDED.overall_summary,
            main_topics = EXCLUDED.main_topics,
            running_jokes = EXCLUDED.running_jokes,
            last_consolidated_message_id = GREATEST(
                channel_profiles.last_consolidated_message_id,
                EXCLUDED.last_consolidated_message_id
            ),
            total_messages_analyzed = EXCLUDED.total_messages_analyzed,
            updated_at = NOW();
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                sql,
                (
                    channel_id,
                    guild_id,
                    channel_name,
                    overall_summary,
                    main_topics,
                    running_jokes,
                    last_consolidated_message_id,
                    total_messages_analyzed,
                ),
            )


def get_channel_profile(channel_id: int) -> dict[str, Any] | None:
    """Devuelve el perfil consolidado del canal si existe."""
    sql = """
        SELECT channel_id, guild_id, channel_name, overall_summary, main_topics,
               running_jokes, last_consolidated_message_id, last_fetched_discord_message_id,
               total_messages_analyzed, updated_at
        FROM channel_profiles
        WHERE channel_id = %s;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (channel_id,))
            row = cur.fetchone()
    return dict(row) if row else None


def update_channel_fetch_checkpoint(
    channel_id: int,
    guild_id: int | None,
    channel_name: str | None,
    last_discord_message_id: int,
) -> None:
    """Guarda el último discord_message_id leído de Discord para reanudar sin empezar de cero."""
    sql = """
        INSERT INTO channel_profiles (
            channel_id, guild_id, channel_name, overall_summary, main_topics,
            running_jokes, last_consolidated_message_id, last_fetched_discord_message_id,
            total_messages_analyzed, updated_at
        )
        VALUES (%s, %s, %s, %s, '', '', 0, %s, 0, NOW())
        ON CONFLICT (channel_id) DO UPDATE
        SET guild_id = COALESCE(EXCLUDED.guild_id, channel_profiles.guild_id),
            channel_name = COALESCE(EXCLUDED.channel_name, channel_profiles.channel_name),
            last_fetched_discord_message_id = GREATEST(
                COALESCE(channel_profiles.last_fetched_discord_message_id, 0),
                EXCLUDED.last_fetched_discord_message_id
            ),
            updated_at = NOW();
    """
    provisional = f"Lectura histórica iniciada para #{channel_name or channel_id}."
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                sql,
                (
                    channel_id,
                    guild_id,
                    channel_name,
                    provisional,
                    int(last_discord_message_id),
                ),
            )


def advance_channel_consolidation_checkpoint(
    channel_id: int,
    guild_id: int | None,
    channel_name: str | None,
    last_message_id: int,
    delta_messages: int,
) -> None:
    """Actualiza el puntero de progreso tras cada bloque consolidado para no perder avance."""
    sql = """
        INSERT INTO channel_profiles (
            channel_id, guild_id, channel_name, overall_summary, main_topics,
            running_jokes, last_consolidated_message_id, total_messages_analyzed, updated_at
        )
        VALUES (%s, %s, %s, %s, '', '', %s, %s, NOW())
        ON CONFLICT (channel_id) DO UPDATE
        SET guild_id = COALESCE(EXCLUDED.guild_id, channel_profiles.guild_id),
            channel_name = COALESCE(EXCLUDED.channel_name, channel_profiles.channel_name),
            last_consolidated_message_id = GREATEST(
                channel_profiles.last_consolidated_message_id,
                EXCLUDED.last_consolidated_message_id
            ),
            total_messages_analyzed = channel_profiles.total_messages_analyzed + EXCLUDED.total_messages_analyzed,
            updated_at = NOW();
    """
    provisional = f"Consolidación en progreso para #{channel_name or channel_id}."
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                sql,
                (
                    channel_id,
                    guild_id,
                    channel_name,
                    provisional,
                    int(last_message_id),
                    int(delta_messages),
                ),
            )


def create_ingestion_job(
    guild_id: int | None,
    channel_id: int,
    channel_name: str | None,
) -> int:
    """Registra el inicio de una ingesta histórica de canal."""
    sql = """
        INSERT INTO ingestion_jobs (guild_id, channel_id, channel_name, status, started_at)
        VALUES (%s, %s, %s, 'running', NOW())
        RETURNING id;
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (guild_id, channel_id, channel_name))
            return int(cur.fetchone()[0])


def update_ingestion_job(
    job_id: int,
    status: str,
    messages_fetched: int | None = None,
    messages_inserted: int | None = None,
    episodes_created: int | None = None,
    facts_added: int | None = None,
    lore_added: int | None = None,
    error_message: str | None = None,
) -> None:
    """Actualiza el progreso o cierre de un trabajo de ingesta histórica."""
    sql = """
        UPDATE ingestion_jobs
        SET status = %s,
            messages_fetched = COALESCE(%s, messages_fetched),
            messages_inserted = COALESCE(%s, messages_inserted),
            episodes_created = COALESCE(%s, episodes_created),
            facts_added = COALESCE(%s, facts_added),
            lore_added = COALESCE(%s, lore_added),
            error_message = COALESCE(%s, error_message),
            finished_at = CASE WHEN %s IN ('completed', 'failed') THEN NOW() ELSE finished_at END
        WHERE id = %s;
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                sql,
                (
                    status,
                    messages_fetched,
                    messages_inserted,
                    episodes_created,
                    facts_added,
                    lore_added,
                    error_message,
                    status,
                    job_id,
                ),
            )


def get_channel_stats(channel_id: int, guild_id: int | None) -> dict[str, Any]:
    """Devuelve métricas resumidas del canal y servidor para !estado."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM messages WHERE channel_id = %s;", (channel_id,))
            channel_messages = int(cur.fetchone()[0])

            cur.execute("SELECT COUNT(*) FROM memory_episodes WHERE channel_id = %s;", (channel_id,))
            channel_episodes = int(cur.fetchone()[0])

            cur.execute("SELECT COUNT(*) FROM user_facts;")
            total_facts = int(cur.fetchone()[0])

            if guild_id is not None:
                cur.execute("SELECT COUNT(*) FROM server_lore WHERE guild_id = %s;", (guild_id,))
                lore_count = int(cur.fetchone()[0])
                cur.execute("SELECT COUNT(*) FROM training_examples WHERE guild_id = %s OR guild_id IS NULL;", (guild_id,))
                training_count = int(cur.fetchone()[0])
                cur.execute("SELECT COUNT(*) FROM web_knowledge WHERE guild_id = %s OR guild_id IS NULL;", (guild_id,))
                web_knowledge_count = int(cur.fetchone()[0])
                cur.execute("SELECT COUNT(*) FROM kg_nodes WHERE guild_id = %s OR guild_id IS NULL;", (guild_id,))
                kg_nodes_count = int(cur.fetchone()[0])
                cur.execute("SELECT COUNT(*) FROM kg_edges WHERE (guild_id = %s OR guild_id IS NULL) AND NOT superseded;", (guild_id,))
                kg_edges_count = int(cur.fetchone()[0])
                cur.execute("SELECT COUNT(*) FROM user_aliases WHERE guild_id = %s OR guild_id IS NULL;", (guild_id,))
                user_aliases_count = int(cur.fetchone()[0])
            else:
                cur.execute("SELECT COUNT(*) FROM server_lore;")
                lore_count = int(cur.fetchone()[0])
                cur.execute("SELECT COUNT(*) FROM training_examples;")
                training_count = int(cur.fetchone()[0])
                cur.execute("SELECT COUNT(*) FROM web_knowledge;")
                web_knowledge_count = int(cur.fetchone()[0])
                cur.execute("SELECT COUNT(*) FROM kg_nodes;")
                kg_nodes_count = int(cur.fetchone()[0])
                cur.execute("SELECT COUNT(*) FROM kg_edges WHERE NOT superseded;")
                kg_edges_count = int(cur.fetchone()[0])
                cur.execute("SELECT COUNT(*) FROM user_aliases;")
                user_aliases_count = int(cur.fetchone()[0])

            cur.execute("SELECT COUNT(*) FROM ultron_thoughts;")
            thoughts_count = int(cur.fetchone()[0])

            cur.execute("SELECT COUNT(*) FROM user_profiles;")
            profiles_count = int(cur.fetchone()[0])

    evo = get_evolution_settings()
    return {
        "channel_messages": channel_messages,
        "channel_episodes": channel_episodes,
        "unconsolidated_messages": get_unconsolidated_message_count(channel_id),
        "total_user_facts": total_facts,
        "guild_lore_count": lore_count,
        "training_examples_count": training_count,
        "web_knowledge_count": web_knowledge_count,
        "kg_nodes_count": kg_nodes_count,
        "kg_edges_count": kg_edges_count,
        "user_aliases_count": user_aliases_count,
        "thoughts_count": thoughts_count,
        "user_profiles_count": profiles_count,
        "personality_version": evo["version"],
        "current_mood": evo["mood"],
    }


DEFAULT_CORE_IDENTITY = (
    "Identidad base irrenunciable: eres Ultron en este servidor de Discord. "
    "Hablas siempre en español natural y directo, sin filtros ni tono corporativo. "
    "Nunca escribas '[Ultron]:' ni 'Ultron:' al inicio de tus respuestas. "
    "Usa tus recuerdos, lo que enseñaron los usuarios, la descripción de imágenes adjuntas "
    "y la información de internet con total naturalidad, sin decir jamás que consultas una base de datos."
)


def get_core_identity() -> str:
    """Devuelve el núcleo técnico inmutable de Ultron."""
    return get_config("core_identity", DEFAULT_CORE_IDENTITY) or DEFAULT_CORE_IDENTITY


def get_evolution_settings() -> dict[str, Any]:
    """Obtiene la configuración y estado actual de evolución de personalidad."""
    env_flag = os.getenv("EVOLUTION_ENABLED", "true").strip().lower()
    raw_enabled = (get_config("evolution_enabled", env_flag) or env_flag).strip().lower()
    enabled = raw_enabled in ("true", "1", "on", "si", "sí")
    try:
        interval = max(10, int(get_config("evolution_message_interval", "45") or "45"))
    except ValueError:
        interval = 45
    try:
        last_msg_id = int(get_config("last_evolution_message_id", "0") or "0")
    except ValueError:
        last_msg_id = 0
    try:
        version = int(get_config("personality_version", "1") or "1")
    except ValueError:
        version = 1

    return {
        "enabled": enabled,
        "interval": interval,
        "last_message_id": last_msg_id,
        "version": version,
        "mood": get_config("current_mood", "sarcástico, observador y con humor ácido") or "",
        "slang": get_config("learned_slang", "") or "",
    }


def set_evolution_enabled(enabled: bool, interval: int | None = None) -> dict[str, Any]:
    """Activa/desactiva la auto-evolución y opcionalmente ajusta el intervalo."""
    set_config("evolution_enabled", "true" if enabled else "false")
    if interval is not None:
        set_config("evolution_message_interval", str(max(10, int(interval))))
    return get_evolution_settings()


def count_human_messages_after(message_id: int) -> int:
    """Cuenta mensajes humanos globales posteriores a un ID."""
    sql = "SELECT COUNT(*) FROM messages WHERE role = 'user' AND id > %s;"
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (message_id,))
            return int(cur.fetchone()[0])


def get_latest_message_id() -> int:
    """Devuelve el mayor ID en `messages` (o 0 si está vacía)."""
    sql = "SELECT COALESCE(MAX(id), 0) FROM messages;"
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql)
            return int(cur.fetchone()[0])


def get_recent_global_messages(limit: int = 50) -> list[dict[str, Any]]:
    """Devuelve los últimos mensajes del servidor en orden cronológico."""
    sql = """
        SELECT id, guild_id, channel_id, discord_user_id, username, role, content, created_at
        FROM messages
        ORDER BY id DESC
        LIMIT %s;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (limit,))
            rows = cur.fetchall()
    return [dict(row) for row in reversed(rows)]


def add_ultron_thought(
    guild_id: int | None,
    channel_id: int | None,
    thought_type: str,
    content: str,
) -> int:
    """Registra un pensamiento propio o reflexión de Ultron."""
    sql = """
        INSERT INTO ultron_thoughts (guild_id, channel_id, thought_type, content)
        VALUES (%s, %s, %s, %s)
        RETURNING id;
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (guild_id, channel_id, thought_type, content.strip()))
            return int(cur.fetchone()[0])


def get_recent_thoughts(limit: int = 5) -> list[dict[str, Any]]:
    """Devuelve los pensamientos propios más recientes de Ultron."""
    sql = """
        SELECT id, guild_id, channel_id, thought_type, content, created_at
        FROM ultron_thoughts
        ORDER BY id DESC
        LIMIT %s;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (limit,))
            return [dict(row) for row in cur.fetchall()]


def update_last_evolution_message_id(msg_id: int) -> None:
    """Actualiza el puntero del último mensaje considerado para evolución."""
    set_config("last_evolution_message_id", str(int(msg_id)))


def record_personality_evolution(
    previous_prompt: str,
    new_prompt: str,
    reflection: str,
    learned_slang: str,
    current_mood: str,
    messages_analyzed: int,
    source: str = "auto",
) -> int:
    """Guarda la nueva versión de personalidad y actualiza bot_config."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT value FROM bot_config WHERE key = 'personality_version';")
            row = cur.fetchone()
            try:
                cur_ver = int(row[0]) if row else 1
            except ValueError:
                cur_ver = 1
            next_ver = cur_ver + 1

            cur.execute(
                """
                INSERT INTO personality_history (
                    version, previous_prompt, new_prompt, reflection,
                    learned_slang, current_mood, messages_analyzed, source
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s);
                """,
                (
                    next_ver,
                    previous_prompt,
                    new_prompt.strip(),
                    reflection.strip(),
                    learned_slang.strip(),
                    current_mood.strip(),
                    messages_analyzed,
                    source,
                ),
            )

            updates = [
                ("system_prompt", new_prompt.strip()),
                ("personality_version", str(next_ver)),
                ("current_mood", current_mood.strip()),
                ("learned_slang", learned_slang.strip()),
            ]
            for k, v in updates:
                cur.execute(
                    """
                    INSERT INTO bot_config (key, value, updated_at)
                    VALUES (%s, %s, NOW())
                    ON CONFLICT (key) DO UPDATE
                    SET value = EXCLUDED.value,
                        updated_at = NOW();
                    """,
                    (k, v),
                )
    return next_ver


def get_personality_history(limit: int = 10) -> list[dict[str, Any]]:
    """Lista las últimas versiones guardadas de la personalidad evolutiva."""
    sql = """
        SELECT id, version, previous_prompt, new_prompt, reflection,
               learned_slang, current_mood, messages_analyzed, source, created_at
        FROM personality_history
        ORDER BY version DESC, id DESC
        LIMIT %s;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (limit,))
            return [dict(row) for row in cur.fetchall()]


def get_personality_version(version: int) -> dict[str, Any] | None:
    """Obtiene una versión concreta de personality_history."""
    sql = """
        SELECT id, version, previous_prompt, new_prompt, reflection,
               learned_slang, current_mood, messages_analyzed, source, created_at
        FROM personality_history
        WHERE version = %s
        ORDER BY id DESC
        LIMIT 1;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (version,))
            row = cur.fetchone()
    return dict(row) if row else None


def add_training_example(
    guild_id: int | None,
    channel_id: int | None,
    taught_by_user_id: int | None,
    taught_by_name: str | None,
    input_text: str,
    ideal_response: str,
    category: str = "user_taught",
    embedding: bytes | None = None,
    embedding_dim: int | None = None,
) -> int | None:
    """Guarda un ejemplo enseñado o corregido por un usuario evitando duplicados."""
    clean_in = re.sub(r"\s+", " ", input_text).strip()
    clean_out = re.sub(r"\s+", " ", ideal_response).strip()
    if not clean_in or not clean_out:
        return None

    cand_norm = normalize_fact(f"{clean_in} {clean_out}")
    with get_conn() as conn:
        with conn.cursor() as cur:
            if guild_id is not None:
                cur.execute(
                    "SELECT input_text, ideal_response FROM training_examples WHERE guild_id = %s;",
                    (guild_id,),
                )
            else:
                cur.execute("SELECT input_text, ideal_response FROM training_examples WHERE guild_id IS NULL;")
            existing_norms = [normalize_fact(f"{r[0]} {r[1]}") for r in cur.fetchall()]
            if _is_duplicate_fact(cand_norm, existing_norms, threshold=0.85):
                return None

            cur.execute(
                """
                INSERT INTO training_examples (
                    guild_id, channel_id, taught_by_user_id, taught_by_name,
                    input_text, ideal_response, category, embedding, embedding_dim
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id;
                """,
                (
                    guild_id,
                    channel_id,
                    taught_by_user_id,
                    taught_by_name,
                    clean_in,
                    clean_out,
                    category,
                    psycopg2.Binary(embedding) if embedding is not None else None,
                    embedding_dim,
                ),
            )
            return int(cur.fetchone()[0])


def get_training_examples(guild_id: int | None, limit: int = 50) -> list[dict[str, Any]]:
    """Lista los ejemplos enseñados por los usuarios del servidor."""
    if guild_id is not None:
        sql = """
            SELECT id, guild_id, channel_id, taught_by_user_id, taught_by_name,
                   input_text, ideal_response, category, created_at
            FROM training_examples
            WHERE guild_id = %s OR guild_id IS NULL
            ORDER BY id DESC
            LIMIT %s;
        """
        params: tuple[Any, ...] = (guild_id, limit)
    else:
        sql = """
            SELECT id, guild_id, channel_id, taught_by_user_id, taught_by_name,
                   input_text, ideal_response, category, created_at
            FROM training_examples
            ORDER BY id DESC
            LIMIT %s;
        """
        params = (limit,)

    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            return [dict(row) for row in cur.fetchall()]


def get_training_examples_for_search(
    guild_id: int | None,
    query_text: str = "",
) -> list[dict[str, Any]]:
    """Obtiene ejemplos enseñados con ranking FTS español y vector BYTEA."""
    clean_query = re.sub(r"\s+", " ", query_text or "").strip()
    scope_clause = "(guild_id = %s OR guild_id IS NULL)" if guild_id is not None else "TRUE"
    scope_params: list[Any] = [guild_id] if guild_id is not None else []

    if clean_query:
        sql = f"""
            SELECT id, guild_id, channel_id, taught_by_user_id, taught_by_name,
                   input_text, ideal_response, category, embedding, embedding_dim, created_at,
                   ts_rank(
                       to_tsvector('spanish', COALESCE(input_text, '') || ' ' || COALESCE(ideal_response, '')),
                       plainto_tsquery('spanish', %s)
                   ) AS fts_rank
            FROM training_examples
            WHERE {scope_clause}
            ORDER BY id DESC
            LIMIT 250;
        """
        params = [clean_query] + scope_params
    else:
        sql = f"""
            SELECT id, guild_id, channel_id, taught_by_user_id, taught_by_name,
                   input_text, ideal_response, category, embedding, embedding_dim, created_at,
                   0.0 AS fts_rank
            FROM training_examples
            WHERE {scope_clause}
            ORDER BY id DESC
            LIMIT 100;
        """
        params = scope_params

    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()

    results: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        if item.get("embedding") is not None:
            item["embedding"] = bytes(item["embedding"])
        results.append(item)
    return results


def delete_training_example(example_id: int) -> dict[str, Any] | None:
    """Elimina un ejemplo de training_examples por ID."""
    sql = """
        DELETE FROM training_examples
        WHERE id = %s
        RETURNING id, input_text, ideal_response;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (example_id,))
            row = cur.fetchone()
    return dict(row) if row else None


def upsert_user_profile(
    discord_user_id: int,
    personality_summary: str,
    communication_style: str,
    relationship_with_ultron: str,
    message_count: int,
) -> None:
    """Crea o actualiza el perfil consolidado de personalidad de un usuario."""
    sql = """
        INSERT INTO user_profiles (
            discord_user_id, personality_summary, communication_style,
            relationship_with_ultron, message_count, updated_at
        )
        VALUES (%s, %s, %s, %s, %s, NOW())
        ON CONFLICT (discord_user_id) DO UPDATE
        SET personality_summary = EXCLUDED.personality_summary,
            communication_style = EXCLUDED.communication_style,
            relationship_with_ultron = EXCLUDED.relationship_with_ultron,
            message_count = EXCLUDED.message_count,
            updated_at = NOW();
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                sql,
                (
                    discord_user_id,
                    personality_summary.strip(),
                    communication_style.strip(),
                    relationship_with_ultron.strip(),
                    int(message_count),
                ),
            )


def get_user_profiles(user_ids: list[int]) -> dict[int, dict[str, Any]]:
    """Obtiene los perfiles consolidados de los usuarios indicados."""
    unique_ids = list({int(uid) for uid in user_ids if uid is not None})
    if not unique_ids:
        return {}

    sql = """
        SELECT up.discord_user_id, up.personality_summary, up.communication_style,
               up.relationship_with_ultron, up.message_count, up.updated_at,
               u.username, u.display_name
        FROM user_profiles up
        JOIN users u ON u.discord_user_id = up.discord_user_id
        WHERE up.discord_user_id = ANY(%s);
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (unique_ids,))
            rows = cur.fetchall()
    return {row["discord_user_id"]: dict(row) for row in rows}


def get_user_messages_sample(discord_user_id: int, limit: int = 60) -> list[dict[str, Any]]:
    """Devuelve muestra reciente de mensajes de un usuario concreto."""
    sql = """
        SELECT id, channel_id, content, created_at
        FROM messages
        WHERE discord_user_id = %s AND role = 'user'
        ORDER BY id DESC
        LIMIT %s;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (discord_user_id, limit))
            rows = cur.fetchall()
    return [dict(row) for row in reversed(rows)]


def get_active_users_for_profiling(min_messages: int = 5) -> list[dict[str, Any]]:
    """Lista usuarios humanos cuyo conteo de mensajes creció desde su último perfil."""
    sql = """
        SELECT u.discord_user_id, u.username, u.display_name,
               COUNT(m.id) AS total_messages,
               COALESCE(up.message_count, 0) AS profiled_count
        FROM users u
        JOIN messages m ON m.discord_user_id = u.discord_user_id AND m.role = 'user'
        LEFT JOIN user_profiles up ON up.discord_user_id = u.discord_user_id
        GROUP BY u.discord_user_id, u.username, u.display_name, up.discord_user_id, up.message_count
        HAVING COUNT(m.id) >= %s
           AND (up.discord_user_id IS NULL OR COUNT(m.id) - COALESCE(up.message_count, 0) >= 15)
        ORDER BY COUNT(m.id) DESC;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (min_messages,))
            return [dict(row) for row in cur.fetchall()]


def get_all_messages_for_dataset_export(guild_id: int | None = None) -> list[dict[str, Any]]:
    """Devuelve mensajes cronológicos para exportar dataset de entrenamiento."""
    if guild_id is not None:
        sql = """
            SELECT channel_id, username, role, content, created_at
            FROM messages
            WHERE guild_id = %s OR guild_id IS NULL
            ORDER BY channel_id ASC, created_at ASC, id ASC;
        """
        params: tuple[Any, ...] = (guild_id,)
    else:
        sql = """
            SELECT channel_id, username, role, content, created_at
            FROM messages
            ORDER BY channel_id ASC, created_at ASC, id ASC;
        """
        params = ()

    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            return [dict(row) for row in cur.fetchall()]


def _fold_name_for_match(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", (text or "").lower())
    without_accents = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", without_accents.strip().lstrip("@"))


# --- Presencia y actividad de juegos (v4) ---


def log_presence_change(
    guild_id: int | None,
    discord_user_id: int,
    username: str | None,
    status: str,
    prev_status: str | None,
    client_status: str | None = None,
) -> int:
    """Registra un cambio de estado online/idle/dnd/offline en user_presence_log."""
    sql = """
        INSERT INTO user_presence_log (
            guild_id, discord_user_id, username, status, prev_status, client_status
        )
        VALUES (%s, %s, %s, %s, %s, %s)
        RETURNING id;
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                sql,
                (
                    guild_id,
                    int(discord_user_id),
                    username,
                    status[:32],
                    prev_status[:32] if prev_status else None,
                    client_status[:64] if client_status else None,
                ),
            )
            return int(cur.fetchone()[0])


def get_recent_presence_summary(discord_user_id: int) -> dict[str, Any] | None:
    """Devuelve el último estado de presencia registrado para un usuario."""
    sql = """
        SELECT id, guild_id, discord_user_id, username, status, prev_status,
               client_status, changed_at
        FROM user_presence_log
        WHERE discord_user_id = %s
        ORDER BY changed_at DESC, id DESC
        LIMIT 1;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (int(discord_user_id),))
            row = cur.fetchone()
    return dict(row) if row else None


def start_activity_session(
    guild_id: int | None,
    discord_user_id: int,
    username: str | None,
    activity_type: str,
    activity_name: str,
    details: str | None = None,
    state_text: str | None = None,
) -> int:
    """Inicia una sesión de juego/actividad o devuelve la abierta si sigue activa."""
    clean_type = (activity_type or "playing").strip()[:32]
    clean_name = re.sub(r"\s+", " ", activity_name or "").strip()[:160]
    if not clean_name:
        return 0

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id FROM user_activity_sessions
                WHERE discord_user_id = %s
                  AND activity_type = %s
                  AND activity_name = %s
                  AND ended_at IS NULL
                ORDER BY id DESC
                LIMIT 1;
                """,
                (int(discord_user_id), clean_type, clean_name),
            )
            existing = cur.fetchone()
            if existing:
                cur.execute(
                    """
                    UPDATE user_activity_sessions
                    SET details = COALESCE(%s, details),
                        state_text = COALESCE(%s, state_text),
                        username = COALESCE(%s, username)
                    WHERE id = %s;
                    """,
                    (
                        details[:200] if details else None,
                        state_text[:200] if state_text else None,
                        username,
                        int(existing[0]),
                    ),
                )
                return int(existing[0])

            cur.execute(
                """
                INSERT INTO user_activity_sessions (
                    guild_id, discord_user_id, username, activity_type,
                    activity_name, details, state_text
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING id;
                """,
                (
                    guild_id,
                    int(discord_user_id),
                    username,
                    clean_type,
                    clean_name,
                    details[:200] if details else None,
                    state_text[:200] if state_text else None,
                ),
            )
            return int(cur.fetchone()[0])


def end_activity_session(
    discord_user_id: int,
    activity_type: str,
    activity_name: str,
) -> int:
    """Cierra la sesión abierta de juego/actividad calculando su duración."""
    clean_type = (activity_type or "playing").strip()[:32]
    clean_name = re.sub(r"\s+", " ", activity_name or "").strip()[:160]
    sql = """
        UPDATE user_activity_sessions
        SET ended_at = NOW(),
            duration_seconds = GREATEST(0, EXTRACT(EPOCH FROM (NOW() - started_at))::INTEGER)
        WHERE discord_user_id = %s
          AND activity_type = %s
          AND activity_name = %s
          AND ended_at IS NULL;
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (int(discord_user_id), clean_type, clean_name))
            return cur.rowcount


def close_stale_activity_sessions(
    guild_id: int | None,
    active_keys: set[tuple[int, str, str]],
) -> int:
    """Cierra sesiones de juegos abiertas en BD que ya no están activas en Discord."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            if guild_id is not None:
                cur.execute(
                    """
                    SELECT id, discord_user_id, activity_type, activity_name
                    FROM user_activity_sessions
                    WHERE (guild_id = %s OR guild_id IS NULL) AND ended_at IS NULL;
                    """,
                    (guild_id,),
                )
            else:
                cur.execute(
                    """
                    SELECT id, discord_user_id, activity_type, activity_name
                    FROM user_activity_sessions
                    WHERE ended_at IS NULL;
                    """
                )
            stale_ids = [
                int(row[0])
                for row in cur.fetchall()
                if (int(row[1]), str(row[2]), str(row[3])) not in active_keys
            ]
            if not stale_ids:
                return 0
            cur.execute(
                """
                UPDATE user_activity_sessions
                SET ended_at = NOW(),
                    duration_seconds = GREATEST(0, EXTRACT(EPOCH FROM (NOW() - started_at))::INTEGER)
                WHERE id = ANY(%s) AND ended_at IS NULL;
                """,
                (stale_ids,),
            )
            return cur.rowcount


def get_user_activity_stats(discord_user_id: int, days: int = 30) -> list[dict[str, Any]]:
    """Resume qué juega/escucha un usuario, cuántas veces, cuántos días distintos y tiempo total."""
    sql = """
        SELECT activity_type,
               activity_name,
               COUNT(*) AS sessions_count,
               COALESCE(
                   SUM(
                       CASE
                           WHEN ended_at IS NULL THEN GREATEST(0, EXTRACT(EPOCH FROM (NOW() - started_at))::INTEGER)
                           ELSE COALESCE(duration_seconds, 0)
                       END
                   ),
                   0
               ) AS total_seconds,
               COUNT(DISTINCT DATE(started_at)) AS active_days,
               MAX(COALESCE(ended_at, NOW())) AS last_played_at,
               BOOL_OR(ended_at IS NULL) AS is_playing_now
        FROM user_activity_sessions
        WHERE discord_user_id = %s
          AND started_at >= NOW() - MAKE_INTERVAL(days => %s)
        GROUP BY activity_type, activity_name
        ORDER BY is_playing_now DESC, total_seconds DESC, sessions_count DESC
        LIMIT 10;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (int(discord_user_id), int(days)))
            return [dict(row) for row in cur.fetchall()]


def get_guild_activity_leaderboard(
    guild_id: int | None,
    days: int = 30,
    limit: int = 15,
) -> list[dict[str, Any]]:
    """Lista los juegos y actividades más jugados del servidor con frecuencia."""
    if guild_id is not None:
        scope_sql = "(guild_id = %s OR guild_id IS NULL)"
        params: list[Any] = [int(guild_id), int(days), int(limit)]
    else:
        scope_sql = "TRUE"
        params = [int(days), int(limit)]

    sql = f"""
        SELECT activity_name,
               activity_type,
               COUNT(DISTINCT discord_user_id) AS unique_players,
               COUNT(*) AS sessions_count,
               COALESCE(
                   SUM(
                       CASE
                           WHEN ended_at IS NULL THEN GREATEST(0, EXTRACT(EPOCH FROM (NOW() - started_at))::INTEGER)
                           ELSE COALESCE(duration_seconds, 0)
                       END
                   ),
                   0
               ) AS total_seconds,
               COUNT(DISTINCT DATE(started_at)) AS active_days,
               BOOL_OR(ended_at IS NULL) AS active_now
        FROM user_activity_sessions
        WHERE {scope_sql}
          AND started_at >= NOW() - MAKE_INTERVAL(days => %s)
        GROUP BY activity_name, activity_type
        ORDER BY total_seconds DESC, sessions_count DESC
        LIMIT %s;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            return [dict(row) for row in cur.fetchall()]


# --- Sesiones de voz, transcripciones y perfiles de voz clonada (v4) ---


def start_voice_session(
    guild_id: int | None,
    channel_id: int,
    channel_name: str | None,
    discord_user_id: int,
    username: str | None,
    is_muted: bool = False,
    is_deafened: bool = False,
    is_streaming: bool = False,
    is_video: bool = False,
) -> int:
    """Registra entrada de un usuario a un canal de voz (cerrando sesiones previas si cambió)."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE voice_sessions
                SET left_at = NOW(),
                    duration_seconds = GREATEST(0, EXTRACT(EPOCH FROM (NOW() - joined_at))::INTEGER)
                WHERE discord_user_id = %s
                  AND channel_id <> %s
                  AND left_at IS NULL;
                """,
                (int(discord_user_id), int(channel_id)),
            )
            cur.execute(
                """
                SELECT id FROM voice_sessions
                WHERE discord_user_id = %s AND channel_id = %s AND left_at IS NULL
                ORDER BY id DESC
                LIMIT 1;
                """,
                (int(discord_user_id), int(channel_id)),
            )
            existing = cur.fetchone()
            if existing:
                cur.execute(
                    """
                    UPDATE voice_sessions
                    SET channel_name = COALESCE(%s, channel_name),
                        username = COALESCE(%s, username),
                        was_muted = was_muted OR %s,
                        was_deafened = was_deafened OR %s,
                        was_streaming = was_streaming OR %s,
                        was_video = was_video OR %s
                    WHERE id = %s;
                    """,
                    (
                        channel_name,
                        username,
                        bool(is_muted),
                        bool(is_deafened),
                        bool(is_streaming),
                        bool(is_video),
                        int(existing[0]),
                    ),
                )
                return int(existing[0])

            cur.execute(
                """
                INSERT INTO voice_sessions (
                    guild_id, channel_id, channel_name, discord_user_id, username,
                    was_muted, was_deafened, was_streaming, was_video
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id;
                """,
                (
                    guild_id,
                    int(channel_id),
                    channel_name,
                    int(discord_user_id),
                    username,
                    bool(is_muted),
                    bool(is_deafened),
                    bool(is_streaming),
                    bool(is_video),
                ),
            )
            return int(cur.fetchone()[0])


def update_voice_session_flags(
    discord_user_id: int,
    channel_id: int,
    is_muted: bool,
    is_deafened: bool,
    is_streaming: bool,
    is_video: bool,
) -> None:
    """Actualiza banderas acumulativas de mute, sordera, transmisión y cámara en la llamada."""
    sql = """
        UPDATE voice_sessions
        SET was_muted = was_muted OR %s,
            was_deafened = was_deafened OR %s,
            was_streaming = was_streaming OR %s,
            was_video = was_video OR %s
        WHERE discord_user_id = %s
          AND channel_id = %s
          AND left_at IS NULL;
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                sql,
                (
                    bool(is_muted),
                    bool(is_deafened),
                    bool(is_streaming),
                    bool(is_video),
                    int(discord_user_id),
                    int(channel_id),
                ),
            )


def record_voice_speech_activity(
    discord_user_id: int,
    channel_id: int,
    duration_seconds: float,
) -> None:
    """Incrementa intervenciones habladas del usuario en su sesión de voz activa."""
    sql = """
        UPDATE voice_sessions
        SET spoke_count = spoke_count + 1,
            spoken_seconds = spoken_seconds + %s,
            last_spoke_at = NOW()
        WHERE discord_user_id = %s
          AND channel_id = %s
          AND left_at IS NULL;
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (float(duration_seconds), int(discord_user_id), int(channel_id)))


def end_voice_session(discord_user_id: int, channel_id: int | None = None) -> int:
    """Cierra la sesión de voz activa de un usuario calculando duración total."""
    if channel_id is not None:
        sql = """
            UPDATE voice_sessions
            SET left_at = NOW(),
                duration_seconds = GREATEST(0, EXTRACT(EPOCH FROM (NOW() - joined_at))::INTEGER)
            WHERE discord_user_id = %s AND channel_id = %s AND left_at IS NULL;
        """
        params: tuple[Any, ...] = (int(discord_user_id), int(channel_id))
    else:
        sql = """
            UPDATE voice_sessions
            SET left_at = NOW(),
                duration_seconds = GREATEST(0, EXTRACT(EPOCH FROM (NOW() - joined_at))::INTEGER)
            WHERE discord_user_id = %s AND left_at IS NULL;
        """
        params = (int(discord_user_id),)

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.rowcount


def close_stale_voice_sessions(
    guild_id: int | None,
    active_pairs: set[tuple[int, int]],
) -> int:
    """Cierra sesiones de voz abiertas en BD que ya no existen en Discord."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            if guild_id is not None:
                cur.execute(
                    """
                    SELECT id, discord_user_id, channel_id
                    FROM voice_sessions
                    WHERE (guild_id = %s OR guild_id IS NULL) AND left_at IS NULL;
                    """,
                    (guild_id,),
                )
            else:
                cur.execute(
                    "SELECT id, discord_user_id, channel_id FROM voice_sessions WHERE left_at IS NULL;"
                )
            stale_ids = [
                int(row[0])
                for row in cur.fetchall()
                if (int(row[1]), int(row[2])) not in active_pairs
            ]
            if not stale_ids:
                return 0
            cur.execute(
                """
                UPDATE voice_sessions
                SET left_at = NOW(),
                    duration_seconds = GREATEST(0, EXTRACT(EPOCH FROM (NOW() - joined_at))::INTEGER)
                WHERE id = ANY(%s) AND left_at IS NULL;
                """,
                (stale_ids,),
            )
            return cur.rowcount


def get_voice_activity_stats(
    guild_id: int | None,
    discord_user_id: int | None = None,
    days: int = 30,
) -> list[dict[str, Any]]:
    """Resume tiempo en llamada, transmisiones y cuántas veces habló cada usuario."""
    clauses = ["vs.joined_at >= NOW() - MAKE_INTERVAL(days => %s)"]
    params: list[Any] = [int(days)]
    if guild_id is not None:
        clauses.append("(vs.guild_id = %s OR vs.guild_id IS NULL)")
        params.append(int(guild_id))
    if discord_user_id is not None:
        clauses.append("vs.discord_user_id = %s")
        params.append(int(discord_user_id))

    where_sql = " AND ".join(clauses)
    sql = f"""
        SELECT vs.discord_user_id,
               COALESCE(MAX(u.display_name), MAX(vs.username), 'Usuario') AS display_name,
               COUNT(*) AS sessions_count,
               COALESCE(
                   SUM(
                       CASE
                           WHEN vs.left_at IS NULL THEN GREATEST(0, EXTRACT(EPOCH FROM (NOW() - vs.joined_at))::INTEGER)
                           ELSE COALESCE(vs.duration_seconds, 0)
                       END
                   ),
                   0
               ) AS total_seconds,
               COALESCE(SUM(vs.spoke_count), 0) AS total_utters,
               COALESCE(SUM(vs.spoken_seconds), 0.0) AS total_spoken_seconds,
               BOOL_OR(vs.was_streaming) AS ever_streamed
        FROM voice_sessions vs
        LEFT JOIN users u ON u.discord_user_id = vs.discord_user_id
        WHERE {where_sql}
        GROUP BY vs.discord_user_id
        ORDER BY total_seconds DESC
        LIMIT 15;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            return [dict(row) for row in cur.fetchall()]


def save_voice_transcript(
    guild_id: int | None,
    channel_id: int,
    channel_name: str | None,
    discord_user_id: int | None,
    username: str | None,
    role: str,
    content: str,
    duration_seconds: float = 0.0,
    voice_profile_used: str | None = None,
) -> int:
    """Guarda una intervención transcrita o hablada de canal de voz en voice_transcripts."""
    sql = """
        INSERT INTO voice_transcripts (
            guild_id, channel_id, channel_name, discord_user_id, username,
            role, content, duration_seconds, voice_profile_used
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id;
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                sql,
                (
                    guild_id,
                    int(channel_id),
                    channel_name,
                    int(discord_user_id) if discord_user_id is not None else None,
                    username,
                    role,
                    content.strip(),
                    float(duration_seconds),
                    voice_profile_used,
                ),
            )
            return int(cur.fetchone()[0])


def get_recent_voice_transcripts(
    channel_id: int,
    limit: int = 15,
) -> list[dict[str, Any]]:
    """Devuelve las últimas transcripciones de un canal de voz en orden cronológico."""
    sql = """
        SELECT id, guild_id, channel_id, channel_name, discord_user_id, username,
               role, content, duration_seconds, voice_profile_used, created_at
        FROM voice_transcripts
        WHERE channel_id = %s
        ORDER BY created_at DESC, id DESC
        LIMIT %s;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (int(channel_id), int(limit)))
            rows = cur.fetchall()
    return [dict(row) for row in reversed(rows)]


def upsert_voice_profile(
    discord_user_id: int,
    guild_id: int | None,
    display_name: str,
    sample_paths: list[str],
    sample_transcripts: list[str],
    total_audio_seconds: float,
    consent_given: bool = True,
    status: str = "ready",
) -> None:
    """Guarda o actualiza un perfil de voz clonada entrenado con consentimiento."""
    sql = """
        INSERT INTO voice_profiles (
            discord_user_id, guild_id, display_name, sample_paths,
            sample_transcripts, total_audio_seconds, consent_given,
            consent_at, status, updated_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, NOW(), %s, NOW())
        ON CONFLICT (discord_user_id) DO UPDATE
        SET guild_id = COALESCE(EXCLUDED.guild_id, voice_profiles.guild_id),
            display_name = EXCLUDED.display_name,
            sample_paths = EXCLUDED.sample_paths,
            sample_transcripts = EXCLUDED.sample_transcripts,
            total_audio_seconds = EXCLUDED.total_audio_seconds,
            consent_given = EXCLUDED.consent_given,
            consent_at = NOW(),
            status = EXCLUDED.status,
            updated_at = NOW();
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                sql,
                (
                    int(discord_user_id),
                    guild_id,
                    display_name.strip(),
                    list(sample_paths),
                    list(sample_transcripts),
                    float(total_audio_seconds),
                    bool(consent_given),
                    status,
                ),
            )


def get_voice_profile(discord_user_id: int) -> dict[str, Any] | None:
    """Obtiene el perfil de voz entrenado de un usuario si existe."""
    sql = """
        SELECT vp.discord_user_id, vp.guild_id, vp.display_name, vp.sample_paths,
               vp.sample_transcripts, vp.total_audio_seconds, vp.consent_given,
               vp.consent_at, vp.status, vp.created_at, vp.updated_at,
               u.username
        FROM voice_profiles vp
        LEFT JOIN users u ON u.discord_user_id = vp.discord_user_id
        WHERE vp.discord_user_id = %s;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (int(discord_user_id),))
            row = cur.fetchone()
    return dict(row) if row else None


def list_voice_profiles(guild_id: int | None = None) -> list[dict[str, Any]]:
    """Lista las voces entrenadas disponibles en PostgreSQL."""
    if guild_id is not None:
        sql = """
            SELECT vp.discord_user_id, vp.guild_id, vp.display_name, vp.sample_paths,
                   vp.sample_transcripts, vp.total_audio_seconds, vp.consent_given,
                   vp.status, vp.updated_at, u.username
            FROM voice_profiles vp
            LEFT JOIN users u ON u.discord_user_id = vp.discord_user_id
            WHERE vp.guild_id = %s OR vp.guild_id IS NULL
            ORDER BY vp.updated_at DESC;
        """
        params: tuple[Any, ...] = (int(guild_id),)
    else:
        sql = """
            SELECT vp.discord_user_id, vp.guild_id, vp.display_name, vp.sample_paths,
                   vp.sample_transcripts, vp.total_audio_seconds, vp.consent_given,
                   vp.status, vp.updated_at, u.username
            FROM voice_profiles vp
            LEFT JOIN users u ON u.discord_user_id = vp.discord_user_id
            ORDER BY vp.updated_at DESC;
        """
        params = ()

    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            return [dict(row) for row in cur.fetchall()]


def get_voice_profile_by_name(
    guild_id: int | None,
    query_name: str,
) -> dict[str, Any] | None:
    """Busca una voz entrenada por nombre/apodo ignorando acentos y mayúsculas."""
    target = _fold_name_for_match(query_name)
    if not target:
        return None

    rows = list_voice_profiles(guild_id)
    if not rows and guild_id is not None:
        rows = list_voice_profiles(None)

    for r in rows:
        candidates = {
            _fold_name_for_match(r.get("display_name") or ""),
            _fold_name_for_match(r.get("username") or ""),
        }
        if target in candidates:
            return r

    for r in rows:
        dname = _fold_name_for_match(r.get("display_name") or "")
        uname = _fold_name_for_match(r.get("username") or "")
        if (dname and (target in dname or dname in target)) or (
            uname and (target in uname or uname in target)
        ):
            return r
    return None


def delete_voice_profile(discord_user_id: int) -> dict[str, Any] | None:
    """Elimina un perfil de voz entrenado y limpia su activación si estaba en uso."""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                UPDATE bot_config
                SET value = '', updated_at = NOW()
                WHERE key = 'active_voice_profile_user_id' AND value = %s;
                """,
                (str(int(discord_user_id)),),
            )
            cur.execute(
                """
                DELETE FROM voice_profiles
                WHERE discord_user_id = %s
                RETURNING discord_user_id, display_name, sample_paths;
                """,
                (int(discord_user_id),),
            )
            row = cur.fetchone()
    return dict(row) if row else None


def get_active_voice_profile_user_id() -> int | None:
    """Devuelve el ID del usuario cuya voz está usando Ultron (o None = voz normal)."""
    raw = (get_config("active_voice_profile_user_id", "") or "").strip()
    if raw.lstrip("-").isdigit() and raw != "0":
        return int(raw)
    return None


def set_active_voice_profile_user_id(user_id: int | None) -> None:
    """Activa una voz clonada para Ultron o vuelve a la voz por defecto (None)."""
    set_config("active_voice_profile_user_id", str(int(user_id)) if user_id else "")


def get_voice_reply_mode() -> str:
    """Devuelve cómo responde Ultron en llamadas de voz: 'wake', 'always' o 'listen'."""
    val = (get_config("voice_reply_mode", "wake") or "wake").strip().lower()
    return val if val in ("wake", "always", "listen") else "wake"


def set_voice_reply_mode(mode: str) -> str:
    """Guarda el modo de respuesta de voz en bot_config."""
    clean = (mode or "wake").strip().lower()
    if clean not in ("wake", "always", "listen"):
        raise ValueError(f"Modo de voz inválido: {mode}")
    set_config("voice_reply_mode", clean)
    return clean


def _normalize_topic_key(topic: str) -> str:
    nfkd = unicodedata.normalize("NFKD", (topic or "").lower())
    without_accents = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^a-z0-9]+", " ", without_accents).strip()
    return cleaned[:140] or "tema"


def _merge_unique_str_list(existing: list[str] | None, new_items: list[str] | None, max_items: int = 10) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for val in list(existing or []) + list(new_items or []):
        clean = re.sub(r"\s+", " ", str(val or "")).strip()
        if clean and clean not in seen:
            seen.add(clean)
            merged.append(clean)
            if len(merged) >= max_items:
                break
    return merged


def upsert_web_knowledge(
    *,
    guild_id: int | None,
    topic: str,
    summary: str,
    key_facts: str | None = None,
    source_urls: list[str] | None = None,
    queries_used: list[str] | None = None,
    category: str = "general",
    time_sensitive: bool = False,
    confidence: float = 0.85,
    embedding: bytes | None = None,
    embedding_dim: int | None = None,
    existing_id: int | None = None,
) -> dict[str, Any]:
    """Guarda o enriquece conocimiento verificado desde internet en PostgreSQL."""
    clean_topic = re.sub(r"\s+", " ", topic or "").strip()[:160] or "Tema web"
    clean_summary = re.sub(r"\s+", " ", summary or "").strip()[:2000]
    clean_facts = re.sub(r"\s+", " ", key_facts or "").strip()[:1200] or None
    clean_cat = re.sub(r"\s+", " ", category or "general").strip().lower()[:40] or "general"
    clean_conf = max(0.0, min(1.0, float(confidence)))
    scope_guild_id = int(guild_id) if guild_id is not None else 0
    topic_norm = _normalize_topic_key(clean_topic)
    emb_bin = psycopg2.Binary(embedding) if embedding is not None else None

    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            if existing_id is not None:
                cur.execute(
                    "SELECT id, source_urls, queries_used FROM web_knowledge WHERE id = %s;",
                    (int(existing_id),),
                )
                prev_row = cur.fetchone()
                if prev_row:
                    merged_urls = _merge_unique_str_list(prev_row.get("source_urls"), source_urls, 10)
                    merged_queries = _merge_unique_str_list(prev_row.get("queries_used"), queries_used, 10)
                    cur.execute(
                        """
                        UPDATE web_knowledge
                        SET topic = %s,
                            summary = %s,
                            key_facts = %s,
                            source_urls = %s,
                            queries_used = %s,
                            category = %s,
                            time_sensitive = %s,
                            confidence = %s,
                            times_enriched = times_enriched + 1,
                            embedding = COALESCE(%s, embedding),
                            embedding_dim = COALESCE(%s, embedding_dim),
                            updated_at = NOW()
                        WHERE id = %s
                        RETURNING id, topic, summary, key_facts, source_urls,
                                  category, time_sensitive, confidence, times_enriched, updated_at;
                        """,
                        (
                            clean_topic,
                            clean_summary,
                            clean_facts,
                            merged_urls,
                            merged_queries,
                            clean_cat,
                            bool(time_sensitive),
                            clean_conf,
                            emb_bin,
                            embedding_dim,
                            int(existing_id),
                        ),
                    )
                    return dict(cur.fetchone())

            cur.execute(
                """
                SELECT id, source_urls, queries_used
                FROM web_knowledge
                WHERE scope_guild_id = %s AND topic_norm = %s;
                """,
                (scope_guild_id, topic_norm),
            )
            prev_same = cur.fetchone()
            merged_urls = _merge_unique_str_list(
                prev_same.get("source_urls") if prev_same else None, source_urls, 10
            )
            merged_queries = _merge_unique_str_list(
                prev_same.get("queries_used") if prev_same else None, queries_used, 10
            )

            cur.execute(
                """
                INSERT INTO web_knowledge (
                    guild_id, scope_guild_id, topic, topic_norm, summary, key_facts,
                    source_urls, queries_used, category, time_sensitive, confidence,
                    times_enriched, embedding, embedding_dim
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 1, %s, %s)
                ON CONFLICT (scope_guild_id, topic_norm) DO UPDATE
                SET topic = EXCLUDED.topic,
                    summary = EXCLUDED.summary,
                    key_facts = EXCLUDED.key_facts,
                    source_urls = EXCLUDED.source_urls,
                    queries_used = EXCLUDED.queries_used,
                    category = EXCLUDED.category,
                    time_sensitive = EXCLUDED.time_sensitive,
                    confidence = GREATEST(web_knowledge.confidence, EXCLUDED.confidence),
                    times_enriched = web_knowledge.times_enriched + 1,
                    embedding = COALESCE(EXCLUDED.embedding, web_knowledge.embedding),
                    embedding_dim = COALESCE(EXCLUDED.embedding_dim, web_knowledge.embedding_dim),
                    updated_at = NOW()
                RETURNING id, topic, summary, key_facts, source_urls,
                          category, time_sensitive, confidence, times_enriched, updated_at;
                """,
                (
                    guild_id,
                    scope_guild_id,
                    clean_topic,
                    topic_norm,
                    clean_summary,
                    clean_facts,
                    merged_urls,
                    merged_queries,
                    clean_cat,
                    bool(time_sensitive),
                    clean_conf,
                    emb_bin,
                    embedding_dim,
                ),
            )
            return dict(cur.fetchone())


def get_web_knowledge_for_search(
    guild_id: int | None,
    query_text: str = "",
    limit: int = 200,
) -> list[dict[str, Any]]:
    """Obtiene conocimiento web guardado con ranking FTS español y vector BYTEA."""
    clean_query = re.sub(r"\s+", " ", query_text or "").strip()
    scope_clause = "(guild_id = %s OR guild_id IS NULL)" if guild_id is not None else "TRUE"
    scope_params: list[Any] = [int(guild_id)] if guild_id is not None else []

    if clean_query:
        sql = f"""
            SELECT id, guild_id, topic, topic_norm, summary, key_facts,
                   source_urls, queries_used, category, time_sensitive, confidence,
                   times_enriched, embedding, embedding_dim, created_at, updated_at,
                   ts_rank(
                       to_tsvector(
                           'spanish',
                           COALESCE(topic, '') || ' ' || COALESCE(summary, '') || ' ' || COALESCE(key_facts, '')
                       ),
                       plainto_tsquery('spanish', %s)
                   ) AS fts_rank
            FROM web_knowledge
            WHERE {scope_clause}
            ORDER BY updated_at DESC, id DESC
            LIMIT %s;
        """
        params = [clean_query] + scope_params + [int(limit)]
    else:
        sql = f"""
            SELECT id, guild_id, topic, topic_norm, summary, key_facts,
                   source_urls, queries_used, category, time_sensitive, confidence,
                   times_enriched, embedding, embedding_dim, created_at, updated_at,
                   0.0 AS fts_rank
            FROM web_knowledge
            WHERE {scope_clause}
            ORDER BY updated_at DESC, id DESC
            LIMIT %s;
        """
        params = scope_params + [int(limit)]

    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()

    results: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        if item.get("embedding") is not None:
            item["embedding"] = bytes(item["embedding"])
        results.append(item)
    return results


def list_web_knowledge(guild_id: int | None, limit: int = 25) -> list[dict[str, Any]]:
    """Lista los temas más recientes aprendidos desde internet."""
    if guild_id is not None:
        sql = """
            SELECT id, topic, summary, key_facts, source_urls, category,
                   time_sensitive, times_enriched, created_at, updated_at
            FROM web_knowledge
            WHERE guild_id = %s OR guild_id IS NULL
            ORDER BY updated_at DESC, id DESC
            LIMIT %s;
        """
        params: tuple[Any, ...] = (int(guild_id), int(limit))
    else:
        sql = """
            SELECT id, topic, summary, key_facts, source_urls, category,
                   time_sensitive, times_enriched, created_at, updated_at
            FROM web_knowledge
            ORDER BY updated_at DESC, id DESC
            LIMIT %s;
        """
        params = (int(limit),)

    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            return [dict(row) for row in cur.fetchall()]


def get_web_knowledge_by_id(knowledge_id: int) -> dict[str, Any] | None:
    """Devuelve un registro puntual de web_knowledge por ID."""
    sql = """
        SELECT id, guild_id, topic, topic_norm, summary, key_facts,
               source_urls, queries_used, category, time_sensitive, confidence,
               times_enriched, created_at, updated_at
        FROM web_knowledge
        WHERE id = %s;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (int(knowledge_id),))
            row = cur.fetchone()
    return dict(row) if row else None


def delete_web_knowledge(knowledge_id: int) -> dict[str, Any] | None:
    """Elimina un conocimiento web guardado por su ID."""
    sql = """
        DELETE FROM web_knowledge
        WHERE id = %s
        RETURNING id, topic, summary;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (int(knowledge_id),))
            row = cur.fetchone()
    return dict(row) if row else None


def _normalize_kg_key(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", (text or "").lower())
    without_accents = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^a-z0-9]+", " ", without_accents).strip()
    return cleaned[:120]


def get_all_users(limit: int = 300) -> list[dict[str, Any]]:
    """Lista los usuarios registrados en PostgreSQL ordenados por actividad reciente."""
    sql = """
        SELECT discord_user_id, username, display_name, last_seen
        FROM users
        ORDER BY last_seen DESC NULLS LAST, discord_user_id ASC
        LIMIT %s;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (int(limit),))
            return [dict(row) for row in cur.fetchall()]


def add_user_alias(
    guild_id: int | None,
    discord_user_id: int,
    alias: str,
    alias_type: str = "nickname",
    source: str = "auto",
) -> dict[str, Any] | None:
    """Registra o actualiza un apodo o nombre real para un usuario y lo enlaza al nodo persona."""
    clean_alias = re.sub(r"\s+", " ", (alias or "").strip().lstrip("@"))[:80]
    alias_norm = _normalize_kg_key(clean_alias)
    if len(alias_norm) < 2:
        return None
    scope_guild_id = int(guild_id) if guild_id is not None else 0
    clean_type = re.sub(r"\s+", "_", (alias_type or "nickname").strip().lower())[:30] or "nickname"
    clean_source = (source or "auto").strip().lower()[:30] or "auto"

    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO user_aliases (
                    guild_id, scope_guild_id, discord_user_id, alias, alias_norm, alias_type, source
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (scope_guild_id, discord_user_id, alias_norm) DO UPDATE
                SET alias = EXCLUDED.alias,
                    alias_type = CASE
                        WHEN user_aliases.source = 'manual' THEN user_aliases.alias_type
                        ELSE EXCLUDED.alias_type
                    END,
                    source = CASE
                        WHEN user_aliases.source = 'manual' THEN 'manual'
                        ELSE EXCLUDED.source
                    END
                RETURNING id, discord_user_id, alias, alias_norm, alias_type, source;
                """,
                (
                    guild_id,
                    scope_guild_id,
                    int(discord_user_id),
                    clean_alias,
                    alias_norm,
                    clean_type,
                    clean_source,
                ),
            )
            row = cur.fetchone()

            cur.execute(
                """
                SELECT id, aliases
                FROM kg_nodes
                WHERE scope_guild_id = %s AND discord_user_id = %s
                LIMIT 1;
                """,
                (scope_guild_id, int(discord_user_id)),
            )
            node_row = cur.fetchone()
            if node_row:
                merged = _merge_unique_str_list(node_row.get("aliases"), [clean_alias], 20)
                cur.execute(
                    "UPDATE kg_nodes SET aliases = %s, updated_at = NOW() WHERE id = %s;",
                    (merged, int(node_row["id"])),
                )

    return dict(row) if row else None


def get_user_aliases_map(guild_id: int | None) -> dict[int, list[dict[str, Any]]]:
    """Devuelve todos los apodos conocidos agrupados por discord_user_id."""
    if guild_id is not None:
        sql = """
            SELECT id, discord_user_id, alias, alias_norm, alias_type, source
            FROM user_aliases
            WHERE guild_id = %s OR guild_id IS NULL
            ORDER BY (source = 'manual') DESC, id ASC;
        """
        params: tuple[Any, ...] = (int(guild_id),)
    else:
        sql = """
            SELECT id, discord_user_id, alias, alias_norm, alias_type, source
            FROM user_aliases
            ORDER BY (source = 'manual') DESC, id ASC;
        """
        params = ()

    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()

    grouped: dict[int, list[dict[str, Any]]] = {}
    for r in rows:
        item = dict(r)
        grouped.setdefault(int(item["discord_user_id"]), []).append(item)
    return grouped


def get_aliases_for_users(
    user_ids: list[int],
    guild_id: int | None = None,
) -> dict[int, list[str]]:
    """Devuelve la lista limpia de apodos/alias para un conjunto de usuarios."""
    unique_ids = list({int(uid) for uid in user_ids if uid is not None})
    if not unique_ids:
        return {}

    if guild_id is not None:
        sql = """
            SELECT discord_user_id, alias
            FROM user_aliases
            WHERE discord_user_id = ANY(%s)
              AND (guild_id = %s OR guild_id IS NULL)
              AND alias_type != 'derived'
            ORDER BY (source = 'manual') DESC, id ASC;
        """
        params: tuple[Any, ...] = (unique_ids, int(guild_id))
    else:
        sql = """
            SELECT discord_user_id, alias
            FROM user_aliases
            WHERE discord_user_id = ANY(%s)
              AND alias_type != 'derived'
            ORDER BY (source = 'manual') DESC, id ASC;
        """
        params = (unique_ids,)

    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()

    out: dict[int, list[str]] = {}
    for r in rows:
        uid = int(r["discord_user_id"])
        al = str(r["alias"]).strip()
        if al and al not in out.setdefault(uid, []):
            out[uid].append(al)
    return out


def upsert_kg_node(
    guild_id: int | None,
    name: str,
    node_type: str = "concept",
    discord_user_id: int | None = None,
    summary: str | None = None,
    aliases: list[str] | None = None,
) -> dict[str, Any]:
    """Crea o enriquece un nodo en la red de conocimientos (personas, juegos, conceptos)."""
    clean_name = re.sub(r"\s+", " ", (name or "").strip())[:140] or "Entidad"
    name_norm = _normalize_kg_key(clean_name) or "entidad"
    scope_guild_id = int(guild_id) if guild_id is not None else 0
    clean_type = re.sub(r"\s+", "_", (node_type or "concept").strip().lower())[:40] or "concept"
    clean_summary = re.sub(r"\s+", " ", (summary or "").strip())[:500] or None

    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            if discord_user_id is not None:
                cur.execute(
                    """
                    SELECT id, name, aliases, summary
                    FROM kg_nodes
                    WHERE scope_guild_id = %s AND discord_user_id = %s
                    LIMIT 1;
                    """,
                    (scope_guild_id, int(discord_user_id)),
                )
                existing_user_node = cur.fetchone()
                if existing_user_node:
                    merged_aliases = _merge_unique_str_list(
                        existing_user_node.get("aliases"), aliases, 20
                    )
                    cur.execute(
                        """
                        UPDATE kg_nodes
                        SET name = %s,
                            summary = COALESCE(%s, summary),
                            aliases = %s,
                            mention_count = mention_count + 1,
                            updated_at = NOW()
                        WHERE id = %s
                        RETURNING id, guild_id, name, name_norm, node_type, discord_user_id, summary, aliases, mention_count;
                        """,
                        (
                            clean_name,
                            clean_summary,
                            merged_aliases,
                            int(existing_user_node["id"]),
                        ),
                    )
                    return dict(cur.fetchone())

            cur.execute(
                """
                SELECT id, aliases
                FROM kg_nodes
                WHERE scope_guild_id = %s AND name_norm = %s
                LIMIT 1;
                """,
                (scope_guild_id, name_norm),
            )
            prev_same = cur.fetchone()
            merged_aliases = _merge_unique_str_list(
                prev_same.get("aliases") if prev_same else None, aliases, 20
            )
            cur.execute(
                """
                INSERT INTO kg_nodes (
                    guild_id, scope_guild_id, name, name_norm, node_type, discord_user_id, summary, aliases, mention_count
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 1)
                ON CONFLICT (scope_guild_id, name_norm) DO UPDATE
                SET node_type = CASE
                        WHEN kg_nodes.node_type = 'person' THEN 'person'
                        ELSE EXCLUDED.node_type
                    END,
                    discord_user_id = COALESCE(kg_nodes.discord_user_id, EXCLUDED.discord_user_id),
                    summary = COALESCE(EXCLUDED.summary, kg_nodes.summary),
                    aliases = EXCLUDED.aliases,
                    mention_count = kg_nodes.mention_count + 1,
                    updated_at = NOW()
                RETURNING id, guild_id, name, name_norm, node_type, discord_user_id, summary, aliases, mention_count;
                """,
                (
                    guild_id,
                    scope_guild_id,
                    clean_name,
                    name_norm,
                    clean_type,
                    int(discord_user_id) if discord_user_id is not None else None,
                    clean_summary,
                    merged_aliases,
                ),
            )
            return dict(cur.fetchone())


def upsert_kg_edge(
    guild_id: int | None,
    source_name: str,
    relation: str,
    target_name: str,
    *,
    source_type: str = "concept",
    target_type: str = "concept",
    source_user_id: int | None = None,
    target_user_id: int | None = None,
    evidence: str | None = None,
    confidence: float = 0.85,
    source: str = "auto",
    contradicts_relations: list[str] | None = None,
) -> dict[str, Any]:
    """Conecta o actualiza una relación en el Knowledge Graph y reemplaza contradicciones."""
    clean_rel = re.sub(r"\s+", " ", (relation or "").strip())[:60] or "relacionado_con"
    rel_norm = _normalize_kg_key(clean_rel).replace(" ", "_")[:60] or "relacionado_con"
    scope_guild_id = int(guild_id) if guild_id is not None else 0
    clean_source = (source or "auto").strip().lower()[:30] or "auto"
    clean_conf = max(0.0, min(1.0, float(confidence)))
    clean_evidence = re.sub(r"\s+", " ", (evidence or "").strip())[:300] or None

    src_node = upsert_kg_node(
        guild_id=guild_id,
        name=source_name,
        node_type="person" if source_user_id is not None else source_type,
        discord_user_id=source_user_id,
    )
    tgt_node = upsert_kg_node(
        guild_id=guild_id,
        name=target_name,
        node_type="person" if target_user_id is not None else target_type,
        discord_user_id=target_user_id,
    )

    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            if contradicts_relations:
                contra_norms = [
                    _normalize_kg_key(r).replace(" ", "_")[:60]
                    for r in contradicts_relations
                    if r and _normalize_kg_key(r)
                ]
                if contra_norms:
                    if clean_source in ("manual", "correction"):
                        cur.execute(
                            """
                            UPDATE kg_edges
                            SET superseded = TRUE, updated_at = NOW()
                            WHERE scope_guild_id = %s
                              AND source_node_id = %s
                              AND relation_norm = ANY(%s)
                              AND NOT superseded;
                            """,
                            (scope_guild_id, int(src_node["id"]), contra_norms),
                        )
                    else:
                        cur.execute(
                            """
                            UPDATE kg_edges
                            SET superseded = TRUE, updated_at = NOW()
                            WHERE scope_guild_id = %s
                              AND source_node_id = %s
                              AND relation_norm = ANY(%s)
                              AND source NOT IN ('manual', 'correction')
                              AND NOT superseded;
                            """,
                            (scope_guild_id, int(src_node["id"]), contra_norms),
                        )

            cur.execute(
                """
                INSERT INTO kg_edges (
                    guild_id, scope_guild_id, source_node_id, relation, relation_norm,
                    target_node_id, evidence, confidence, weight, source, superseded
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 1, %s, FALSE)
                ON CONFLICT (scope_guild_id, source_node_id, relation_norm, target_node_id) DO UPDATE
                SET relation = EXCLUDED.relation,
                    evidence = COALESCE(EXCLUDED.evidence, kg_edges.evidence),
                    confidence = CASE
                        WHEN EXCLUDED.source IN ('manual', 'correction') THEN GREATEST(kg_edges.confidence, EXCLUDED.confidence, 0.95)
                        ELSE GREATEST(kg_edges.confidence, EXCLUDED.confidence)
                    END,
                    weight = kg_edges.weight + 1,
                    source = CASE
                        WHEN kg_edges.source = 'manual' AND EXCLUDED.source = 'auto' THEN 'manual'
                        WHEN EXCLUDED.source IN ('manual', 'correction') THEN EXCLUDED.source
                        ELSE kg_edges.source
                    END,
                    superseded = FALSE,
                    updated_at = NOW()
                RETURNING id, source_node_id, relation, relation_norm, target_node_id,
                          confidence, weight, source, superseded;
                """,
                (
                    guild_id,
                    scope_guild_id,
                    int(src_node["id"]),
                    clean_rel,
                    rel_norm,
                    int(tgt_node["id"]),
                    clean_evidence,
                    clean_conf,
                    clean_source,
                ),
            )
            edge_row = dict(cur.fetchone())

    edge_row["source_name"] = src_node["name"]
    edge_row["target_name"] = tgt_node["name"]
    return edge_row


def get_kg_nodes_for_guild(guild_id: int | None, limit: int = 300) -> list[dict[str, Any]]:
    """Lista los nodos del Knowledge Graph del servidor ordenados por relevancia."""
    if guild_id is not None:
        sql = """
            SELECT id, guild_id, name, name_norm, node_type, discord_user_id,
                   summary, aliases, mention_count, updated_at
            FROM kg_nodes
            WHERE guild_id = %s OR guild_id IS NULL
            ORDER BY mention_count DESC, updated_at DESC
            LIMIT %s;
        """
        params: tuple[Any, ...] = (int(guild_id), int(limit))
    else:
        sql = """
            SELECT id, guild_id, name, name_norm, node_type, discord_user_id,
                   summary, aliases, mention_count, updated_at
            FROM kg_nodes
            ORDER BY mention_count DESC, updated_at DESC
            LIMIT %s;
        """
        params = (int(limit),)

    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            return [dict(row) for row in cur.fetchall()]


def get_kg_subgraph(
    guild_id: int | None,
    node_ids: list[int],
    user_ids: list[int],
    max_edges: int = 24,
) -> dict[str, Any]:
    """Recupera nodos semilla y sus aristas activas dentro de la red de conocimientos."""
    clean_nids = list({int(n) for n in node_ids if n is not None})
    clean_uids = list({int(u) for u in user_ids if u is not None})
    if not clean_nids and not clean_uids:
        return {"nodes": [], "edges": []}

    scope_clause = "(n.guild_id = %s OR n.guild_id IS NULL)" if guild_id is not None else "TRUE"
    edge_scope = "(e.guild_id = %s OR e.guild_id IS NULL)" if guild_id is not None else "TRUE"

    conds: list[str] = []
    seed_params: list[Any] = [int(guild_id)] if guild_id is not None else []
    if clean_nids:
        conds.append("n.id = ANY(%s)")
        seed_params.append(clean_nids)
    if clean_uids:
        conds.append("n.discord_user_id = ANY(%s)")
        seed_params.append(clean_uids)

    seed_sql = f"""
        SELECT n.id, n.name, n.node_type, n.discord_user_id, n.summary, n.aliases
        FROM kg_nodes n
        WHERE {scope_clause} AND ({' OR '.join(conds)});
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(seed_sql, seed_params)
            seed_nodes = [dict(r) for r in cur.fetchall()]
            seed_ids = [int(n["id"]) for n in seed_nodes]
            if not seed_ids:
                return {"nodes": [], "edges": []}

            edge_params: list[Any] = [int(guild_id)] if guild_id is not None else []
            edge_params.extend([seed_ids, seed_ids, int(max_edges)])
            edge_sql = f"""
                SELECT e.id, e.relation, e.relation_norm, e.evidence, e.confidence,
                       e.weight, e.source, e.updated_at,
                       s.id AS source_id, s.name AS source_name, s.node_type AS source_type, s.discord_user_id AS source_user_id,
                       t.id AS target_id, t.name AS target_name, t.node_type AS target_type, t.discord_user_id AS target_user_id
                FROM kg_edges e
                JOIN kg_nodes s ON s.id = e.source_node_id
                JOIN kg_nodes t ON t.id = e.target_node_id
                WHERE {edge_scope}
                  AND NOT e.superseded
                  AND (e.source_node_id = ANY(%s) OR e.target_node_id = ANY(%s))
                ORDER BY (e.source IN ('manual', 'correction')) DESC, e.confidence DESC, e.updated_at DESC
                LIMIT %s;
            """
            cur.execute(edge_sql, edge_params)
            edges = [dict(r) for r in cur.fetchall()]

    return {"nodes": seed_nodes, "edges": edges}


def get_kg_stats(guild_id: int | None) -> dict[str, int]:
    """Devuelve estadísticas resumidas de nodos, conexiones y apodos."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            if guild_id is not None:
                cur.execute("SELECT COUNT(*) FROM user_aliases WHERE guild_id = %s OR guild_id IS NULL;", (int(guild_id),))
                aliases_count = int(cur.fetchone()[0])
                cur.execute("SELECT COUNT(*) FROM kg_nodes WHERE guild_id = %s OR guild_id IS NULL;", (int(guild_id),))
                nodes_count = int(cur.fetchone()[0])
                cur.execute("SELECT COUNT(*) FROM kg_edges WHERE (guild_id = %s OR guild_id IS NULL) AND NOT superseded;", (int(guild_id),))
                edges_count = int(cur.fetchone()[0])
            else:
                cur.execute("SELECT COUNT(*) FROM user_aliases;")
                aliases_count = int(cur.fetchone()[0])
                cur.execute("SELECT COUNT(*) FROM kg_nodes;")
                nodes_count = int(cur.fetchone()[0])
                cur.execute("SELECT COUNT(*) FROM kg_edges WHERE NOT superseded;")
                edges_count = int(cur.fetchone()[0])
    return {
        "aliases_count": aliases_count,
        "nodes_count": nodes_count,
        "edges_count": edges_count,
    }
