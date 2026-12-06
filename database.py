import difflib
import json
import os
import re
import threading
import unicodedata
from contextlib import contextmanager
from datetime import datetime
from typing import Any

import psycopg2
from dotenv import load_dotenv
from psycopg2 import sql as pg_sql
from psycopg2.extras import Json, RealDictCursor, execute_values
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
_pool_sem: threading.BoundedSemaphore | None = None
_pool_lock = threading.Lock()


def init_pool(minconn: int = 2, maxconn: int | None = None) -> ThreadedConnectionPool:
    """Inicializa el pool de conexiones a PostgreSQL si aún no existe."""
    global _pool, _pool_sem
    if _pool is not None:
        return _pool

    eff_max = (
        max(4, int(maxconn))
        if maxconn is not None
        else max(12, int(os.getenv("DB_POOL_MAXCONN", "24") or 24))
    )
    eff_min = max(1, min(int(minconn), eff_max))

    with _pool_lock:
        if _pool is None:
            _pool = ThreadedConnectionPool(
                minconn=eff_min,
                maxconn=eff_max,
                host=os.getenv("DB_HOST", "localhost"),
                port=int(os.getenv("DB_PORT", "5432")),
                dbname=os.getenv("DB_NAME", "discord_ai_bot"),
                user=os.getenv("DB_USER", "postgres"),
                password=os.getenv("DB_PASSWORD", ""),
                connect_timeout=10,
                keepalives=1,
                keepalives_idle=30,
                keepalives_interval=10,
                keepalives_count=3,
                options="-c client_encoding=UTF8",
            )
            _pool_sem = threading.BoundedSemaphore(eff_max)
    return _pool


def close_pool() -> None:
    """Cierra todas las conexiones activas del pool."""
    global _pool, _pool_sem
    with _pool_lock:
        if _pool is not None:
            _pool.closeall()
            _pool = None
        _pool_sem = None


@contextmanager
def get_conn():
    """Entrega una conexión del pool con control de saturación y commit/rollback automático."""
    pool = init_pool()
    sem = _pool_sem
    if sem is not None:
        sem.acquire()
    conn = None
    try:
        conn = pool.getconn()
        if conn.closed:
            pool.putconn(conn, close=True)
            conn = pool.getconn()
        try:
            with conn.cursor() as chk:
                chk.execute("SELECT 1;")
        except psycopg2.Error:
            pool.putconn(conn, close=True)
            conn = pool.getconn()
        yield conn
        conn.commit()
    except Exception:
        if conn is not None and not conn.closed:
            conn.rollback()
        raise
    finally:
        if conn is not None:
            pool.putconn(conn, close=bool(conn.closed))
        if sem is not None:
            sem.release()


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
    reply_to_message_id: int | None = None,
    parent_channel_id: int | None = None,
    is_thread: bool = False,
    edited_at: datetime | None = None,
) -> int | None:
    """Guarda un mensaje en PostgreSQL evitando duplicados si trae discord_message_id."""
    if discord_message_id is not None:
        sql = """
            INSERT INTO messages (
                guild_id, channel_id, discord_user_id, username, role, content,
                discord_message_id, created_at, reply_to_message_id, parent_channel_id,
                is_thread, edited_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, COALESCE(%s, NOW()), %s, %s, %s, %s)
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
            reply_to_message_id,
            parent_channel_id,
            bool(is_thread),
            edited_at,
        )
    else:
        sql = """
            INSERT INTO messages (
                guild_id, channel_id, discord_user_id, username, role, content,
                created_at, reply_to_message_id, parent_channel_id, is_thread, edited_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, COALESCE(%s, NOW()), %s, %s, %s, %s)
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
            reply_to_message_id,
            parent_channel_id,
            bool(is_thread),
            edited_at,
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
            r.get("reply_to_message_id"),
            r.get("parent_channel_id"),
            bool(r.get("is_thread", False)),
        )
        for r in rows
    ]
    sql = """
        INSERT INTO messages (
            guild_id, channel_id, discord_user_id, username, role, content,
            discord_message_id, created_at, reply_to_message_id, parent_channel_id, is_thread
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
                template="(%s, %s, %s, %s, %s, %s, %s, COALESCE(%s, NOW()), %s, %s, %s)",
                page_size=200,
                fetch=True,
            )
    return len(inserted)


def update_message_content(
    discord_message_id: int,
    new_content: str,
    edited_at: datetime | None = None,
) -> bool:
    """Actualiza el contenido de un mensaje editado en Discord sin perder el registro original."""
    clean = (new_content or "").strip()
    if not clean:
        return False
    sql = """
        UPDATE messages
        SET content = %s,
            edited_at = COALESCE(%s, NOW())
        WHERE discord_message_id = %s
          AND content IS DISTINCT FROM %s;
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (clean, edited_at, int(discord_message_id), clean))
            return cur.rowcount > 0


def get_message_by_discord_id(discord_message_id: int) -> dict[str, Any] | None:
    """Recupera un mensaje específico por su discord_message_id."""
    sql = """
        SELECT id, guild_id, channel_id, discord_user_id, username, role, content,
               discord_message_id, reply_to_message_id, parent_channel_id, is_thread,
               created_at, edited_at
        FROM messages
        WHERE discord_message_id = %s
        LIMIT 1;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (int(discord_message_id),))
            row = cur.fetchone()
    return dict(row) if row else None


def get_recent_messages(channel_id: int, limit: int = 20) -> list[dict[str, Any]]:
    """Devuelve los últimos `limit` mensajes de un canal en orden cronológico."""
    sql = """
        SELECT id, guild_id, channel_id, discord_user_id, username, role, content,
               discord_message_id, reply_to_message_id, parent_channel_id, is_thread,
               created_at, edited_at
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


_SPANISH_FTS_STOPWORDS = frozenset({
    "de", "la", "el", "en", "que", "un", "una", "unos", "unas", "por", "con",
    "para", "como", "los", "las", "del", "al", "se", "lo", "me", "te", "le",
    "les", "nos", "es", "son", "fue", "era", "muy", "mas", "pero", "si", "no",
    "yo", "tu", "su", "sus", "mi", "mis", "ya", "ni", "o", "u", "y", "a",
    "ultron", "quien", "cual", "cuando", "donde", "como", "sobre", "algo",
    "esto", "eso", "esta", "este", "ese", "esa", "aqui", "alla", "ser", "hay",
    "tiene", "tengo", "tienes", "hacer", "hizo", "dijo", "dice", "vez", "hoy",
})


def _build_spanish_or_tsquery(query_text: str, max_terms: int = 12) -> str:
    """Construye una consulta to_tsquery segura con OR para aprovechar índices GIN en lenguaje natural."""
    nfkd = unicodedata.normalize("NFKD", (query_text or "").lower())
    plain = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    tokens = re.findall(r"[a-z0-9ñ]{2,}", plain)
    filtered: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        if tok in _SPANISH_FTS_STOPWORDS:
            continue
        if tok not in seen:
            seen.add(tok)
            filtered.append(tok)
            if len(filtered) >= max_terms:
                break
    if not filtered:
        # Fallback to any valid >=2-char tokens if everything was stopwords
        for tok in tokens:
            if tok not in seen:
                seen.add(tok)
                filtered.append(tok)
                if len(filtered) >= 6:
                    break
    return " | ".join(filtered)


def _build_channel_privacy_clause(
    col_guild: str,
    col_chan: str,
    channel_id: int | None,
    guild_id: int | None,
    allowed_channel_ids: list[int] | None = None,
    col_parent: str | None = None,
    allow_null_channel: bool = False,
) -> tuple[str, list[Any]]:
    """Construye cláusula SQL estricta que impide fugas entre servidores y canales privados."""
    if guild_id is None:
        if channel_id is not None:
            return f"{col_chan} = %s", [int(channel_id)]
        return "FALSE", []

    if allowed_channel_ids is not None:
        clean_allowed = list({int(c) for c in allowed_channel_ids if c is not None})
        if not clean_allowed:
            if channel_id is not None:
                clean_allowed = [int(channel_id)]
            else:
                return "FALSE", []
        if col_parent:
            chan_cond = f"({col_chan} = ANY(%s) OR {col_parent} = ANY(%s))"
            chan_params: list[Any] = [clean_allowed, clean_allowed]
        elif allow_null_channel:
            chan_cond = f"({col_chan} IS NULL OR {col_chan} = ANY(%s))"
            chan_params = [clean_allowed]
        else:
            chan_cond = f"{col_chan} = ANY(%s)"
            chan_params = [clean_allowed]
        return f"({col_guild} = %s AND {chan_cond})", [int(guild_id)] + chan_params

    return f"{col_guild} = %s", [int(guild_id)]


def search_messages_history(
    guild_id: int | None,
    channel_id: int | None,
    query_text: str = "",
    *,
    allowed_channel_ids: list[int] | None = None,
    user_ids: list[int] | None = None,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Busca en mensajes históricos originales vía índice GIN FTS y filtros cronológicos/de usuario."""
    scope_sql, params = _build_channel_privacy_clause(
        "guild_id",
        "channel_id",
        channel_id,
        guild_id,
        allowed_channel_ids=allowed_channel_ids,
        col_parent="parent_channel_id",
    )
    if scope_sql == "FALSE":
        return []

    conds = [scope_sql, "role = 'user'"]
    or_tsq = _build_spanish_or_tsquery(query_text)
    rank_expr = "0.0::real"

    clean_uids = [int(u) for u in (user_ids or []) if u is not None]
    if clean_uids:
        conds.append("discord_user_id = ANY(%s)")
        params.append(clean_uids)
    if start_time is not None:
        conds.append("created_at >= %s")
        params.append(start_time)
    if end_time is not None:
        conds.append("created_at <= %s")
        params.append(end_time)

    if or_tsq:
        conds.append("to_tsvector('spanish', COALESCE(content, '')) @@ to_tsquery('spanish', %s)")
        params.append(or_tsq)
        rank_expr = "ts_rank_cd(to_tsvector('spanish', COALESCE(content, '')), to_tsquery('spanish', %s))"
        select_params: list[Any] = [or_tsq]
        order_by = "fts_rank DESC, created_at DESC, id DESC"
    elif start_time is not None or end_time is not None or clean_uids:
        select_params = []
        order_by = "created_at DESC, id DESC"
    else:
        return []

    # Do not inject exact messages from the last 10 minutes of the current channel (already in recent window)
    sql = f"""
        SELECT id, guild_id, channel_id, discord_user_id, username, role, content,
               discord_message_id, reply_to_message_id, is_thread, created_at,
               {rank_expr} AS fts_rank
        FROM messages
        WHERE {' AND '.join(conds)}
        ORDER BY {order_by}
        LIMIT %s;
    """
    final_params = select_params + params + [max(1, min(30, int(limit)))]
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, final_params)
            return [dict(r) for r in cur.fetchall()]


def search_messages_between_users(
    guild_id: int | None,
    user_id_a: int,
    user_id_b: int,
    *,
    channel_id: int | None = None,
    allowed_channel_ids: list[int] | None = None,
    limit: int = 12,
) -> list[dict[str, Any]]:
    """Recupera interacciones históricas cercanas entre dos miembros respetando permisos de canal."""
    scope_sql, params = _build_channel_privacy_clause(
        "m1.guild_id",
        "m1.channel_id",
        channel_id,
        guild_id,
        allowed_channel_ids=allowed_channel_ids,
        col_parent="m1.parent_channel_id",
    )
    if scope_sql == "FALSE":
        return []

    sql = f"""
        SELECT DISTINCT ON (m1.id)
               m1.id, m1.channel_id, m1.discord_user_id, m1.username, m1.content,
               m1.discord_message_id, m1.reply_to_message_id, m1.created_at
        FROM messages m1
        JOIN messages m2
          ON m2.channel_id = m1.channel_id
         AND m2.discord_user_id = %s
         AND m2.role = 'user'
         AND ABS(EXTRACT(EPOCH FROM (m1.created_at - m2.created_at))) <= 600
        WHERE {scope_sql}
          AND m1.discord_user_id = %s
          AND m1.role = 'user'
        ORDER BY m1.id DESC
        LIMIT %s;
    """
    exec_params: list[Any] = [int(user_id_b)] + params + [int(user_id_a), max(2, min(20, int(limit) // 2))]
    # Also fetch B's turns near A
    sql_rev = f"""
        SELECT DISTINCT ON (m1.id)
               m1.id, m1.channel_id, m1.discord_user_id, m1.username, m1.content,
               m1.discord_message_id, m1.reply_to_message_id, m1.created_at
        FROM messages m1
        JOIN messages m2
          ON m2.channel_id = m1.channel_id
         AND m2.discord_user_id = %s
         AND m2.role = 'user'
         AND ABS(EXTRACT(EPOCH FROM (m1.created_at - m2.created_at))) <= 600
        WHERE {scope_sql}
          AND m1.discord_user_id = %s
          AND m1.role = 'user'
        ORDER BY m1.id DESC
        LIMIT %s;
    """
    rev_params: list[Any] = [int(user_id_a)] + params + [int(user_id_b), max(2, min(20, int(limit) // 2))]

    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, exec_params)
            rows_a = [dict(r) for r in cur.fetchall()]
            cur.execute(sql_rev, rev_params)
            rows_b = [dict(r) for r in cur.fetchall()]

    combined = {int(r["id"]): r for r in rows_a + rows_b}
    ordered = sorted(combined.values(), key=lambda x: (x.get("created_at") or datetime.min, int(x["id"])))
    return ordered[-max(2, int(limit)):]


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
    """Borra únicamente el historial reciente de un canal y reinicia su puntero sin tocar user_facts."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM messages WHERE channel_id = %s;", (channel_id,))
            deleted = cur.rowcount
            cur.execute(
                "UPDATE channel_profiles SET last_consolidated_message_id = 0, last_fetched_discord_message_id = 0 WHERE channel_id = %s;",
                (channel_id,),
            )
            return deleted


