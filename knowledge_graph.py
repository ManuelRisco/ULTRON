import re
import threading
import time
import unicodedata
from typing import Any

import database

_STOPWORDS = frozenset(
    {
        "para",
        "como",
        "cuando",
        "donde",
        "quien",
        "quienes",
        "cual",
        "cuales",
        "porque",
        "pero",
        "este",
        "esta",
        "esto",
        "estos",
        "estas",
        "ese",
        "esa",
        "eso",
        "esos",
        "esas",
        "aquel",
        "aquella",
        "algo",
        "nada",
        "todo",
        "todos",
        "todas",
        "alguien",
        "nadie",
        "siempre",
        "nunca",
        "ahora",
        "ayer",
        "hoy",
        "manana",
        "bien",
        "mal",
        "muy",
        "mas",
        "menos",
        "aqui",
        "alla",
        "entre",
        "sobre",
        "desde",
        "hasta",
        "hacia",
        "tienen",
        "tiene",
        "tengo",
        "trabaja",
        "vago",
        "juega",
        "jugando",
        "dijo",
        "dice",
        "dicen",
        "sabe",
        "sabes",
        "creo",
        "bueno",
        "claro",
        "obvio",
        "ultron",
        "ultro",
        "bot",
        "casa",
        "hora",
        "horas",
        "dias",
        "meses",
        "anos",
        "poco",
        "mucho",
        "gente",
        "chicos",
        "amigo",
        "amigos",
        "mano",
        "causa",
        "weon",
        "wevon",
        "ctmr",
        "server",
        "servidor",
        "canal",
        "general",
        "internet",
        "web",
        "voz",
        "llamada",
        "juego",
        "juegos",
        "discord",
        "minecraft",
        "valorant",
        "dota",
    }
)