def normalize_fact(text: str) -> str:
    """Normaliza un texto para comparar similitud y evitar duplicados."""
    cleaned = re.sub(r"\s+", " ", text.strip().lower())
    return cleaned.strip(" .,:;!?¡¿\"'")


_NEGATION_FACT_RE = re.compile(
    r"\b(?:no|nunca|jamas|jamás|tampoco|ningun|ningún|ninguna|ninguno|ni|dejo de|dejó de|ya no)\b",
    re.IGNORECASE,
)


def _has_negation(text: str) -> bool:
    return bool(_NEGATION_FACT_RE.search(text or ""))


def _strip_negation(text_norm: str) -> str:
    return re.sub(r"\b(?:ya\s+no|dejo\s+de|dejó\s+de|no|nunca|jamas|jamás|tampoco)\b", " ", text_norm or "").strip()


def _is_duplicate_fact(candidate_norm: str, existing_norms: list[str], threshold: float = 0.85) -> bool:
    cand_neg = _has_negation(candidate_norm)
    for existing in existing_norms:
        if not existing:
            continue
        if candidate_norm == existing:
            return True
        if cand_neg != _has_negation(existing):
            continue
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
    *,
    guild_id: int | None = None,
    channel_id: int | None = None,
    status: str | None = None,
    confidence: float | None = None,
    asserted_by_user_id: int | None = None,
    source_message_id: int | None = None,
    valid_until: datetime | None = None,
) -> int | None:
    """Guarda un dato del usuario con estado epistémico (confirmed/unverified/rumor) y sin borrar contradicciones previas."""
    clean_fact = re.sub(r"\s+", " ", fact).strip()
    if not clean_fact:
        return None

    candidate_norm = normalize_fact(clean_fact)
    if not candidate_norm:
        return None

    clean_src = (source or "auto").strip().lower()[:30] or "auto"
    if status is not None:
        eff_status = status.strip().lower()[:24] or "unverified"
    elif clean_src in ("manual", "correction"):
        eff_status = "confirmed"
    else:
        eff_status = "unverified"

    if confidence is not None:
        eff_conf = max(0.0, min(1.0, float(confidence)))
    elif eff_status == "confirmed":
        eff_conf = 0.95
    elif eff_status == "rumor":
        eff_conf = 0.45
    elif clean_src == "history":
        eff_conf = 0.70
    else:
        eff_conf = 0.65

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO users (discord_user_id, username, display_name, first_seen, last_seen)
                VALUES (%s, %s, %s, NOW(), NOW())
                ON CONFLICT (discord_user_id) DO NOTHING;
                """,
                (int(discord_user_id), f"user_{int(discord_user_id)}", f"User {int(discord_user_id)}"),
            )
            cur.execute(
                """
                SELECT id, fact, status
                FROM user_facts
                WHERE discord_user_id = %s
                  AND status <> 'superseded'
                  AND (valid_until IS NULL OR valid_until > NOW());
                """,
                (int(discord_user_id),),
            )
            active_rows = cur.fetchall()
            existing_norms = [normalize_fact(row[1]) for row in active_rows]
            if _is_duplicate_fact(candidate_norm, existing_norms):
                return None

            cur.execute(
                """
                INSERT INTO user_facts (
                    discord_user_id, fact, source, guild_id, channel_id, status,
                    confidence, asserted_by_user_id, source_message_id, valid_until
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id;
                """,
                (
                    int(discord_user_id),
                    clean_fact,
                    clean_src,
                    guild_id,
                    channel_id,
                    eff_status,
                    eff_conf,
                    asserted_by_user_id,
                    source_message_id,
                    valid_until,
                ),
            )
            new_id = int(cur.fetchone()[0])

            # Solo un hecho confirmado marca como obsoleta una afirmación de polaridad opuesta
            if eff_status == "confirmed":
                cand_neg = _has_negation(candidate_norm)
                cand_stem = re.sub(r"\s+", " ", _strip_negation(candidate_norm))
                supersede_ids: list[int] = []
                for old_id, old_fact, old_status in active_rows:
                    old_norm = normalize_fact(old_fact)
                    if _has_negation(old_norm) == cand_neg:
                        continue
                    old_stem = re.sub(r"\s+", " ", _strip_negation(old_norm))
                    if len(cand_stem) >= 6 and len(old_stem) >= 6:
                        ratio = difflib.SequenceMatcher(None, cand_stem, old_stem).ratio()
                        if ratio >= 0.72 or cand_stem in old_stem or old_stem in cand_stem:
                            supersede_ids.append(int(old_id))
                if supersede_ids:
                    cur.execute(
                        "UPDATE user_facts SET status = 'superseded', superseded_by = %s WHERE id = ANY(%s);",
                        (new_id, supersede_ids),
                    )

            return new_id


def get_user_facts(discord_user_id: int) -> list[dict[str, Any]]:
    """Lista los hechos activos guardados para un usuario en orden de creación."""
    sql = """
        SELECT id, discord_user_id, fact, source, status, confidence, guild_id,
               channel_id, asserted_by_user_id, source_message_id, valid_until, created_at
        FROM user_facts
        WHERE discord_user_id = %s
          AND status <> 'superseded'
          AND (valid_until IS NULL OR valid_until > NOW())
        ORDER BY id ASC;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (int(discord_user_id),))
            return [dict(row) for row in cur.fetchall()]


def get_facts_for_users(
    user_ids: list[int],
    guild_id: int | None = None,
    allowed_channel_ids: list[int] | None = None,
) -> dict[int, list[dict[str, Any]]]:
    """Obtiene hechos vigentes de varios usuarios respetando aislamiento de servidor y canales."""
    unique_ids = list({int(uid) for uid in user_ids if uid is not None})
    if not unique_ids:
        return {}

    conds = [
        "uf.discord_user_id = ANY(%s)",
        "uf.status <> 'superseded'",
        "(uf.valid_until IS NULL OR uf.valid_until > NOW())",
    ]
    params: list[Any] = [unique_ids]
    if guild_id is not None:
        conds.append("(uf.guild_id IS NULL OR uf.guild_id = %s)")
        params.append(int(guild_id))
        if allowed_channel_ids is not None:
            clean_allowed = [int(c) for c in allowed_channel_ids if c is not None]
            if clean_allowed:
                conds.append("(uf.channel_id IS NULL OR uf.channel_id = ANY(%s))")
                params.append(clean_allowed)
            else:
                conds.append("uf.channel_id IS NULL")
    else:
        conds.append("uf.guild_id IS NULL")

    sql = f"""
        SELECT uf.id,
               uf.discord_user_id,
               uf.fact,
               uf.source,
               uf.status,
               uf.confidence,
               uf.guild_id,
               uf.channel_id,
               uf.source_message_id,
               uf.valid_until,
               uf.created_at,
               u.username,
               u.display_name
        FROM user_facts uf
        JOIN users u ON u.discord_user_id = uf.discord_user_id
        WHERE {' AND '.join(conds)}
        ORDER BY uf.discord_user_id ASC, uf.id ASC;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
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
    parent_channel_id: int | None = None,
) -> int:
    """Guarda un episodio consolidado del historial evitando duplicar el mismo rango de mensajes."""
    sql = """
        INSERT INTO memory_episodes (
            guild_id, channel_id, parent_channel_id, channel_name, start_message_id, end_message_id,
            start_time, end_time, message_count, participants, topic, summary,
            key_points, embedding, embedding_dim
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (channel_id, start_message_id, end_message_id)
            WHERE start_message_id IS NOT NULL AND end_message_id IS NOT NULL
        DO NOTHING
        RETURNING id;
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                sql,
                (
                    guild_id,
                    channel_id,
                    parent_channel_id,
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
            row = cur.fetchone()
            if row:
                return int(row[0])
            if start_message_id is not None and end_message_id is not None:
                cur.execute(
                    """
                    SELECT id FROM memory_episodes
                    WHERE channel_id = %s AND start_message_id = %s AND end_message_id = %s
                    LIMIT 1;
                    """,
                    (channel_id, start_message_id, end_message_id),
                )
                existing = cur.fetchone()
                if existing:
                    return int(existing[0])
    return 0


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
    allowed_channel_ids: list[int] | None = None,
) -> list[dict[str, Any]]:
    """Obtiene episodios candidatos combinando coincidencias GIN FTS en toda la historia + pool reciente."""
    scope_sql, scope_params = _build_channel_privacy_clause(
        "guild_id",
        "channel_id",
        channel_id,
        guild_id,
        allowed_channel_ids=allowed_channel_ids,
        col_parent="parent_channel_id",
    )
    if scope_sql == "FALSE":
        return []

    or_tsq = _build_spanish_or_tsquery(query_text)
    if or_tsq:
        sql = f"""
            WITH lexical_hits AS (
                SELECT id, guild_id, channel_id, channel_name, start_message_id, end_message_id,
                       start_time, end_time, message_count, participants, topic, summary, key_points,
                       embedding, embedding_dim,
                       ts_rank_cd(
                           to_tsvector(
                               'spanish',
                               COALESCE(topic, '') || ' ' || COALESCE(summary, '') || ' ' || COALESCE(key_points, '')
                           ),
                           to_tsquery('spanish', %s)
                       ) AS fts_rank
                FROM memory_episodes
                WHERE {scope_sql}
                  AND to_tsvector(
                          'spanish',
                          COALESCE(topic, '') || ' ' || COALESCE(summary, '') || ' ' || COALESCE(key_points, '')
                      ) @@ to_tsquery('spanish', %s)
                ORDER BY fts_rank DESC, end_time DESC NULLS LAST, id DESC
                LIMIT 120
            ),
            recent_pool AS (
                SELECT id, guild_id, channel_id, channel_name, start_message_id, end_message_id,
                       start_time, end_time, message_count, participants, topic, summary, key_points,
                       embedding, embedding_dim,
                       ts_rank_cd(
                           to_tsvector(
                               'spanish',
                               COALESCE(topic, '') || ' ' || COALESCE(summary, '') || ' ' || COALESCE(key_points, '')
                           ),
                           to_tsquery('spanish', %s)
                       ) AS fts_rank
                FROM memory_episodes
                WHERE {scope_sql}
                ORDER BY end_time DESC NULLS LAST, id DESC
                LIMIT 220
            ),
            merged AS (
                SELECT * FROM lexical_hits
                UNION ALL
                SELECT * FROM recent_pool
            )
            SELECT DISTINCT ON (id)
                   id, guild_id, channel_id, channel_name, start_message_id, end_message_id,
                   start_time, end_time, message_count, participants, topic, summary, key_points,
                   embedding, embedding_dim, fts_rank
            FROM merged
            ORDER BY id, fts_rank DESC;
        """
        params: list[Any] = [or_tsq] + scope_params + [or_tsq, or_tsq] + scope_params
    else:
        sql = f"""
            SELECT id, guild_id, channel_id, channel_name, start_message_id, end_message_id,
                   start_time, end_time, message_count, participants, topic, summary, key_points,
                   embedding, embedding_dim, 0.0::real AS fts_rank
            FROM memory_episodes
            WHERE {scope_sql}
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


def get_episodes_by_time_range(
    guild_id: int | None,
    channel_id: int | None,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    *,
    allowed_channel_ids: list[int] | None = None,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Recupera episodios que cubren un rango temporal específico respetando permisos de canal."""
    scope_sql, params = _build_channel_privacy_clause(
        "guild_id",
        "channel_id",
        channel_id,
        guild_id,
        allowed_channel_ids=allowed_channel_ids,
        col_parent="parent_channel_id",
    )
    if scope_sql == "FALSE":
        return []

    conds = [scope_sql]
    if start_time is not None:
        conds.append("COALESCE(end_time, start_time, created_at) >= %s")
        params.append(start_time)
    if end_time is not None:
        conds.append("COALESCE(start_time, end_time, created_at) <= %s")
        params.append(end_time)

    sql = f"""
        SELECT id, guild_id, channel_id, channel_name, start_message_id, end_message_id,
               start_time, end_time, message_count, participants, topic, summary, key_points
        FROM memory_episodes
        WHERE {' AND '.join(conds)}
        ORDER BY COALESCE(end_time, created_at) DESC, id DESC
        LIMIT %s;
    """
    params.append(max(1, min(20, int(limit))))
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]


def add_server_lore(
    guild_id: int | None,
    channel_id: int | None,
    category: str,
    title: str,
    description: str,
    source: str = "auto",
    embedding: bytes | None = None,
    embedding_dim: int | None = None,
    *,
    status: str | None = None,
    confidence: float | None = None,
    event_time: datetime | None = None,
    source_message_id: int | None = None,
) -> int | None:
    """Guarda un chiste interno, apodo o tradición en server_lore evitando duplicados."""
    clean_title = re.sub(r"\s+", " ", title).strip()
    clean_desc = re.sub(r"\s+", " ", description).strip()
    clean_cat = re.sub(r"\s+", " ", category or "general").strip().lower()[:40] or "general"
    if not clean_title or not clean_desc:
        return None

    clean_src = (source or "auto").strip().lower()[:30] or "auto"
    eff_status = (status or ("confirmed" if clean_src == "manual" else "unverified")).strip().lower()[:24]
    eff_conf = float(confidence) if confidence is not None else (0.95 if eff_status == "confirmed" else 0.70)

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
                    source, status, confidence, event_time, source_message_id, embedding, embedding_dim
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id;
                """,
                (
                    guild_id,
                    channel_id,
                    clean_cat,
                    clean_title,
                    clean_desc,
                    clean_src,
                    eff_status,
                    eff_conf,
                    event_time,
                    source_message_id,
                    psycopg2.Binary(embedding) if embedding is not None else None,
                    embedding_dim,
                ),
            )
            return int(cur.fetchone()[0])


def get_server_lore(
    guild_id: int | None,
    limit: int = 50,
    channel_id: int | None = None,
    allowed_channel_ids: list[int] | None = None,
) -> list[dict[str, Any]]:
    """Lista la cultura/lore guardado del servidor respetando permisos de canal."""
    scope_sql, params = _build_channel_privacy_clause(
        "guild_id",
        "channel_id",
        channel_id,
        guild_id,
        allowed_channel_ids=allowed_channel_ids,
        allow_null_channel=True,
    )
    if scope_sql == "FALSE":
        return []
    sql = f"""
        SELECT id, guild_id, channel_id, category, title, description, source,
               status, confidence, event_time, created_at
        FROM server_lore
        WHERE {scope_sql}
        ORDER BY id ASC
        LIMIT %s;
    """
    params.append(int(limit))

    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            return [dict(row) for row in cur.fetchall()]


def get_lore_for_search(
    guild_id: int | None,
    query_text: str = "",
    channel_id: int | None = None,
    allowed_channel_ids: list[int] | None = None,
) -> list[dict[str, Any]]:
    """Obtiene registros de server_lore combinando GIN FTS en toda la historia + pool reciente y privacidad."""
    scope_sql, scope_params = _build_channel_privacy_clause(
        "guild_id",
        "channel_id",
        channel_id,
        guild_id,
        allowed_channel_ids=allowed_channel_ids,
        allow_null_channel=True,
    )
    if scope_sql == "FALSE":
        return []

    or_tsq = _build_spanish_or_tsquery(query_text)
    if or_tsq:
        sql = f"""
            WITH lexical_hits AS (
                SELECT id, guild_id, channel_id, category, title, description, source,
                       status, confidence, event_time, embedding, embedding_dim, created_at,
                       ts_rank_cd(
                           to_tsvector('spanish', COALESCE(title, '') || ' ' || COALESCE(description, '')),
                           to_tsquery('spanish', %s)
                       ) AS fts_rank
                FROM server_lore
                WHERE {scope_sql}
                  AND to_tsvector('spanish', COALESCE(title, '') || ' ' || COALESCE(description, '')) @@ to_tsquery('spanish', %s)
                ORDER BY fts_rank DESC, created_at DESC, id DESC
                LIMIT 100
            ),
            recent_pool AS (
                SELECT id, guild_id, channel_id, category, title, description, source,
                       status, confidence, event_time, embedding, embedding_dim, created_at,
                       ts_rank_cd(
                           to_tsvector('spanish', COALESCE(title, '') || ' ' || COALESCE(description, '')),
                           to_tsquery('spanish', %s)
                       ) AS fts_rank
                FROM server_lore
                WHERE {scope_sql}
                ORDER BY created_at DESC, id DESC
                LIMIT 140
            ),
            merged AS (
                SELECT * FROM lexical_hits
                UNION ALL
                SELECT * FROM recent_pool
            )
            SELECT DISTINCT ON (id)
                   id, guild_id, channel_id, category, title, description, source,
                   status, confidence, event_time, embedding, embedding_dim, created_at, fts_rank
            FROM merged
            ORDER BY id, fts_rank DESC;
        """
        params: list[Any] = [or_tsq] + scope_params + [or_tsq, or_tsq] + scope_params
    else:
        sql = f"""
            SELECT id, guild_id, channel_id, category, title, description, source,
                   status, confidence, event_time, embedding, embedding_dim, created_at,
                   0.0::real AS fts_rank
            FROM server_lore
            WHERE {scope_sql}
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
    parent_channel_id: int | None = None,
) -> None:
    """Crea o actualiza el resumen panorámico consolidado de un canal."""
    sql = """
        INSERT INTO channel_profiles (
            channel_id, guild_id, parent_channel_id, channel_name, overall_summary, main_topics,
            running_jokes, last_consolidated_message_id, total_messages_analyzed, updated_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
        ON CONFLICT (channel_id) DO UPDATE
        SET guild_id = COALESCE(EXCLUDED.guild_id, channel_profiles.guild_id),
            parent_channel_id = COALESCE(EXCLUDED.parent_channel_id, channel_profiles.parent_channel_id),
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
                    parent_channel_id,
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
        SELECT channel_id, guild_id, parent_channel_id, channel_name, overall_summary, main_topics,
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
    parent_channel_id: int | None = None,
) -> None:
    """Guarda el último discord_message_id leído de Discord para reanudar sin empezar de cero."""
    sql = """
        INSERT INTO channel_profiles (
            channel_id, guild_id, parent_channel_id, channel_name, overall_summary, main_topics,
            running_jokes, last_consolidated_message_id, last_fetched_discord_message_id,
            total_messages_analyzed, updated_at
        )
        VALUES (%s, %s, %s, %s, %s, '', '', 0, %s, 0, NOW())
        ON CONFLICT (channel_id) DO UPDATE
        SET guild_id = COALESCE(EXCLUDED.guild_id, channel_profiles.guild_id),
            parent_channel_id = COALESCE(EXCLUDED.parent_channel_id, channel_profiles.parent_channel_id),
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
                    parent_channel_id,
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
    parent_channel_id: int | None = None,
) -> None:
    """Actualiza el puntero de progreso tras cada bloque consolidado para no perder avance."""
    sql = """
        INSERT INTO channel_profiles (
            channel_id, guild_id, parent_channel_id, channel_name, overall_summary, main_topics,
            running_jokes, last_consolidated_message_id, total_messages_analyzed, updated_at
        )
        VALUES (%s, %s, %s, %s, %s, '', '', %s, %s, NOW())
        ON CONFLICT (channel_id) DO UPDATE
        SET guild_id = COALESCE(EXCLUDED.guild_id, channel_profiles.guild_id),
            parent_channel_id = COALESCE(EXCLUDED.parent_channel_id, channel_profiles.parent_channel_id),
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
                    parent_channel_id,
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
            finished_at = CASE WHEN %s IN ('completed', 'failed', 'interrupted') THEN NOW() ELSE finished_at END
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


def recover_stale_ingestion_jobs() -> int:
    """Marca como interrumpidos los trabajos de ingesta huérfanos tras un cierre abrupto."""
    sql = """
        UPDATE ingestion_jobs
        SET status = 'interrupted',
            error_message = COALESCE(error_message, 'Interrumpido por reinicio del bot.'),
            finished_at = NOW()
        WHERE status IN ('running', 'consolidating')
          AND finished_at IS NULL;
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql)
            return int(cur.rowcount)