def normalize_text(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", (text or "").lower())
    without_accents = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", " ", without_accents).strip()


def derive_safe_stems(username: str | None, display_name: str | None) -> list[str]:
    """Deriva variantes seguras (ej. piero_tp / Piero_SK -> piero, sebastian -> sebas)."""
    candidates: list[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
        v = normalize_text(val)
        if not v or len(v) < 4 or v in _STOPWORDS or v in seen:
            return
        if v.isdigit():
            return
        seen.add(v)
        candidates.append(v)

    for raw in (display_name or "", username or ""):
        raw_clean = (raw or "").strip()
        if not raw_clean:
            continue
        _add(raw_clean)
        norm_full = normalize_text(raw_clean)
        if norm_full:
            _add(norm_full)
            for part in norm_full.split():
                if len(part) >= 4:
                    _add(part)
                no_digits = re.sub(r"\d+$", "", part).strip()
                if len(no_digits) >= 4:
                    _add(no_digits)
                    collapsed = re.sub(r"(.)\1{2,}", r"\1\1", no_digits)
                    if len(collapsed) >= 4:
                        _add(collapsed)
                    if no_digits.startswith("sebast"):
                        _add("sebas")
                        _add("sebastian")
                    elif no_digits.startswith(("fabrizz", "fabric")):
                        _add("fabri")
                    elif no_digits.startswith(("fernan", "fernnan")):
                        _add("fernan")
                        _add("fernando")
                    elif no_digits.startswith("josemar"):
                        _add("josema")

    return candidates


class KnowledgeGraphService:
    """Motor ligero de identidades ('quién es quién') y red de conocimientos (Knowledge Graph)."""

    def __init__(self, cache_ttl_seconds: float = 180.0) -> None:
        self._cache_ttl = cache_ttl_seconds
        self._cache: dict[int, tuple[float, dict[str, Any]]] = {}
        self._cache_lock = threading.Lock()

    def invalidate_cache(self, guild_id: int | None = None) -> None:
        with self._cache_lock:
            if guild_id is None:
                self._cache.clear()
            else:
                self._cache.pop(int(guild_id), None)
                self._cache.pop(0, None)

    def _get_guild_index(self, guild_id: int | None) -> dict[str, Any]:
        scope_key = int(guild_id) if guild_id is not None else 0
        now = time.monotonic()
        with self._cache_lock:
            cached = self._cache.get(scope_key)
            if cached and (now - cached[0]) <= self._cache_ttl:
                return cached[1]

        users = database.get_guild_users(guild_id, limit=1000) if guild_id is not None else []
        aliases_map = database.get_user_aliases_map(guild_id)
        kg_nodes = database.get_kg_nodes_for_guild(guild_id, limit=500)

        users_by_id: dict[int, dict[str, Any]] = {}
        token_to_uids: dict[str, list[int]] = {}
        user_display_aliases: dict[int, list[str]] = {}
        protected_token_owners: dict[str, set[int]] = {}

        def _index_user_token(tok: str, uid: int, *, front: bool = False) -> None:
            norm = normalize_text(tok)
            if not norm or len(norm) < 3 or norm in _STOPWORDS:
                return
            lst = token_to_uids.setdefault(norm, [])
            if uid in lst:
                if front and lst[0] != uid:
                    lst.remove(uid)
                    lst.insert(0, uid)
            elif front:
                lst.insert(0, uid)
            else:
                lst.append(uid)

        # Pasada 1: nombres oficiales de Discord, stems seguros y aliases manuales confirmados
        for u in users:
            uid = int(u["discord_user_id"])
            users_by_id[uid] = u
            dname = u.get("display_name") or u.get("username") or str(uid)
            uname = u.get("username") or ""
            for official in (dname, uname):
                n_off = normalize_text(official)
                if n_off and len(n_off) >= 3 and n_off not in _STOPWORDS:
                    protected_token_owners.setdefault(n_off, set()).add(uid)
                _index_user_token(official, uid, front=True)
            for stem in derive_safe_stems(uname, dname):
                _index_user_token(stem, uid)

            labels: list[str] = []
            for a in aliases_map.get(uid) or []:
                al = str(a.get("alias") or "").strip()
                src = str(a.get("source") or "auto").lower()
                if not al or "," in al or "|" in al:
                    continue
                if src == "manual":
                    n_al = normalize_text(al)
                    if n_al and len(n_al) >= 3 and n_al not in _STOPWORDS:
                        protected_token_owners.setdefault(n_al, set()).add(uid)
                        _index_user_token(al, uid, front=True)
                    if al not in labels:
                        labels.append(al)
            user_display_aliases[uid] = labels

        # Pasada 2: aliases 'auto' solo si NO colisionan con nombres oficiales/manuales de otro usuario
        for u in users:
            uid = int(u["discord_user_id"])
            labels = user_display_aliases.setdefault(uid, [])
            for a in aliases_map.get(uid) or []:
                al = str(a.get("alias") or "").strip()
                src = str(a.get("source") or "auto").lower()
                if not al or src == "manual" or "," in al or "|" in al or len(al) > 28:
                    continue
                n_al = normalize_text(al)
                if not n_al or len(n_al) < 3 or n_al in _STOPWORDS:
                    continue
                owners = protected_token_owners.get(n_al)
                if owners and uid not in owners:
                    continue
                if a.get("alias_type") != "derived" and al not in labels:
                    labels.append(al)
                _index_user_token(al, uid)

        node_token_to_ids: dict[str, list[int]] = {}
        nodes_by_id: dict[int, dict[str, Any]] = {}
        for node in kg_nodes:
            nid = int(node["id"])
            nodes_by_id[nid] = node
            for cand in [node.get("name") or ""] + list(node.get("aliases") or []):
                norm = normalize_text(str(cand))
                if not norm or len(norm) < 3 or norm in _STOPWORDS:
                    continue
                nl = node_token_to_ids.setdefault(norm, [])
                if nid not in nl:
                    nl.append(nid)

        idx = {
            "users_by_id": users_by_id,
            "token_to_uids": token_to_uids,
            "user_display_aliases": user_display_aliases,
            "nodes_by_id": nodes_by_id,
            "node_token_to_ids": node_token_to_ids,
        }
        with self._cache_lock:
            self._cache[scope_key] = (now, idx)
        return idx

    def bootstrap_from_existing_db(self, guild_id: int | None) -> dict[str, int]:
        """Puebla de forma idempotente nodos persona y aliases seguros del servidor sin inflación."""
        if guild_id is None:
            return {"nodes": 0, "aliases": 0}
        users = database.get_guild_users(guild_id, limit=1000)
        if not users:
            return {"nodes": 0, "aliases": 0}

        profiles = database.get_user_profiles([int(u["discord_user_id"]) for u in users])
        existing_nodes = database.get_kg_nodes_for_guild(guild_id, limit=1000)
        nodes_by_uid = {
            int(n["discord_user_id"]): n
            for n in existing_nodes
            if n.get("discord_user_id") is not None
        }
        aliases_map = database.get_user_aliases_map(guild_id)

        node_count = 0
        alias_count = 0
        for u in users:
            uid = int(u["discord_user_id"])
            dname = (u.get("display_name") or u.get("username") or f"Usuario {uid}").strip()
            uname = (u.get("username") or "").strip()
            prof = profiles.get(uid)
            summary = prof.get("personality_summary") if prof else None

            stems = derive_safe_stems(uname, dname)
            all_aliases = list(dict.fromkeys([dname, uname] + stems))

            cur_node = nodes_by_uid.get(uid)
            needs_node = cur_node is None or (
                bool(summary) and not cur_node.get("summary")
            ) or (cur_node.get("name") != dname)
            if needs_node:
                database.upsert_kg_node(
                    guild_id=guild_id,
                    name=dname,
                    node_type="person",
                    discord_user_id=uid,
                    summary=summary,
                    aliases=[a for a in all_aliases if a],
                )
                node_count += 1

            existing_norms = {str(a.get("alias_norm") or "") for a in (aliases_map.get(uid) or [])}
            for stem in stems:
                if normalize_text(stem) != normalize_text(dname) and normalize_text(stem) not in existing_norms:
                    res = database.add_user_alias(
                        guild_id=guild_id,
                        discord_user_id=uid,
                        alias=stem,
                        alias_type="derived",
                        source="auto",
                    )
                    if res is not None:
                        alias_count += 1
                        existing_norms.add(normalize_text(stem))

        if node_count or alias_count:
            self.invalidate_cache(guild_id)
        return {"nodes": node_count, "aliases": alias_count}

    def seed_edges_from_existing_memory(self, guild_id: int | None, limit: int = 80) -> int:
        """Siembra aristas iniciales en kg_edges sin LLM a partir de hechos y sesiones de juegos."""
        if guild_id is None:
            return 0
        users = database.get_guild_users(guild_id, limit=250)
        if not users:
            return 0
        uid_to_name = {
            int(u["discord_user_id"]): (u.get("display_name") or u.get("username") or str(u["discord_user_id"]))
            for u in users
        }
        facts_by_user = database.get_facts_for_users(list(uid_to_name.keys()), guild_id=guild_id)

        patterns = [
            (re.compile(r"\bjuega(?:\s+a|\s+mucho)?\s+([a-zA-Z0-9áéíóúñÁÉÍÓÚÑ :_-]{3,40})", re.IGNORECASE), "juega", "game"),
            (re.compile(r"\btrabaja\s+(?:en|como)\s+([a-zA-Z0-9áéíóúñÁÉÍÓÚÑ :_-]{3,45})", re.IGNORECASE), "trabaja en", "concept"),
            (re.compile(r"\bestudia\s+([a-zA-Z0-9áéíóúñÁÉÍÓÚÑ :_-]{3,45})", re.IGNORECASE), "estudia", "concept"),
            (re.compile(r"\bvive\s+en\s+([a-zA-Z0-9áéíóúñÁÉÍÓÚÑ :_-]{3,40})", re.IGNORECASE), "vive en", "place"),
            (re.compile(r"\ble\s+gusta(?:\s+mucho)?\s+([a-zA-Z0-9áéíóúñÁÉÍÓÚÑ :_-]{3,40})", re.IGNORECASE), "le gusta", "concept"),
        ]

        edges_added = 0
        for uid, items in facts_by_user.items():
            uname = uid_to_name.get(uid, str(uid))
            for item in items:
                if edges_added >= limit:
                    break
                txt = str(item.get("fact") or "").strip()
                if not txt or re.search(r"\b(?:no|nunca|ya no)\b", txt, re.IGNORECASE):
                    continue
                for pat, rel, tgt_type in patterns:
                    m = pat.search(txt)
                    if m:
                        tgt = re.split(r"[,.;!?]", m.group(1))[0].strip()
                        if len(tgt) >= 3 and len(tgt.split()) <= 5:
                            database.upsert_kg_edge(
                                guild_id=guild_id,
                                source_name=uname,
                                relation=rel,
                                target_name=tgt,
                                source_type="person",
                                target_type=tgt_type,
                                source_user_id=uid,
                                evidence=txt[:180],
                                confidence=float(item.get("confidence") or 0.72),
                                source=str(item.get("source") or "history"),
                                status=str(item.get("status") or "unverified"),
                                channel_id=item.get("channel_id"),
                            )
                            edges_added += 1
                            break

        # También conecta juegos detectados por presencia real
        try:
            top_games = database.get_top_games_in_guild(guild_id, limit=8)
            for g in top_games:
                if edges_added >= limit:
                    break
                game_name = str(g.get("activity_name") or "").strip()
                if not game_name:
                    continue
                freq = database.get_game_frequency_for_target(guild_id, game_name, days=60, limit=5)
                for row in freq:
                    uid = int(row["discord_user_id"])
                    if uid in uid_to_name:
                        database.upsert_kg_edge(
                            guild_id=guild_id,
                            source_name=uid_to_name[uid],
                            relation="juega",
                            target_name=game_name,
                            source_type="person",
                            target_type="game",
                            source_user_id=uid,
                            evidence=f"Detectado en presencia ({row.get('sessions', 1)} sesiones)",
                            confidence=0.92,
                            source="presence",
                            status="confirmed",
                        )
                        edges_added += 1
        except Exception:
            pass

        if edges_added:
            self.invalidate_cache(guild_id)
        return edges_added

    def resolve_entities_in_text(
        self,
        guild_id: int | None,
        text: str,
        guild_members: list[Any] | None = None,
    ) -> dict[str, Any]:
        """Detecta qué usuarios del servidor y nodos del grafo se mencionan en texto libre (sin @)."""
        norm_text = normalize_text(text)
        if not norm_text:
            return {"user_ids": [], "node_ids": [], "matched_names": [], "identity_hints": []}

        padded = f" {norm_text} "
        idx = self._get_guild_index(guild_id)
        token_to_uids: dict[str, list[int]] = {k: list(v) for k, v in idx["token_to_uids"].items()}
        users_by_id: dict[int, dict[str, Any]] = {k: dict(v) for k, v in idx["users_by_id"].items()}

        for member in guild_members or []:
            if getattr(member, "bot", False):
                continue
            uid = int(member.id)
            dname = getattr(member, "display_name", None) or getattr(member, "name", str(uid))
            uname = getattr(member, "name", "") or ""
            if uid not in users_by_id:
                users_by_id[uid] = {
                    "discord_user_id": uid,
                    "display_name": dname,
                    "username": uname,
                }
            for cand in [dname, uname] + derive_safe_stems(uname, dname):
                cn = normalize_text(cand)
                if cn and len(cn) >= 3 and cn not in _STOPWORDS:
                    lst = token_to_uids.setdefault(cn, [])
                    if uid not in lst:
                        lst.append(uid)

        matched_user_ids: list[int] = []
        matched_node_ids: list[int] = []
        matched_names: list[str] = []
        identity_hints: list[str] = []

        # Coincidencia por frase completa con límites de palabra
        for tok, uids in token_to_uids.items():
            if len(tok) < 3 or f" {tok} " not in padded:
                continue
            # Si hay ambigüedad entre muchos usuarios solo para apodo genérico, prioriza máx 2
            for uid in uids[:2]:
                if uid not in matched_user_ids:
                    matched_user_ids.append(uid)

        for tok, nids in idx["node_token_to_ids"].items():
            if len(tok) < 4 or f" {tok} " not in padded:
                continue
            for nid in nids[:2]:
                if nid not in matched_node_ids:
                    matched_node_ids.append(nid)

        for uid in matched_user_ids:
            u = users_by_id.get(uid) or {}
            dname = str(u.get("display_name") or u.get("username") or uid)
            if dname not in matched_names:
                matched_names.append(dname)
            al_list = [
                a
                for a in (idx["user_display_aliases"].get(uid) or [])
                if normalize_text(a) != normalize_text(dname)
            ]
            if al_list:
                identity_hints.append(f"{dname} (también conocido como: {', '.join(al_list[:4])})")
            else:
                uname = str(u.get("username") or "").strip()
                if uname and normalize_text(uname) != normalize_text(dname):
                    identity_hints.append(f"{dname} (@{uname})")

        for nid in matched_node_ids:
            node = idx["nodes_by_id"].get(nid)
            if node:
                nname = str(node.get("name") or "")
                if nname and nname not in matched_names:
                    matched_names.append(nname)

        return {
            "user_ids": matched_user_ids,
            "node_ids": matched_node_ids,
            "matched_names": matched_names,
            "identity_hints": identity_hints,
        }

    def resolve_single_user(
        self,
        guild_id: int | None,
        name_query: str,
        guild_members: list[Any] | None = None,
    ) -> dict[str, Any] | None:
        """Resuelve un único miembro del servidor desde apodo, nombre real o username."""
        q_norm = normalize_text((name_query or "").lstrip("@"))
        if not q_norm or q_norm in _STOPWORDS:
            return None

        idx = self._get_guild_index(guild_id)
        users_by_id: dict[int, dict[str, Any]] = {k: dict(v) for k, v in idx["users_by_id"].items()}
        token_to_uids: dict[str, list[int]] = {k: list(v) for k, v in idx["token_to_uids"].items()}

        for member in guild_members or []:
            if getattr(member, "bot", False):
                continue
            uid = int(member.id)
            dname = getattr(member, "display_name", None) or getattr(member, "name", str(uid))
            uname = getattr(member, "name", "") or ""
            users_by_id.setdefault(
                uid, {"discord_user_id": uid, "display_name": dname, "username": uname}
            )
            for cand in [dname, uname] + derive_safe_stems(uname, dname):
                cn = normalize_text(cand)
                if cn and len(cn) >= 3 and cn not in _STOPWORDS:
                    lst = token_to_uids.setdefault(cn, [])
                    if uid not in lst:
                        lst.append(uid)

        exact_uids = token_to_uids.get(q_norm) or []
        if exact_uids:
            uid = exact_uids[0]
            return users_by_id.get(uid) or {"discord_user_id": uid, "display_name": name_query}

        # Coincidencia por subcadena si es lo suficientemente específica (>=4 chars en ambos)
        if len(q_norm) >= 4:
            for tok, uids in token_to_uids.items():
                if len(tok) >= 4 and (q_norm in tok or tok in q_norm) and len(uids) == 1:
                    uid = uids[0]
                    return users_by_id.get(uid) or {"discord_user_id": uid, "display_name": name_query}
        return None

    def get_compact_member_roster(
        self,
        guild_id: int | None,
        guild_members: list[Any] | None = None,
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        """Devuelve un directorio compacto de miembros y sus apodos para el extractor LLM."""
        idx = self._get_guild_index(guild_id)
        roster: list[dict[str, Any]] = []
        seen: set[int] = set()

        for uid, u in idx["users_by_id"].items():
            seen.add(uid)
            dname = str(u.get("display_name") or u.get("username") or uid)
            aliases = list(dict.fromkeys((idx["user_display_aliases"].get(uid) or []) + [u.get("username") or ""]))
            aliases = [a for a in aliases if a and normalize_text(a) != normalize_text(dname)][:4]
            roster.append({"discord_user_id": uid, "display_name": dname, "aliases": aliases})
            if len(roster) >= limit:
                return roster

        for m in guild_members or []:
            if getattr(m, "bot", False) or int(m.id) in seen:
                continue
            uid = int(m.id)
            seen.add(uid)
            dname = getattr(m, "display_name", None) or getattr(m, "name", str(uid))
            roster.append({"discord_user_id": uid, "display_name": dname, "aliases": []})
            if len(roster) >= limit:
                break
        return roster

    def build_graph_context(
        self,
        guild_id: int | None,
        query_text: str,
        participant_ids: list[int],
        guild_members: list[Any] | None = None,
        max_chars: int = 1200,
        allowed_channel_ids: list[int] | None = None,
    ) -> tuple[str, list[int], list[str]]:
        """Construye contexto 'quién es quién' + relaciones del grafo para las entidades activas."""
        resolved = self.resolve_entities_in_text(guild_id, query_text, guild_members=guild_members)
        expanded_user_ids = list(
            dict.fromkeys(list(resolved["user_ids"]) + [int(x) for x in participant_ids if x is not None])
        )[:10]

        subgraph = database.get_kg_subgraph(
            guild_id=guild_id,
            node_ids=resolved["node_ids"],
            user_ids=expanded_user_ids,
            max_edges=24,
            allowed_channel_ids=allowed_channel_ids,
        )

        lines: list[str] = []
        if resolved["identity_hints"]:
            lines.append(
                "Quién es quién (identidades y apodos detectados): "
                + "; ".join(resolved["identity_hints"][:6])
            )

        edges = subgraph.get("edges") or []
        if edges:
            poison_edge_re = re.compile(
                r"(?:\b(?:tu\s+frase|siempre\s+vuelvo|tu\s+alter\s+ego|t[uú]\s+eres\s+ultron|"
                r"cada\s+(?:vez\s+)?que\s+\w+\s+escriba|cuando\s+alguien\s+diga|tienes\s+que\s+responder)\b)",
                re.IGNORECASE,
            )
            edge_strs: list[str] = []
            for e in edges[:18]:
                rel = str(e.get("relation") or "").replace("_", " ").strip()
                tgt = str(e.get("target_name") or "").strip()
                ev = str(e.get("evidence") or "").strip()
                if poison_edge_re.search(f"{rel} {tgt} {ev}"):
                    continue
                is_conf = e.get("status") == "confirmed" or e.get("source") in ("manual", "correction", "presence")
                # Nunca inyecta fusiones de identidad ('alter ego' / 'misma persona') generadas en auto sin confirmar
                if not is_conf and re.search(r"\b(?:alter\s+ego|misma\s+persona|es\s+el\s+mismo)\b", rel, re.IGNORECASE):
                    continue
                # Descarta notas largas mal encapsuladas como arista con múltiples @menciones o prefijo conversacional
                if rel == "dato confirmado" and (
                    tgt.startswith((",", "no,", "no ")) or tgt.count("@") >= 2
                ):
                    continue
                tag = "[confirmado] " if is_conf else "[sin confirmar] "
                edge_strs.append(f"- {tag}{e['source_name']} -> {rel} -> {tgt}")
            if edge_strs:
                lines.append("Red de conocimientos y relaciones del servidor:\n" + "\n".join(edge_strs))

        block = "\n".join(lines).strip()
        if len(block) > max_chars:
            block = block[: max_chars - 3].rstrip() + "..."
        return block, expanded_user_ids, resolved["matched_names"]

    def format_entity_dossier(
        self,
        guild_id: int | None,
        query: str = "",
        guild_members: list[Any] | None = None,
        allowed_channel_ids: list[int] | None = None,
    ) -> str:
        """Devuelve un resumen legible de identidad y conexiones del grafo respetando permisos."""
        clean_q = (query or "").strip()
        if not clean_q:
            stats = database.get_kg_stats(guild_id)
            edges_sample = database.get_kg_subgraph(
                guild_id=guild_id,
                node_ids=[n["id"] for n in database.get_kg_nodes_for_guild(guild_id, limit=8)],
                user_ids=[],
                max_edges=14,
                allowed_channel_ids=allowed_channel_ids,
            ).get("edges") or []
            lines = [
                f"**Red de Conocimientos e Identidades:** `{stats['nodes_count']}` nodos, `{stats['edges_count']}` conexiones activas, `{stats['aliases_count']}` apodos."
            ]
            if edges_sample:
                lines.append("\n**Conexiones recientes:**")
                for e in edges_sample[:12]:
                    is_conf = e.get("status") == "confirmed" or e.get("source") in ("manual", "correction", "presence")
                    tag = " *(confirmado)*" if is_conf else " *(sin confirmar)*"
                    rel = str(e.get("relation") or "").replace("_", " ")
                    lines.append(f"- **{e['source_name']}** → _{rel}_ → **{e['target_name']}**{tag}")
            else:
                lines.append("\nTodavía no hay relaciones guardadas. Iré aprendiendo automáticamente o usa `!alias @usuario apodo`.")
            return "\n".join(lines)

        resolved_user = self.resolve_single_user(guild_id, clean_q, guild_members=guild_members)
        resolved_all = self.resolve_entities_in_text(guild_id, clean_q, guild_members=guild_members)
        user_ids = [int(resolved_user["discord_user_id"])] if resolved_user else list(resolved_all["user_ids"])
        node_ids = list(resolved_all["node_ids"])

        if not user_ids and not node_ids:
            return f"No tengo ninguna ficha o nodo conectado en mi red para **{clean_q}**."

        subgraph = database.get_kg_subgraph(
            guild_id,
            node_ids=node_ids,
            user_ids=user_ids,
            max_edges=20,
            allowed_channel_ids=allowed_channel_ids,
        )
        lines: list[str] = []

        if resolved_user:
            uid = int(resolved_user["discord_user_id"])
            dname = resolved_user.get("display_name") or resolved_user.get("username") or str(uid)
            aliases = database.get_aliases_for_users([uid], guild_id).get(uid) or []
            facts = database.get_facts_for_users(
                [uid], guild_id=guild_id, allowed_channel_ids=allowed_channel_ids
            ).get(uid, [])
            profs = database.get_user_profiles([uid])
            prof = profs.get(uid)
            lines.append(f"**Quién es {dname}** (`@{resolved_user.get('username') or 'usuario'}`)")
            if aliases:
                lines.append(f"- **Apodos/alias conocidos:** {', '.join(aliases[:8])}")
            if prof and prof.get("personality_summary"):
                lines.append(f"- **Perfil:** {prof['personality_summary']}")
            if facts:
                fact_list = [
                    f"`#{f['id']}` {'[confirmado] ' if f.get('status') == 'confirmed' else ''}{f['fact']}"
                    for f in list(reversed(facts))[:8]
                ]
                lines.append("- **Datos recordados:** " + " | ".join(fact_list))
        else:
            nodes = subgraph.get("nodes") or []
            if nodes:
                n = nodes[0]
                lines.append(f"**Nodo en la red: {n['name']}** (`{n['node_type']}`)")
                if n.get("summary"):
                    lines.append(f"- {n['summary']}")

        edges = subgraph.get("edges") or []
        if edges:
            clean_edges = [
                e for e in edges
                if str(e.get("source_name") or "").strip().lower() != str(e.get("target_name") or "").strip().lower()
                and "|" not in str(e.get("source_name") or "")
                and "|" not in str(e.get("target_name") or "")
                and str(e.get("source_name") or "").strip().lower() not in ("ultron", "author")
                and str(e.get("target_name") or "").strip().lower() not in ("ultron", "author")
            ]
            if clean_edges:
                lines.append("\n**Conexiones en la red de conocimientos:**")
                for e in clean_edges[:12]:
                    is_conf = e.get("status") == "confirmed" or e.get("source") in ("manual", "correction", "presence")
                    tag = " *(confirmado)*" if is_conf else " *(sin confirmar)*"
                    rel = str(e.get("relation") or "").replace("_", " ")
                    lines.append(f"- **{e['source_name']}** → _{rel}_ → **{e['target_name']}**{tag}")

        return "\n".join(lines) if lines else f"No encontré detalles extra para **{clean_q}**."