def get_channel_stats(channel_id: int, guild_id: int | None) -> dict[str, Any]:
    """Devuelve métricas resumidas del canal y servidor para !estado."""
    scope_gid = int(guild_id) if guild_id is not None else 0
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM messages WHERE channel_id = %s;", (channel_id,))
            channel_messages = int(cur.fetchone()[0])

            cur.execute("SELECT COUNT(*) FROM memory_episodes WHERE channel_id = %s;", (channel_id,))
            channel_episodes = int(cur.fetchone()[0])

            cur.execute(
                """
                SELECT COUNT(*)
                FROM messages m
                LEFT JOIN channel_profiles cp ON cp.channel_id = m.channel_id
                WHERE m.channel_id = %s
                  AND m.id > COALESCE(cp.last_consolidated_message_id, 0);
                """,
                (channel_id,),
            )
            unconsolidated = int(cur.fetchone()[0])

            cur.execute("SELECT COUNT(*) FROM user_facts WHERE status <> 'superseded';")
            total_facts = int(cur.fetchone()[0])

            if guild_id is not None:
                cur.execute("SELECT COUNT(*) FROM server_lore WHERE guild_id = %s;", (guild_id,))
                lore_count = int(cur.fetchone()[0])
                cur.execute("SELECT COUNT(*) FROM training_examples WHERE guild_id = %s OR guild_id IS NULL;", (guild_id,))
                training_count = int(cur.fetchone()[0])
                cur.execute("SELECT COUNT(*) FROM web_knowledge WHERE guild_id = %s OR guild_id IS NULL;", (guild_id,))
                web_knowledge_count = int(cur.fetchone()[0])
            else:
                cur.execute("SELECT COUNT(*) FROM server_lore WHERE guild_id IS NULL AND channel_id = %s;", (channel_id,))
                lore_count = int(cur.fetchone()[0])
                cur.execute("SELECT COUNT(*) FROM training_examples WHERE guild_id IS NULL;", )
                training_count = int(cur.fetchone()[0])
                cur.execute("SELECT COUNT(*) FROM web_knowledge WHERE guild_id IS NULL;")
                web_knowledge_count = int(cur.fetchone()[0])

            cur.execute("SELECT COUNT(*) FROM kg_nodes WHERE scope_guild_id = %s;", (scope_gid,))
            kg_nodes_count = int(cur.fetchone()[0])
            cur.execute("SELECT COUNT(*) FROM kg_edges WHERE scope_guild_id = %s AND NOT superseded;", (scope_gid,))
            kg_edges_count = int(cur.fetchone()[0])
            cur.execute("SELECT COUNT(*) FROM user_aliases WHERE scope_guild_id = %s;", (scope_gid,))
            user_aliases_count = int(cur.fetchone()[0])

            cur.execute("SELECT COUNT(*) FROM ultron_thoughts;")
            thoughts_count = int(cur.fetchone()[0])

            cur.execute("SELECT COUNT(*) FROM user_profiles;")
            profiles_count = int(cur.fetchone()[0])

    evo = get_evolution_settings()
    return {
        "channel_messages": channel_messages,
        "channel_episodes": channel_episodes,
        "unconsolidated_messages": unconsolidated,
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
    """Obtiene la configuración y estado actual de evolución de personalidad en una sola consulta."""
    env_flag = os.getenv("EVOLUTION_ENABLED", "true").strip().lower()
    keys = [
        "evolution_enabled",
        "evolution_message_interval",
        "last_evolution_message_id",
        "personality_version",
        "current_mood",
        "learned_slang",
    ]
    cfg: dict[str, str] = {}
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT key, value FROM bot_config WHERE key = ANY(%s);", (keys,))
            for k, v in cur.fetchall():
                cfg[str(k)] = str(v)

    raw_enabled = (cfg.get("evolution_enabled", env_flag) or env_flag).strip().lower()
    enabled = raw_enabled in ("true", "1", "on", "si", "sí")
    try:
        interval = max(10, int(cfg.get("evolution_message_interval", "45") or "45"))
    except ValueError:
        interval = 45
    try:
        last_msg_id = int(cfg.get("last_evolution_message_id", "0") or "0")
    except ValueError:
        last_msg_id = 0
    try:
        version = int(cfg.get("personality_version", "1") or "1")
    except ValueError:
        version = 1

    return {
        "enabled": enabled,
        "interval": interval,
        "last_message_id": last_msg_id,
        "version": version,
        "mood": cfg.get("current_mood", "sarcástico, observador y con humor ácido") or "",
        "slang": cfg.get("learned_slang", "") or "",
    }


def get_gaming_mode_settings() -> dict[str, Any]:
    """Obtiene la configuración persistente del modo de juego y su política de memoria."""
    env_enabled = os.getenv("GAMING_MODE_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
    env_policy = (os.getenv("GAMING_MEMORY_POLICY", "throttle") or "throttle").strip().lower()
    if env_policy not in ("throttle", "defer", "normal"):
        env_policy = "throttle"
    cfg: dict[str, str] = {}
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT key, value FROM bot_config WHERE key IN ('gaming_mode_enabled', 'gaming_mode_auto', 'gaming_memory_policy');"
            )
            for k, v in cur.fetchall():
                cfg[str(k)] = str(v)
    raw_en = cfg.get("gaming_mode_enabled")
    enabled = env_enabled if raw_en is None else raw_en.strip().lower() in ("1", "true", "on", "si", "sí")
    auto = (cfg.get("gaming_mode_auto", "false") or "false").strip().lower() in ("1", "true", "on", "si", "sí")
    raw_pol = (cfg.get("gaming_memory_policy") or env_policy).strip().lower()
    policy = raw_pol if raw_pol in ("throttle", "defer", "normal") else env_policy
    return {"enabled": enabled, "auto": auto, "policy": policy}


def set_gaming_mode_settings(
    enabled: bool | None = None,
    auto: bool | None = None,
    policy: str | None = None,
) -> dict[str, Any]:
    """Persiste el estado del modo de juego, detección automática y política BGE-M3/memoria."""
    if enabled is not None:
        set_config("gaming_mode_enabled", "true" if enabled else "false")
    if auto is not None:
        set_config("gaming_mode_auto", "true" if auto else "false")
    if policy is not None:
        clean_p = policy.strip().lower()
        if clean_p not in ("throttle", "defer", "normal"):
            clean_p = "throttle"
        set_config("gaming_memory_policy", clean_p)
    return get_gaming_mode_settings()


def set_evolution_enabled(enabled: bool, interval: int | None = None) -> dict[str, Any]:
    """Activa/desactiva la auto-evolución y opcionalmente ajusta el intervalo."""
    set_config("evolution_enabled", "true" if enabled else "false")
    if interval is not None:
        set_config("evolution_message_interval", str(max(10, int(interval))))
    return get_evolution_settings()


def count_human_messages_after(message_id: int, guild_id: int | None = None) -> int:
    """Cuenta mensajes humanos posteriores a un ID (opcionalmente filtrado por guild)."""
    if guild_id is not None:
        sql = "SELECT COUNT(*) FROM messages WHERE role = 'user' AND id > %s AND guild_id = %s;"
        params: tuple[Any, ...] = (message_id, int(guild_id))
    else:
        sql = "SELECT COUNT(*) FROM messages WHERE role = 'user' AND id > %s;"
        params = (message_id,)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return int(cur.fetchone()[0])


def get_latest_message_id() -> int:
    """Devuelve el mayor ID en `messages` (o 0 si está vacía)."""
    sql = "SELECT COALESCE(MAX(id), 0) FROM messages;"
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql)
            return int(cur.fetchone()[0])


def get_recent_global_messages(limit: int = 50, guild_id: int | None = None) -> list[dict[str, Any]]:
    """Devuelve los últimos mensajes del servidor en orden cronológico (sin fugas entre guilds)."""
    if guild_id is not None:
        sql = """
            SELECT id, guild_id, channel_id, discord_user_id, username, role, content, created_at
            FROM messages
            WHERE guild_id = %s
            ORDER BY id DESC
            LIMIT %s;
        """
        params: tuple[Any, ...] = (int(guild_id), limit)
    else:
        sql = """
            SELECT id, guild_id, channel_id, discord_user_id, username, role, content, created_at
            FROM messages
            ORDER BY id DESC
            LIMIT %s;
        """
        params = (limit,)
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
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
    """Obtiene una versión concreta de personality_history (con respaldo para v1 inicial)."""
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
            if row:
                return dict(row)
            if int(version) == 1:
                cur.execute(
                    """
                    SELECT previous_prompt, created_at
                    FROM personality_history
                    WHERE version = 2 AND previous_prompt IS NOT NULL
                    ORDER BY id ASC
                    LIMIT 1;
                    """
                )
                v2 = cur.fetchone()
                if v2 and v2.get("previous_prompt"):
                    return {
                        "id": 0,
                        "version": 1,
                        "previous_prompt": None,
                        "new_prompt": v2["previous_prompt"],
                        "reflection": "Versión inicial base recuperada desde v2.previous_prompt",
                        "learned_slang": "",
                        "current_mood": "sarcástico, observador y con humor ácido",
                        "messages_analyzed": 0,
                        "source": "seed",
                        "created_at": v2.get("created_at"),
                    }
    return None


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
    """Lista los ejemplos enseñados por los usuarios del servidor (sin fugas en DM)."""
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
            WHERE guild_id IS NULL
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
    """Obtiene ejemplos enseñados con índice GIN FTS y estricto aislamiento en DM."""
    scope_clause = "(guild_id = %s OR guild_id IS NULL)" if guild_id is not None else "guild_id IS NULL"
    scope_params: list[Any] = [guild_id] if guild_id is not None else []
    or_tsq = _build_spanish_or_tsquery(query_text)

    if or_tsq:
        sql = f"""
            WITH lexical_hits AS (
                SELECT id, guild_id, channel_id, taught_by_user_id, taught_by_name,
                       input_text, ideal_response, category, embedding, embedding_dim, created_at,
                       ts_rank_cd(
                           to_tsvector('spanish', COALESCE(input_text, '') || ' ' || COALESCE(ideal_response, '')),
                           to_tsquery('spanish', %s)
                       ) AS fts_rank
                FROM training_examples
                WHERE {scope_clause}
                  AND to_tsvector('spanish', COALESCE(input_text, '') || ' ' || COALESCE(ideal_response, '')) @@ to_tsquery('spanish', %s)
                ORDER BY fts_rank DESC, id DESC
                LIMIT 80
            ),
            recent_pool AS (
                SELECT id, guild_id, channel_id, taught_by_user_id, taught_by_name,
                       input_text, ideal_response, category, embedding, embedding_dim, created_at,
                       ts_rank_cd(
                           to_tsvector('spanish', COALESCE(input_text, '') || ' ' || COALESCE(ideal_response, '')),
                           to_tsquery('spanish', %s)
                       ) AS fts_rank
                FROM training_examples
                WHERE {scope_clause}
                ORDER BY id DESC
                LIMIT 160
            ),
            merged AS (
                SELECT * FROM lexical_hits
                UNION ALL
                SELECT * FROM recent_pool
            )
            SELECT DISTINCT ON (id)
                   id, guild_id, channel_id, taught_by_user_id, taught_by_name,
                   input_text, ideal_response, category, embedding, embedding_dim, created_at, fts_rank
            FROM merged
            ORDER BY id, fts_rank DESC;
        """
        params: list[Any] = [or_tsq] + scope_params + [or_tsq, or_tsq] + scope_params
    else:
        sql = f"""
            SELECT id, guild_id, channel_id, taught_by_user_id, taught_by_name,
                   input_text, ideal_response, category, embedding, embedding_dim, created_at,
                   0.0::real AS fts_rank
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


def get_user_messages_sample(
    discord_user_id: int,
    limit: int = 60,
    guild_id: int | None = None,
) -> list[dict[str, Any]]:
    """Devuelve muestra reciente de mensajes de un usuario concreto (opcionalmente acotada al guild)."""
    if guild_id is not None:
        sql = """
            SELECT id, channel_id, content, created_at
            FROM messages
            WHERE discord_user_id = %s AND role = 'user' AND guild_id = %s
            ORDER BY id DESC
            LIMIT %s;
        """
        params: tuple[Any, ...] = (discord_user_id, int(guild_id), limit)
    else:
        sql = """
            SELECT id, channel_id, content, created_at
            FROM messages
            WHERE discord_user_id = %s AND role = 'user'
            ORDER BY id DESC
            LIMIT %s;
        """
        params = (discord_user_id, limit)
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
    return [dict(row) for row in reversed(rows)]


def get_active_users_for_profiling(
    min_messages: int = 5,
    guild_id: int | None = None,
) -> list[dict[str, Any]]:
    """Lista usuarios humanos con mensajes nuevos desde su último perfil, rotando primero los menos actualizados."""
    guild_filter = "AND m.guild_id = %s" if guild_id is not None else ""
    sql = f"""
        SELECT u.discord_user_id, u.username, u.display_name,
               COUNT(m.id) AS total_messages,
               COALESCE(up.message_count, 0) AS profiled_count
        FROM users u
        JOIN messages m ON m.discord_user_id = u.discord_user_id AND m.role = 'user' {guild_filter}
        LEFT JOIN user_profiles up ON up.discord_user_id = u.discord_user_id
        GROUP BY u.discord_user_id, u.username, u.display_name, up.discord_user_id, up.message_count, up.updated_at
        HAVING COUNT(m.id) >= %s
           AND (up.discord_user_id IS NULL OR COUNT(m.id) - COALESCE(up.message_count, 0) >= 15)
        ORDER BY up.updated_at ASC NULLS FIRST, COUNT(m.id) DESC;
    """
    params: list[Any] = ([int(guild_id)] if guild_id is not None else []) + [min_messages]
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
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
    """Obtiene conocimiento web guardado combinando índice GIN FTS y pool reciente con aislamiento."""
    scope_clause = "(guild_id = %s OR guild_id IS NULL)" if guild_id is not None else "guild_id IS NULL"
    scope_params: list[Any] = [int(guild_id)] if guild_id is not None else []
    or_tsq = _build_spanish_or_tsquery(query_text)

    if or_tsq:
        sql = f"""
            WITH lexical_hits AS (
                SELECT id, guild_id, topic, topic_norm, summary, key_facts,
                       source_urls, queries_used, category, time_sensitive, confidence,
                       times_enriched, embedding, embedding_dim, created_at, updated_at,
                       ts_rank_cd(
                           to_tsvector(
                               'spanish',
                               COALESCE(topic, '') || ' ' || COALESCE(summary, '') || ' ' || COALESCE(key_facts, '')
                           ),
                           to_tsquery('spanish', %s)
                       ) AS fts_rank
                FROM web_knowledge
                WHERE {scope_clause}
                  AND to_tsvector(
                          'spanish',
                          COALESCE(topic, '') || ' ' || COALESCE(summary, '') || ' ' || COALESCE(key_facts, '')
                      ) @@ to_tsquery('spanish', %s)
                ORDER BY fts_rank DESC, updated_at DESC, id DESC
                LIMIT 80
            ),
            recent_pool AS (
                SELECT id, guild_id, topic, topic_norm, summary, key_facts,
                       source_urls, queries_used, category, time_sensitive, confidence,
                       times_enriched, embedding, embedding_dim, created_at, updated_at,
                       ts_rank_cd(
                           to_tsvector(
                               'spanish',
                               COALESCE(topic, '') || ' ' || COALESCE(summary, '') || ' ' || COALESCE(key_facts, '')
                           ),
                           to_tsquery('spanish', %s)
                       ) AS fts_rank
                FROM web_knowledge
                WHERE {scope_clause}
                ORDER BY updated_at DESC, id DESC
                LIMIT %s
            ),
            merged AS (
                SELECT * FROM lexical_hits
                UNION ALL
                SELECT * FROM recent_pool
            )
            SELECT DISTINCT ON (id)
                   id, guild_id, topic, topic_norm, summary, key_facts,
                   source_urls, queries_used, category, time_sensitive, confidence,
                   times_enriched, embedding, embedding_dim, created_at, updated_at, fts_rank
            FROM merged
            ORDER BY id, fts_rank DESC;
        """
        params: list[Any] = [or_tsq] + scope_params + [or_tsq, or_tsq] + scope_params + [min(160, int(limit))]
    else:
        sql = f"""
            SELECT id, guild_id, topic, topic_norm, summary, key_facts,
                   source_urls, queries_used, category, time_sensitive, confidence,
                   times_enriched, embedding, embedding_dim, created_at, updated_at,
                   0.0::real AS fts_rank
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
    """Lista los temas más recientes aprendidos desde internet sin fugas entre ámbitos."""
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
            WHERE guild_id IS NULL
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


def get_all_users(limit: int = 300, guild_id: int | None = None) -> list[dict[str, Any]]:
    """Lista los usuarios registrados (acotados al servidor si se indica guild_id)."""
    if guild_id is not None:
        return get_guild_users(guild_id, limit=limit)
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


def get_guild_users(guild_id: int | None, limit: int = 1000) -> list[dict[str, Any]]:
    """Lista estrictamente los usuarios que pertenecen o tienen actividad registrada en un guild."""
    if guild_id is None:
        return []
    gid = int(guild_id)
    sql = """
        SELECT u.discord_user_id, u.username, u.display_name, u.last_seen
        FROM users u
        WHERE EXISTS (SELECT 1 FROM messages m WHERE m.discord_user_id = u.discord_user_id AND m.guild_id = %s)
           OR EXISTS (SELECT 1 FROM user_aliases ua WHERE ua.discord_user_id = u.discord_user_id AND ua.scope_guild_id = %s)
           OR EXISTS (SELECT 1 FROM kg_nodes kn WHERE kn.discord_user_id = u.discord_user_id AND kn.scope_guild_id = %s)
           OR EXISTS (SELECT 1 FROM voice_sessions vs WHERE vs.discord_user_id = u.discord_user_id AND vs.guild_id = %s)
           OR EXISTS (SELECT 1 FROM user_presence_log upl WHERE upl.discord_user_id = u.discord_user_id AND upl.guild_id = %s)
        ORDER BY u.last_seen DESC NULLS LAST, u.discord_user_id ASC
        LIMIT %s;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (gid, gid, gid, gid, gid, int(limit)))
            return [dict(row) for row in cur.fetchall()]


def add_user_alias(
    guild_id: int | None,
    discord_user_id: int,
    alias: str,
    alias_type: str = "nickname",
    source: str = "auto",
    *,
    confidence: float | None = None,
    evidence: str | None = None,
    source_message_id: int | None = None,
) -> dict[str, Any] | None:
    """Registra o actualiza un apodo o nombre real para un usuario y lo enlaza al nodo persona."""
    clean_alias = re.sub(r"\s+", " ", (alias or "").strip().lstrip("@"))[:80]
    alias_norm = _normalize_kg_key(clean_alias)
    if len(alias_norm) < 2:
        return None
    scope_guild_id = int(guild_id) if guild_id is not None else 0
    clean_type = re.sub(r"\s+", "_", (alias_type or "nickname").strip().lower())[:30] or "nickname"
    clean_source = (source or "auto").strip().lower()[:30] or "auto"
    if confidence is not None:
        eff_conf = max(0.0, min(1.0, float(confidence)))
    elif clean_source in ("manual", "correction"):
        eff_conf = 0.98
    elif clean_type == "derived":
        eff_conf = 0.60
    else:
        eff_conf = 0.72
    clean_ev = re.sub(r"\s+", " ", (evidence or "").strip())[:240] or None

    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO users (discord_user_id, username, display_name, first_seen, last_seen)
                VALUES (%s, %s, %s, NOW(), NOW())
                ON CONFLICT (discord_user_id) DO NOTHING;
                """,
                (int(discord_user_id), f"user_{int(discord_user_id)}", clean_alias),
            )
            cur.execute(
                """
                INSERT INTO user_aliases (
                    guild_id, scope_guild_id, discord_user_id, alias, alias_norm,
                    alias_type, source, confidence, evidence, source_message_id
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (scope_guild_id, discord_user_id, alias_norm) DO UPDATE
                SET alias = EXCLUDED.alias,
                    alias_type = CASE
                        WHEN user_aliases.source = 'manual' THEN user_aliases.alias_type
                        ELSE EXCLUDED.alias_type
                    END,
                    source = CASE
                        WHEN user_aliases.source = 'manual' THEN 'manual'
                        ELSE EXCLUDED.source
                    END,
                    confidence = GREATEST(user_aliases.confidence, EXCLUDED.confidence),
                    evidence = COALESCE(EXCLUDED.evidence, user_aliases.evidence),
                    source_message_id = COALESCE(EXCLUDED.source_message_id, user_aliases.source_message_id)
                RETURNING id, discord_user_id, alias, alias_norm, alias_type, source, confidence;
                """,
                (
                    guild_id,
                    scope_guild_id,
                    int(discord_user_id),
                    clean_alias,
                    alias_norm,
                    clean_type,
                    clean_source,
                    eff_conf,
                    clean_ev,
                    source_message_id,
                ),
            )
            row = cur.fetchone()

            if clean_type != "derived":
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


def delete_user_alias(guild_id: int | None, discord_user_id: int, alias: str) -> bool:
    """Elimina un apodo específico de un usuario dentro de su servidor."""
    scope_guild_id = int(guild_id) if guild_id is not None else 0
    alias_norm = _normalize_kg_key(alias)
    if not alias_norm:
        return False
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                DELETE FROM user_aliases
                WHERE scope_guild_id = %s AND discord_user_id = %s AND alias_norm = %s;
                """,
                (scope_guild_id, int(discord_user_id), alias_norm),
            )
            return cur.rowcount > 0


def get_user_aliases_map(guild_id: int | None) -> dict[int, list[dict[str, Any]]]:
    """Devuelve todos los apodos conocidos dentro del servidor (sin cruzar guilds ni DMs)."""
    scope_guild_id = int(guild_id) if guild_id is not None else 0
    sql = """
        SELECT id, discord_user_id, alias, alias_norm, alias_type, source, confidence, evidence
        FROM user_aliases
        WHERE scope_guild_id = %s
        ORDER BY (source IN ('manual', 'correction')) DESC, confidence DESC, id ASC;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (scope_guild_id,))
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
    """Devuelve la lista limpia de apodos/alias para un conjunto de usuarios dentro del ámbito."""
    unique_ids = list({int(uid) for uid in user_ids if uid is not None})
    if not unique_ids:
        return {}

    scope_guild_id = int(guild_id) if guild_id is not None else 0
    sql = """
        SELECT discord_user_id, alias
        FROM user_aliases
        WHERE discord_user_id = ANY(%s)
          AND scope_guild_id = %s
          AND alias_type != 'derived'
        ORDER BY (source IN ('manual', 'correction')) DESC, confidence DESC, id ASC;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (unique_ids, scope_guild_id))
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
    """Crea o enriquece un nodo en la red de conocimientos sin colisionar entre usuarios homónimos."""
    clean_name = re.sub(r"\s+", " ", (name or "").strip())[:140] or "Entidad"
    base_norm = _normalize_kg_key(clean_name) or "entidad"
    scope_guild_id = int(guild_id) if guild_id is not None else 0
    clean_type = re.sub(r"\s+", "_", (node_type or "concept").strip().lower())[:40] or "concept"
    clean_summary = re.sub(r"\s+", " ", (summary or "").strip())[:500] or None

    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            if discord_user_id is not None:
                uid_int = int(discord_user_id)
                cur.execute(
                    """
                    SELECT id, name, name_norm, aliases, summary
                    FROM kg_nodes
                    WHERE scope_guild_id = %s AND discord_user_id = %s
                    LIMIT 1;
                    """,
                    (scope_guild_id, uid_int),
                )
                existing_user_node = cur.fetchone()
                if existing_user_node:
                    target_norm = base_norm
                    if existing_user_node.get("name_norm") != base_norm:
                        cur.execute(
                            "SELECT id FROM kg_nodes WHERE scope_guild_id = %s AND name_norm = %s LIMIT 1;",
                            (scope_guild_id, base_norm),
                        )
                        clash = cur.fetchone()
                        if clash and int(clash["id"]) != int(existing_user_node["id"]):
                            target_norm = f"{base_norm[:95]} {uid_int}"[:120]
                    merged_aliases = _merge_unique_str_list(
                        existing_user_node.get("aliases"), aliases, 20
                    )
                    cur.execute(
                        """
                        UPDATE kg_nodes
                        SET name = %s,
                            name_norm = %s,
                            summary = COALESCE(%s, summary),
                            aliases = %s,
                            mention_count = mention_count + 1,
                            updated_at = NOW()
                        WHERE id = %s
                        RETURNING id, guild_id, name, name_norm, node_type, discord_user_id, summary, aliases, mention_count;
                        """,
                        (
                            clean_name,
                            target_norm,
                            clean_summary,
                            merged_aliases,
                            int(existing_user_node["id"]),
                        ),
                    )
                    return dict(cur.fetchone())

            cur.execute(
                """
                SELECT id, discord_user_id, aliases
                FROM kg_nodes
                WHERE scope_guild_id = %s AND name_norm = %s
                LIMIT 1;
                """,
                (scope_guild_id, base_norm),
            )
            prev_same = cur.fetchone()
            effective_norm = base_norm
            if (
                discord_user_id is not None
                and prev_same
                and prev_same.get("discord_user_id") is not None
                and int(prev_same["discord_user_id"]) != int(discord_user_id)
            ):
                effective_norm = f"{base_norm[:95]} {int(discord_user_id)}"[:120]
                prev_same = None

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
                    effective_norm,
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
    channel_id: int | None = None,
    source_message_id: int | None = None,
    status: str | None = None,
    valid_until: datetime | None = None,
) -> dict[str, Any]:
    """Conecta o actualiza una relación en el Knowledge Graph protegiendo hechos confirmados y evitando resurrecciones."""
    clean_rel = re.sub(r"\s+", " ", (relation or "").strip())[:60] or "relacionado_con"
    rel_norm = _normalize_kg_key(clean_rel).replace(" ", "_")[:60] or "relacionado_con"
    scope_guild_id = int(guild_id) if guild_id is not None else 0
    clean_source = (source or "auto").strip().lower()[:30] or "auto"
    clean_conf = max(0.0, min(1.0, float(confidence)))
    clean_evidence = re.sub(r"\s+", " ", (evidence or "").strip())[:300] or None
    eff_status = (
        status.strip().lower()[:24]
        if status
        else ("confirmed" if clean_source in ("manual", "correction") else "unverified")
    )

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
                    if clean_source == "manual":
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
                    elif clean_source == "correction":
                        cur.execute(
                            """
                            UPDATE kg_edges
                            SET superseded = TRUE, updated_at = NOW()
                            WHERE scope_guild_id = %s
                              AND source_node_id = %s
                              AND relation_norm = ANY(%s)
                              AND source <> 'manual'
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
                              AND status <> 'confirmed'
                              AND NOT superseded;
                            """,
                            (scope_guild_id, int(src_node["id"]), contra_norms),
                        )

            cur.execute(
                """
                INSERT INTO kg_edges (
                    guild_id, scope_guild_id, source_node_id, relation, relation_norm,
                    target_node_id, evidence, confidence, weight, source, superseded,
                    channel_id, source_message_id, status, valid_until
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 1, %s, FALSE, %s, %s, %s, %s)
                ON CONFLICT (scope_guild_id, source_node_id, relation_norm, target_node_id) DO UPDATE
                SET relation = EXCLUDED.relation,
                    evidence = COALESCE(EXCLUDED.evidence, kg_edges.evidence),
                    confidence = CASE
                        WHEN EXCLUDED.source IN ('manual', 'correction') THEN GREATEST(kg_edges.confidence, EXCLUDED.confidence, 0.95)
                        ELSE GREATEST(kg_edges.confidence, EXCLUDED.confidence)
                    END,
                    weight = kg_edges.weight + 1,
                    source = CASE
                        WHEN kg_edges.source = 'manual' AND EXCLUDED.source <> 'manual' THEN 'manual'
                        WHEN EXCLUDED.source IN ('manual', 'correction') THEN EXCLUDED.source
                        ELSE kg_edges.source
                    END,
                    status = CASE
                        WHEN kg_edges.status = 'confirmed' AND EXCLUDED.source NOT IN ('manual', 'correction') THEN 'confirmed'
                        WHEN EXCLUDED.status = 'confirmed' THEN 'confirmed'
                        ELSE kg_edges.status
                    END,
                    channel_id = COALESCE(kg_edges.channel_id, EXCLUDED.channel_id),
                    source_message_id = COALESCE(EXCLUDED.source_message_id, kg_edges.source_message_id),
                    valid_until = COALESCE(EXCLUDED.valid_until, kg_edges.valid_until),
                    superseded = CASE
                        WHEN kg_edges.superseded AND EXCLUDED.source NOT IN ('manual', 'correction') THEN TRUE
                        ELSE FALSE
                    END,
                    updated_at = NOW()
                RETURNING id, source_node_id, relation, relation_norm, target_node_id,
                          confidence, weight, source, status, superseded;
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
                    channel_id,
                    source_message_id,
                    eff_status,
                    valid_until,
                ),
            )
            edge_row = dict(cur.fetchone())

    edge_row["source_name"] = src_node["name"]
    edge_row["target_name"] = tgt_node["name"]
    return edge_row


def get_kg_nodes_for_guild(guild_id: int | None, limit: int = 300) -> list[dict[str, Any]]:
    """Lista los nodos del Knowledge Graph estrictamente acotados al ámbito (sin cruzar guilds/DMs)."""
    scope_guild_id = int(guild_id) if guild_id is not None else 0
    sql = """
        SELECT id, guild_id, name, name_norm, node_type, discord_user_id,
               summary, aliases, mention_count, updated_at
        FROM kg_nodes
        WHERE scope_guild_id = %s
        ORDER BY mention_count DESC, updated_at DESC
        LIMIT %s;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (scope_guild_id, int(limit)))
            return [dict(row) for row in cur.fetchall()]


def get_kg_subgraph(
    guild_id: int | None,
    node_ids: list[int],
    user_ids: list[int],
    max_edges: int = 24,
    allowed_channel_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Recupera nodos semilla y aristas vigentes dentro del guild respetando canales permitidos."""
    clean_nids = list({int(n) for n in node_ids if n is not None})
    clean_uids = list({int(u) for u in user_ids if u is not None})
    if not clean_nids and not clean_uids:
        return {"nodes": [], "edges": []}

    scope_guild_id = int(guild_id) if guild_id is not None else 0
    conds: list[str] = []
    seed_params: list[Any] = [scope_guild_id]
    if clean_nids:
        conds.append("n.id = ANY(%s)")
        seed_params.append(clean_nids)
    if clean_uids:
        conds.append("n.discord_user_id = ANY(%s)")
        seed_params.append(clean_uids)

    seed_sql = f"""
        SELECT n.id, n.name, n.node_type, n.discord_user_id, n.summary, n.aliases
        FROM kg_nodes n
        WHERE n.scope_guild_id = %s AND ({' OR '.join(conds)});
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(seed_sql, seed_params)
            seed_nodes = [dict(r) for r in cur.fetchall()]
            seed_ids = [int(n["id"]) for n in seed_nodes]
            if not seed_ids:
                return {"nodes": [], "edges": []}

            edge_conds = [
                "e.scope_guild_id = %s",
                "NOT e.superseded",
                "(e.valid_until IS NULL OR e.valid_until > NOW())",
                "(e.source_node_id = ANY(%s) OR e.target_node_id = ANY(%s))",
            ]
            edge_params: list[Any] = [scope_guild_id, seed_ids, seed_ids]
            if allowed_channel_ids is not None:
                clean_allowed = [int(c) for c in allowed_channel_ids if c is not None]
                if clean_allowed:
                    edge_conds.append("(e.channel_id IS NULL OR e.channel_id = ANY(%s))")
                    edge_params.append(clean_allowed)
                else:
                    edge_conds.append("e.channel_id IS NULL")
            edge_params.append(int(max_edges))

            edge_sql = f"""
                SELECT e.id, e.relation, e.relation_norm, e.evidence, e.confidence,
                       e.weight, e.source, COALESCE(e.status, 'unverified') AS status, e.updated_at,
                       s.id AS source_id, s.name AS source_name, s.node_type AS source_type, s.discord_user_id AS source_user_id,
                       t.id AS target_id, t.name AS target_name, t.node_type AS target_type, t.discord_user_id AS target_user_id
                FROM kg_edges e
                JOIN kg_nodes s ON s.id = e.source_node_id
                JOIN kg_nodes t ON t.id = e.target_node_id
                WHERE {' AND '.join(edge_conds)}
                ORDER BY (COALESCE(e.status, 'unverified') = 'confirmed' OR e.source IN ('manual', 'correction')) DESC,
                         e.confidence DESC, e.updated_at DESC
                LIMIT %s;
            """
            cur.execute(edge_sql, edge_params)
            edges = [dict(r) for r in cur.fetchall()]

    return {"nodes": seed_nodes, "edges": edges}


def get_kg_stats(guild_id: int | None) -> dict[str, int]:
    """Devuelve estadísticas resumidas de nodos, conexiones y apodos del ámbito."""
    scope_guild_id = int(guild_id) if guild_id is not None else 0
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM user_aliases WHERE scope_guild_id = %s;", (scope_guild_id,))
            aliases_count = int(cur.fetchone()[0])
            cur.execute("SELECT COUNT(*) FROM kg_nodes WHERE scope_guild_id = %s;", (scope_guild_id,))
            nodes_count = int(cur.fetchone()[0])
            cur.execute("SELECT COUNT(*) FROM kg_edges WHERE scope_guild_id = %s AND NOT superseded;", (scope_guild_id,))
            edges_count = int(cur.fetchone()[0])
    return {
        "aliases_count": aliases_count,
        "nodes_count": nodes_count,
        "edges_count": edges_count,
    }


# ============================================================
# Auto-extensión segura v8: tablas dinámicas ultron_ext_* y skills
# ============================================================

_DYNAMIC_TABLE_NAME_RE = re.compile(r"^ultron_ext_[a-z][a-z0-9_]{2,46}$")
_DYNAMIC_COL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
_SKILL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,46}$")
_DYNAMIC_RESERVED_COLS = frozenset({"id", "guild_id", "search_text", "created_at", "updated_at"})
_DYNAMIC_ALLOWED_TYPES: dict[str, str] = {
    "TEXT": "TEXT",
    "VARCHAR": "TEXT",
    "STRING": "TEXT",
    "STR": "TEXT",
    "INT": "INTEGER",
    "INTEGER": "INTEGER",
    "BIGINT": "BIGINT",
    "FLOAT": "REAL",
    "REAL": "REAL",
    "DOUBLE": "REAL",
    "NUMERIC": "REAL",
    "BOOL": "BOOLEAN",
    "BOOLEAN": "BOOLEAN",
    "TIMESTAMP": "TIMESTAMP",
    "DATETIME": "TIMESTAMP",
    "JSON": "JSONB",
    "JSONB": "JSONB",
}


def _slugify_identifier(raw: str, max_len: int = 44) -> str:
    nfkd = unicodedata.normalize("NFKD", (raw or "").strip().lower())
    ascii_txt = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    slug = re.sub(r"[^a-z0-9]+", "_", ascii_txt).strip("_")
    slug = re.sub(r"_+", "_", slug)
    return slug[:max_len].strip("_")


def validate_dynamic_table_name(raw_name: str) -> str:
    """Normaliza y valida que el nombre de tabla sea estrictamente ultron_ext_*."""
    cleaned = _slugify_identifier(raw_name, max_len=56)
    if not cleaned:
        raise ValueError("Nombre de tabla vacío o inválido.")
    if not cleaned.startswith("ultron_ext_"):
        cleaned = f"ultron_ext_{cleaned}"
    cleaned = cleaned[:57].strip("_")
    if not _DYNAMIC_TABLE_NAME_RE.match(cleaned):
        raise ValueError(
            f"Nombre de tabla dinámico inválido '{cleaned}'. Debe cumplir ^ultron_ext_[a-z][a-z0-9_]{{2,46}}$."
        )
    return cleaned


def validate_skill_name(raw_name: str) -> str:
    """Normaliza y valida el slug único de una habilidad dinámica."""
    cleaned = _slugify_identifier(raw_name, max_len=46)
    if not _SKILL_NAME_RE.match(cleaned):
        raise ValueError(
            f"Nombre de habilidad inválido '{cleaned}'. Debe cumplir ^[a-z][a-z0-9_]{{2,46}}$."
        )
    return cleaned


def normalize_dynamic_columns(columns: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Valida y normaliza la definición de columnas de una tabla ultron_ext_*."""
    if not isinstance(columns, list) or not columns:
        raise ValueError("La tabla necesita al menos una columna válida.")
    normalized: list[dict[str, str]] = []
    seen: set[str] = set()
    for col in columns[:16]:
        if isinstance(col, str):
            raw_c = col
            raw_t = "TEXT"
            desc = ""
        elif isinstance(col, dict):
            raw_c = str(col.get("name") or col.get("column") or "")
            raw_t = str(col.get("type") or "TEXT")
            desc = re.sub(r"\s+", " ", str(col.get("description") or "")).strip()[:160]
        else:
            continue
        col_name = _slugify_identifier(raw_c, max_len=40)
        if not col_name or col_name in _DYNAMIC_RESERVED_COLS or col_name in seen:
            continue
        if not _DYNAMIC_COL_NAME_RE.match(col_name):
            continue
        col_type_key = raw_t.strip().upper().split("(")[0].strip()
        pg_type = _DYNAMIC_ALLOWED_TYPES.get(col_type_key, "TEXT")
        seen.add(col_name)
        normalized.append({"name": col_name, "type": pg_type, "description": desc})
    if not normalized:
        raise ValueError("Ninguna columna proporcionada es válida (o todas eran reservadas).")
    return normalized


def ensure_autonomy_schema() -> None:
    """Asegura de forma no destructiva la existencia de tablas catálogo v8 para auto-extensión."""
    ddl_statements = [
        """
        CREATE TABLE IF NOT EXISTS ultron_dynamic_tables (
            id BIGSERIAL PRIMARY KEY,
            table_name TEXT NOT NULL UNIQUE,
            guild_id BIGINT,
            scope_guild_id BIGINT NOT NULL DEFAULT 0,
            purpose TEXT NOT NULL,
            columns_json JSONB NOT NULL DEFAULT '[]'::jsonb,
            created_by TEXT NOT NULL DEFAULT 'ultron_auto',
            reason TEXT,
            row_count INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'active',
            created_at TIMESTAMP NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMP NOT NULL DEFAULT NOW(),
            CONSTRAINT chk_ultron_dynamic_tables_prefix CHECK (table_name ~ '^ultron_ext_[a-z][a-z0-9_]{2,46}$'),
            CONSTRAINT chk_ultron_dynamic_tables_status CHECK (status IN ('active', 'archived'))
        );
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_ultron_dynamic_tables_scope
            ON ultron_dynamic_tables (scope_guild_id, status, updated_at DESC);
        """,
        """
        CREATE TABLE IF NOT EXISTS ultron_skills (
            id BIGSERIAL PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            guild_id BIGINT,
            scope_guild_id BIGINT NOT NULL DEFAULT 0,
            description TEXT NOT NULL,
            skill_type TEXT NOT NULL DEFAULT 'python',
            trigger_patterns TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
            target_table TEXT,
            code TEXT,
            config_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            status TEXT NOT NULL DEFAULT 'active',
            version INTEGER NOT NULL DEFAULT 1,
            run_count INTEGER NOT NULL DEFAULT 0,
            error_count INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            created_by TEXT NOT NULL DEFAULT 'ultron_auto',
            created_at TIMESTAMP NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMP NOT NULL DEFAULT NOW(),
            CONSTRAINT chk_ultron_skills_name CHECK (name ~ '^[a-z][a-z0-9_]{2,46}$'),
            CONSTRAINT chk_ultron_skills_type CHECK (skill_type IN ('data', 'python')),
            CONSTRAINT chk_ultron_skills_status CHECK (status IN ('active', 'disabled', 'error'))
        );
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_ultron_skills_scope_status
            ON ultron_skills (scope_guild_id, status, updated_at DESC);
        """,
        """
        INSERT INTO bot_config (key, value)
        VALUES ('autonomy_self_extend_enabled', 'true')
        ON CONFLICT (key) DO NOTHING;
        """,
        """
        INSERT INTO bot_config (key, value)
        VALUES ('autonomy_last_review_at', '')
        ON CONFLICT (key) DO NOTHING;
        """,
    ]
    with get_conn() as conn:
        with conn.cursor() as cur:
            for stmt in ddl_statements:
                cur.execute(stmt)


def _coerce_dynamic_value(val: Any, pg_type: str) -> Any:
    if val is None:
        return None
    if pg_type in ("INTEGER", "BIGINT"):
        if isinstance(val, bool):
            return int(val)
        return int(float(val))
    if pg_type == "REAL":
        return float(val)
    if pg_type == "BOOLEAN":
        if isinstance(val, bool):
            return val
        return str(val).strip().lower() in ("1", "true", "yes", "si", "sí", "on")
    if pg_type == "JSONB":
        if isinstance(val, (dict, list, int, float, bool)):
            return Json(val)
        try:
            return Json(json.loads(str(val)))
        except Exception:
            return Json({"value": str(val)})
    if pg_type == "TIMESTAMP":
        if isinstance(val, datetime):
            return val
        return str(val).strip()
    return str(val)


def _build_dynamic_search_text(data: dict[str, Any]) -> str:
    parts: list[str] = []
    for k, v in data.items():
        if v is None:
            continue
        if isinstance(v, Json):
            txt = json.dumps(v.adapted, ensure_ascii=False)
        elif isinstance(v, (dict, list)):
            txt = json.dumps(v, ensure_ascii=False)
        else:
            txt = str(v)
        clean = re.sub(r"\s+", " ", txt).strip()
        if clean:
            parts.append(f"{k} {clean}")
    return " | ".join(parts)[:4000]


def create_dynamic_table(
    table_name: str,
    purpose: str,
    columns: list[dict[str, Any]],
    *,
    guild_id: int | None = None,
    created_by: str = "ultron_auto",
    reason: str | None = None,
) -> dict[str, Any]:
    """Crea una tabla segura ultron_ext_* con índices FTS y la registra en ultron_dynamic_tables."""
    clean_table = validate_dynamic_table_name(table_name)
    clean_cols = normalize_dynamic_columns(columns)
    clean_purpose = re.sub(r"\s+", " ", (purpose or "").strip())[:320]
    if len(clean_purpose) < 4:
        raise ValueError("El propósito de la tabla debe describir qué almacena.")
    clean_reason = re.sub(r"\s+", " ", (reason or "").strip())[:320] or None
    clean_creator = re.sub(r"\s+", " ", (created_by or "ultron_auto").strip())[:80] or "ultron_auto"
    scope_guild_id = int(guild_id) if guild_id is not None else 0

    col_defs = [
        pg_sql.SQL("id BIGSERIAL PRIMARY KEY"),
        pg_sql.SQL("guild_id BIGINT"),
    ]
    for col in clean_cols:
        col_defs.append(
            pg_sql.SQL("{} {}").format(
                pg_sql.Identifier(col["name"]),
                pg_sql.SQL(col["type"]),
            )
        )
    col_defs.extend(
        [
            pg_sql.SQL("search_text TEXT NOT NULL DEFAULT ''"),
            pg_sql.SQL("created_at TIMESTAMP NOT NULL DEFAULT NOW()"),
            pg_sql.SQL("updated_at TIMESTAMP NOT NULL DEFAULT NOW()"),
        ]
    )

    create_stmt = pg_sql.SQL("CREATE TABLE IF NOT EXISTS {} ({});").format(
        pg_sql.Identifier(clean_table),
        pg_sql.SQL(", ").join(col_defs),
    )
    idx_guild_stmt = pg_sql.SQL(
        "CREATE INDEX IF NOT EXISTS {} ON {} (guild_id, created_at DESC);"
    ).format(
        pg_sql.Identifier(f"idx_{clean_table}_guild_created"),
        pg_sql.Identifier(clean_table),
    )
    idx_fts_stmt = pg_sql.SQL(
        "CREATE INDEX IF NOT EXISTS {} ON {} USING GIN (to_tsvector('spanish', COALESCE(search_text, '')));"
    ).format(
        pg_sql.Identifier(f"idx_{clean_table}_fts"),
        pg_sql.Identifier(clean_table),
    )

    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(create_stmt)
            # Si la tabla ya existía, agrega columnas nuevas sin destruir las previas
            for col in clean_cols:
                cur.execute(
                    pg_sql.SQL("ALTER TABLE {} ADD COLUMN IF NOT EXISTS {} {};").format(
                        pg_sql.Identifier(clean_table),
                        pg_sql.Identifier(col["name"]),
                        pg_sql.SQL(col["type"]),
                    )
                )
            cur.execute(idx_guild_stmt)
            cur.execute(idx_fts_stmt)

            cur.execute(
                "SELECT columns_json FROM ultron_dynamic_tables WHERE table_name = %s LIMIT 1;",
                (clean_table,),
            )
            existing_row = cur.fetchone()
            merged_cols = list(clean_cols)
            if existing_row and isinstance(existing_row.get("columns_json"), list):
                existing_by_name = {
                    str(c.get("name")): c
                    for c in existing_row["columns_json"]
                    if isinstance(c, dict) and c.get("name")
                }
                for c in clean_cols:
                    existing_by_name[c["name"]] = c
                merged_cols = list(existing_by_name.values())

            cur.execute(
                """
                INSERT INTO ultron_dynamic_tables (
                    table_name, guild_id, scope_guild_id, purpose, columns_json,
                    created_by, reason, status, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, 'active', NOW())
                ON CONFLICT (table_name) DO UPDATE
                SET purpose = EXCLUDED.purpose,
                    columns_json = EXCLUDED.columns_json,
                    reason = COALESCE(EXCLUDED.reason, ultron_dynamic_tables.reason),
                    status = 'active',
                    updated_at = NOW()
                RETURNING id, table_name, guild_id, scope_guild_id, purpose, columns_json,
                          created_by, reason, row_count, status, created_at, updated_at;
                """,
                (
                    clean_table,
                    guild_id,
                    scope_guild_id,
                    clean_purpose,
                    Json(merged_cols),
                    clean_creator,
                    clean_reason,
                ),
            )
            return dict(cur.fetchone())


def add_dynamic_table_column(
    table_name: str,
    col_name: str,
    col_type: str = "TEXT",
    description: str = "",
) -> dict[str, Any]:
    """Agrega de forma segura una nueva columna a una tabla ultron_ext_* existente."""
    clean_table = validate_dynamic_table_name(table_name)
    norm_cols = normalize_dynamic_columns(
        [{"name": col_name, "type": col_type, "description": description}]
    )
    col = norm_cols[0]

    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT id, columns_json FROM ultron_dynamic_tables WHERE table_name = %s AND status = 'active' LIMIT 1;",
                (clean_table,),
            )
            meta = cur.fetchone()
            if not meta:
                raise ValueError(f"La tabla dinámica '{clean_table}' no existe en el catálogo.")

            cur.execute(
                pg_sql.SQL("ALTER TABLE {} ADD COLUMN IF NOT EXISTS {} {};").format(
                    pg_sql.Identifier(clean_table),
                    pg_sql.Identifier(col["name"]),
                    pg_sql.SQL(col["type"]),
                )
            )
            cols_list = list(meta.get("columns_json") or [])
            if not any(isinstance(c, dict) and c.get("name") == col["name"] for c in cols_list):
                cols_list.append(col)
            cur.execute(
                """
                UPDATE ultron_dynamic_tables
                SET columns_json = %s, updated_at = NOW()
                WHERE table_name = %s
                RETURNING id, table_name, guild_id, scope_guild_id, purpose, columns_json,
                          created_by, reason, row_count, status, created_at, updated_at;
                """,
                (Json(cols_list), clean_table),
            )
            return dict(cur.fetchone())


def list_dynamic_tables(
    guild_id: int | None = None,
    *,
    include_global: bool = True,
    limit: int = 30,
) -> list[dict[str, Any]]:
    """Lista las tablas ultron_ext_* activas visibles para el servidor."""
    conds = ["status = 'active'"]
    params: list[Any] = []
    if guild_id is not None:
        if include_global:
            conds.append("(scope_guild_id = %s OR scope_guild_id = 0)")
            params.append(int(guild_id))
        else:
            conds.append("scope_guild_id = %s")
            params.append(int(guild_id))
    params.append(max(1, min(100, int(limit))))
    sql_q = f"""
        SELECT id, table_name, guild_id, scope_guild_id, purpose, columns_json,
               created_by, reason, row_count, status, created_at, updated_at
        FROM ultron_dynamic_tables
        WHERE {' AND '.join(conds)}
        ORDER BY updated_at DESC, id DESC
        LIMIT %s;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql_q, params)
            return [dict(r) for r in cur.fetchall()]


def get_dynamic_table_meta(table_name: str) -> dict[str, Any] | None:
    """Obtiene los metadatos de una tabla ultron_ext_* activa."""
    clean_table = validate_dynamic_table_name(table_name)
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT id, table_name, guild_id, scope_guild_id, purpose, columns_json,
                       created_by, reason, row_count, status, created_at, updated_at
                FROM ultron_dynamic_tables
                WHERE table_name = %s AND status = 'active'
                LIMIT 1;
                """,
                (clean_table,),
            )
            row = cur.fetchone()
            return dict(row) if row else None


def insert_dynamic_row(
    table_name: str,
    data: dict[str, Any],
    *,
    guild_id: int | None = None,
) -> dict[str, Any]:
    """Inserta una fila validada en una tabla ultron_ext_* y actualiza su search_text y contador."""
    meta = get_dynamic_table_meta(table_name)
    if not meta:
        raise ValueError(f"La tabla '{table_name}' no existe en ultron_dynamic_tables.")
    clean_table = meta["table_name"]
    col_types = {
        str(c["name"]): str(c.get("type") or "TEXT")
        for c in (meta.get("columns_json") or [])
        if isinstance(c, dict) and c.get("name")
    }
    clean_data: dict[str, Any] = {}
    for k, v in (data or {}).items():
        ck = _slugify_identifier(str(k), max_len=40)
        if ck in col_types:
            clean_data[ck] = _coerce_dynamic_value(v, col_types[ck])

    if not clean_data:
        raise ValueError(
            f"Ninguno de los campos enviados coincide con las columnas de '{clean_table}': {sorted(col_types)}."
        )

    search_txt = _build_dynamic_search_text(clean_data)
    col_names = ["guild_id"] + list(clean_data.keys()) + ["search_text"]
    values = [guild_id] + list(clean_data.values()) + [search_txt]

    stmt = pg_sql.SQL("INSERT INTO {} ({}) VALUES ({}) RETURNING *;").format(
        pg_sql.Identifier(clean_table),
        pg_sql.SQL(", ").join(pg_sql.Identifier(c) for c in col_names),
        pg_sql.SQL(", ").join(pg_sql.Placeholder() for _ in col_names),
    )

    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(stmt, values)
            inserted = dict(cur.fetchone())
            cur.execute(
                """
                UPDATE ultron_dynamic_tables
                SET row_count = row_count + 1, updated_at = NOW()
                WHERE table_name = %s;
                """,
                (clean_table,),
            )
            return inserted


def update_dynamic_row(
    table_name: str,
    row_id: int,
    data: dict[str, Any],
    *,
    guild_id: int | None = None,
) -> dict[str, Any] | None:
    """Actualiza una fila específica (requiere row_id > 0) en una tabla ultron_ext_*."""
    rid = int(row_id)
    if rid <= 0:
        raise ValueError("row_id debe ser un entero positivo.")
    meta = get_dynamic_table_meta(table_name)
    if not meta:
        raise ValueError(f"La tabla '{table_name}' no existe en ultron_dynamic_tables.")
    clean_table = meta["table_name"]
    col_types = {
        str(c["name"]): str(c.get("type") or "TEXT")
        for c in (meta.get("columns_json") or [])
        if isinstance(c, dict) and c.get("name")
    }
    clean_data: dict[str, Any] = {}
    for k, v in (data or {}).items():
        ck = _slugify_identifier(str(k), max_len=40)
        if ck in col_types:
            clean_data[ck] = _coerce_dynamic_value(v, col_types[ck])
    if not clean_data:
        raise ValueError("No se proporcionaron columnas válidas para actualizar.")

    set_clauses = [
        pg_sql.SQL("{} = %s").format(pg_sql.Identifier(c)) for c in clean_data.keys()
    ]
    set_clauses.append(pg_sql.SQL("search_text = %s"))
    set_clauses.append(pg_sql.SQL("updated_at = NOW()"))
    params: list[Any] = list(clean_data.values()) + [_build_dynamic_search_text(clean_data), rid]

    where_sql = pg_sql.SQL("id = %s")
    if guild_id is not None:
        where_sql = pg_sql.SQL("id = %s AND (guild_id = %s OR guild_id IS NULL)")
        params.append(int(guild_id))

    stmt = pg_sql.SQL("UPDATE {} SET {} WHERE {} RETURNING *;").format(
        pg_sql.Identifier(clean_table),
        pg_sql.SQL(", ").join(set_clauses),
        where_sql,
    )
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(stmt, params)
            row = cur.fetchone()
            return dict(row) if row else None


def query_dynamic_rows(
    table_name: str,
    *,
    guild_id: int | None = None,
    filters: dict[str, Any] | None = None,
    search: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Consulta filas de una tabla ultron_ext_* con filtros seguros y búsqueda FTS/ILIKE."""
    meta = get_dynamic_table_meta(table_name)
    if not meta:
        raise ValueError(f"La tabla '{table_name}' no existe en ultron_dynamic_tables.")
    clean_table = meta["table_name"]
    col_types = {
        str(c["name"]): str(c.get("type") or "TEXT")
        for c in (meta.get("columns_json") or [])
        if isinstance(c, dict) and c.get("name")
    }
    eff_limit = max(1, min(50, int(limit)))
    where_parts: list[pg_sql.Composable] = []
    params: list[Any] = []

    if guild_id is not None:
        where_parts.append(pg_sql.SQL("(guild_id = %s OR guild_id IS NULL)"))
        params.append(int(guild_id))

    for fk, fv in (filters or {}).items():
        ck = _slugify_identifier(str(fk), max_len=40)
        if ck not in col_types or fv is None:
            continue
        if col_types[ck] == "TEXT":
            where_parts.append(pg_sql.SQL("LOWER({}) = LOWER(%s)").format(pg_sql.Identifier(ck)))
            params.append(str(fv))
        else:
            where_parts.append(pg_sql.SQL("{} = %s").format(pg_sql.Identifier(ck)))
            params.append(_coerce_dynamic_value(fv, col_types[ck]))

    clean_search = re.sub(r"\s+", " ", (search or "")).strip()
    if clean_search:
        or_tsq = _build_spanish_or_tsquery(clean_search)
        if or_tsq:
            where_parts.append(
                pg_sql.SQL(
                    "(to_tsvector('spanish', COALESCE(search_text, '')) @@ to_tsquery('spanish', %s) OR search_text ILIKE %s)"
                )
            )
            params.extend([or_tsq, f"%{clean_search[:80]}%"])
        else:
            where_parts.append(pg_sql.SQL("search_text ILIKE %s"))
            params.append(f"%{clean_search[:80]}%")

    if where_parts:
        stmt = pg_sql.SQL("SELECT * FROM {} WHERE {} ORDER BY updated_at DESC, id DESC LIMIT %s;").format(
            pg_sql.Identifier(clean_table),
            pg_sql.SQL(" AND ").join(where_parts),
        )
    else:
        stmt = pg_sql.SQL("SELECT * FROM {} ORDER BY updated_at DESC, id DESC LIMIT %s;").format(
            pg_sql.Identifier(clean_table),
        )
    params.append(eff_limit)

    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(stmt, params)
            return [dict(r) for r in cur.fetchall()]


def search_dynamic_tables_memory(
    guild_id: int | None,
    query_text: str,
    *,
    max_tables: int = 8,
    rows_per_table: int = 3,
) -> list[dict[str, Any]]:
    """Busca en todas las tablas ultron_ext_* activas para alimentar el RAG de Ultron."""
    tables = list_dynamic_tables(guild_id=guild_id, include_global=True, limit=max_tables)
    if not tables:
        return []
    q_clean = re.sub(r"\s+", " ", (query_text or "")).strip()
    q_low = q_clean.lower()
    hits: list[dict[str, Any]] = []

    for tbl in tables:
        tname = tbl["table_name"]
        short_name = tname.removeprefix("ultron_ext_").replace("_", " ")
        purpose = str(tbl.get("purpose") or "")
        rows: list[dict[str, Any]] = []
        try:
            if q_clean:
                rows = query_dynamic_rows(
                    tname, guild_id=guild_id, search=q_clean, limit=rows_per_table
                )
            if not rows and q_low and (
                short_name in q_low
                or any(tok in q_low for tok in short_name.split() if len(tok) >= 4)
                or any(
                    tok in q_low
                    for tok in re.findall(r"[a-záéíóúñ]{5,}", purpose.lower())
                )
            ):
                rows = query_dynamic_rows(tname, guild_id=guild_id, limit=rows_per_table)
        except Exception:
            rows = []
        if rows:
            hits.append(
                {
                    "table_name": tname,
                    "purpose": purpose,
                    "rows": rows,
                }
            )
    return hits


def upsert_ultron_skill(
    name: str,
    description: str,
    skill_type: str,
    trigger_patterns: list[str],
    *,
    guild_id: int | None = None,
    target_table: str | None = None,
    code: str | None = None,
    config_json: dict[str, Any] | None = None,
    status: str = "active",
    created_by: str = "ultron_auto",
) -> dict[str, Any]:
    """Crea o actualiza una habilidad propia de Ultron en ultron_skills."""
    clean_name = validate_skill_name(name)
    clean_desc = re.sub(r"\s+", " ", (description or "").strip())[:320]
    if len(clean_desc) < 4:
        raise ValueError("La habilidad necesita una descripción clara.")
    clean_type = (skill_type or "python").strip().lower()
    if clean_type not in ("data", "python"):
        raise ValueError("skill_type debe ser 'data' o 'python'.")
    clean_status = (status or "active").strip().lower()
    if clean_status not in ("active", "disabled", "error"):
        clean_status = "active"
    clean_patterns = [
        str(p).strip()[:160]
        for p in (trigger_patterns or [])
        if isinstance(p, str) and str(p).strip()
    ][:12]
    clean_target = validate_dynamic_table_name(target_table) if target_table else None
    scope_guild_id = int(guild_id) if guild_id is not None else 0
    clean_creator = re.sub(r"\s+", " ", (created_by or "ultron_auto").strip())[:80] or "ultron_auto"

    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO ultron_skills (
                    name, guild_id, scope_guild_id, description, skill_type,
                    trigger_patterns, target_table, code, config_json,
                    status, version, error_count, last_error, created_by, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 1, 0, NULL, %s, NOW())
                ON CONFLICT (name) DO UPDATE
                SET description = EXCLUDED.description,
                    skill_type = EXCLUDED.skill_type,
                    trigger_patterns = EXCLUDED.trigger_patterns,
                    target_table = COALESCE(EXCLUDED.target_table, ultron_skills.target_table),
                    code = COALESCE(EXCLUDED.code, ultron_skills.code),
                    config_json = EXCLUDED.config_json,
                    status = EXCLUDED.status,
                    version = ultron_skills.version + 1,
                    error_count = 0,
                    last_error = NULL,
                    updated_at = NOW()
                RETURNING id, name, guild_id, scope_guild_id, description, skill_type,
                          trigger_patterns, target_table, code, config_json, status,
                          version, run_count, error_count, last_error, created_by,
                          created_at, updated_at;
                """,
                (
                    clean_name,
                    guild_id,
                    scope_guild_id,
                    clean_desc,
                    clean_type,
                    clean_patterns,
                    clean_target,
                    code,
                    Json(config_json or {}),
                    clean_status,
                    clean_creator,
                ),
            )
            return dict(cur.fetchone())


def list_ultron_skills(
    guild_id: int | None = None,
    *,
    only_active: bool = True,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Lista las habilidades dinámicas creadas por Ultron."""
    conds: list[str] = []
    params: list[Any] = []
    if only_active:
        conds.append("status = 'active'")
    if guild_id is not None:
        conds.append("(scope_guild_id = %s OR scope_guild_id = 0)")
        params.append(int(guild_id))
    where_clause = f"WHERE {' AND '.join(conds)}" if conds else ""
    params.append(max(1, min(100, int(limit))))
    sql_q = f"""
        SELECT id, name, guild_id, scope_guild_id, description, skill_type,
               trigger_patterns, target_table, code, config_json, status,
               version, run_count, error_count, last_error, created_by,
               created_at, updated_at
        FROM ultron_skills
        {where_clause}
        ORDER BY updated_at DESC, id DESC
        LIMIT %s;
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql_q, params)
            return [dict(r) for r in cur.fetchall()]


def get_ultron_skill(name: str) -> dict[str, Any] | None:
    """Obtiene una habilidad dinámica por nombre."""
    clean_name = validate_skill_name(name)
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT id, name, guild_id, scope_guild_id, description, skill_type,
                       trigger_patterns, target_table, code, config_json, status,
                       version, run_count, error_count, last_error, created_by,
                       created_at, updated_at
                FROM ultron_skills
                WHERE name = %s
                LIMIT 1;
                """,
                (clean_name,),
            )
            row = cur.fetchone()
            return dict(row) if row else None


def set_ultron_skill_status(
    name: str,
    status: str,
    last_error: str | None = None,
) -> bool:
    """Activa, desactiva o marca en error una habilidad dinámica."""
    clean_name = validate_skill_name(name)
    clean_status = (status or "disabled").strip().lower()
    if clean_status not in ("active", "disabled", "error"):
        raise ValueError("Estado de habilidad inválido.")
    with get_conn() as conn:
        with conn.cursor() as cur:
            if clean_status == "active":
                cur.execute(
                    """
                    UPDATE ultron_skills
                    SET status = 'active', error_count = 0, last_error = NULL, updated_at = NOW()
                    WHERE name = %s;
                    """,
                    (clean_name,),
                )
            else:
                cur.execute(
                    """
                    UPDATE ultron_skills
                    SET status = %s, last_error = COALESCE(%s, last_error), updated_at = NOW()
                    WHERE name = %s;
                    """,
                    (clean_status, (last_error[:500] if last_error else None), clean_name),
                )
            return cur.rowcount > 0


def record_ultron_skill_run(
    name: str,
    *,
    success: bool,
    error_msg: str | None = None,
    max_consecutive_errors: int = 3,
) -> dict[str, Any] | None:
    """Registra una ejecución de skill y aplica circuit breaker si falla consecutivamente."""
    clean_name = validate_skill_name(name)
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            if success:
                cur.execute(
                    """
                    UPDATE ultron_skills
                    SET run_count = run_count + 1,
                        error_count = 0,
                        last_error = NULL,
                        updated_at = NOW()
                    WHERE name = %s
                    RETURNING id, name, status, run_count, error_count, last_error;
                    """,
                    (clean_name,),
                )
            else:
                cur.execute(
                    """
                    UPDATE ultron_skills
                    SET run_count = run_count + 1,
                        error_count = error_count + 1,
                        last_error = %s,
                        status = CASE
                            WHEN error_count + 1 >= %s THEN 'error'
                            ELSE status
                        END,
                        updated_at = NOW()
                    WHERE name = %s
                    RETURNING id, name, status, run_count, error_count, last_error;
                    """,
                    (
                        (error_msg or "runtime_error")[:500],
                        max(1, int(max_consecutive_errors)),
                        clean_name,
                    ),
                )
            row = cur.fetchone()
            return dict(row) if row else None
