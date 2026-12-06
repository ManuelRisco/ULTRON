import asyncio
import logging
from collections import defaultdict
from datetime import datetime
from typing import Any

import discord

import database

logger = logging.getLogger(__name__)

_STATUS_ES = {
    "online": "en línea",
    "idle": "ausente",
    "dnd": "no molestar",
    "offline": "desconectado",
    "invisible": "desconectado",
}

_ACT_TYPE_ES = {
    "playing": "jugando",
    "streaming": "transmitiendo",
    "listening": "escuchando",
    "watching": "viendo",
    "competing": "compitiendo",
}


def format_duration_short(seconds: int | float | None) -> str:
    sec = max(0, int(seconds or 0))
    if sec < 60:
        return f"{sec} s"
    mins, rem_s = divmod(sec, 60)
    if mins < 60:
        return f"{mins} min"
    hours, rem_m = divmod(mins, 60)
    if hours < 24:
        return f"{hours} h {rem_m} min" if rem_m else f"{hours} h"
    days, rem_h = divmod(hours, 24)
    return f"{days} d {rem_h} h"


def _extract_trackable_activities(
    activities: tuple[Any, ...] | list[Any] | None,
) -> dict[tuple[str, str], tuple[str | None, str | None]]:
    """Extrae juegos, Spotify, streams o apps activas ignorando CustomActivity."""
    found: dict[tuple[str, str], tuple[str | None, str | None]] = {}
    for act in activities or ():
        act_type_obj = getattr(act, "type", None)
        act_type = getattr(act_type_obj, "name", str(act_type_obj or "playing")).lower()
        if act_type == "custom":
            continue

        name = str(getattr(act, "name", "") or "").strip()
        if not name:
            continue

        details = getattr(act, "title", None) or getattr(act, "details", None) or getattr(act, "game", None)
        state_text = getattr(act, "artist", None) or getattr(act, "state", None)
        if isinstance(getattr(act, "artists", None), list) and act.artists:
            state_text = ", ".join(str(a) for a in act.artists[:3])

        found[(act_type, name[:160])] = (
            str(details)[:200] if details else None,
            str(state_text)[:200] if state_text else None,
        )
    return found


def _client_status_label(member: discord.Member) -> str:
    parts = []
    for dev in ("desktop", "mobile", "web"):
        val = str(getattr(member, f"{dev}_status", "offline") or "offline")
        if val != "offline":
            parts.append(f"{dev}:{val}")
    return ",".join(parts) if parts else "offline"


class PresenceService:
    """Monitorea automáticamente presencia, juegos y actividad en canales de voz."""

    def __init__(self) -> None:
        self._live_voice_members: dict[int, dict[int, dict[str, Any]]] = defaultdict(dict)
        self._last_status: dict[int, dict[int, str]] = defaultdict(dict)
        self._sync_lock = asyncio.Lock()

    async def sync_guild_on_ready(self, guild: discord.Guild) -> None:
        """Sincroniza el estado inicial de juegos y voz al arrancar el bot."""
        async with self._sync_lock:
            active_activities: set[tuple[int, str, str]] = set()
            active_voice_pairs: set[tuple[int, int]] = set()
            now = datetime.now()

            users_batch: list[tuple[int, str, str]] = []
            for member in guild.members:
                if member.bot:
                    continue
                users_batch.append((member.id, member.name, member.display_name))

                status_str = str(getattr(member, "status", "offline") or "offline")
                self._last_status[guild.id][member.id] = status_str

                acts = _extract_trackable_activities(getattr(member, "activities", None))
                for (act_type, act_name), (details, state_text) in acts.items():
                    active_activities.add((member.id, act_type, act_name))
                    await asyncio.to_thread(
                        database.start_activity_session,
                        guild.id,
                        member.id,
                        member.display_name,
                        act_type,
                        act_name,
                        details,
                        state_text,
                    )

            if users_batch:
                await asyncio.to_thread(database.upsert_users_batch, users_batch)

            await asyncio.to_thread(
                database.close_stale_activity_sessions, guild.id, active_activities
            )

            all_voice_chans = list(getattr(guild, "voice_channels", []) or []) + list(
                getattr(guild, "stage_channels", []) or []
            )
            for vc in all_voice_chans:
                for member in vc.members:
                    if member.bot or member.voice is None:
                        continue
                    v = member.voice
                    is_muted = bool(v.self_mute or v.mute)
                    is_deaf = bool(v.self_deaf or v.deaf)
                    is_streaming = bool(v.self_stream)
                    is_video = bool(v.self_video)

                    active_voice_pairs.add((member.id, vc.id))
                    self._live_voice_members[vc.id][member.id] = {
                        "display_name": member.display_name,
                        "channel_name": vc.name,
                        "joined_at": now,
                        "last_spoke_at": None,
                        "spoke_count": 0,
                        "is_muted": is_muted,
                        "is_deafened": is_deaf,
                        "is_streaming": is_streaming,
                        "is_video": is_video,
                    }
                    await asyncio.to_thread(
                        database.start_voice_session,
                        guild.id,
                        vc.id,
                        vc.name,
                        member.id,
                        member.display_name,
                        is_muted,
                        is_deaf,
                        is_streaming,
                        is_video,
                    )

            await asyncio.to_thread(
                database.close_stale_voice_sessions, guild.id, active_voice_pairs
            )
            logger.info(
                "Presencia sincronizada en %s: %d actividades activas, %d usuarios en voz.",
                guild.name,
                len(active_activities),
                len(active_voice_pairs),
            )

    async def on_presence_update(
        self,
        before: discord.Member,
        after: discord.Member,
    ) -> None:
        """Registra cambios de estado y sesiones de juegos/apps automáticamente."""
        if after.bot or after.guild is None:
            return

        guild_id = after.guild.id
        await asyncio.to_thread(
            database.upsert_user, after.id, after.name, after.display_name
        )

        prev_status = str(getattr(before, "status", "") or "") or self._last_status[guild_id].get(after.id)
        new_status = str(getattr(after, "status", "offline") or "offline")
        if prev_status != new_status:
            self._last_status[guild_id][after.id] = new_status
            await asyncio.to_thread(
                database.log_presence_change,
                guild_id,
                after.id,
                after.display_name,
                new_status,
                prev_status,
                _client_status_label(after),
            )

        before_acts = _extract_trackable_activities(getattr(before, "activities", None))
        after_acts = _extract_trackable_activities(getattr(after, "activities", None))

        for (act_type, act_name) in before_acts.keys() - after_acts.keys():
            await asyncio.to_thread(
                database.end_activity_session, after.id, act_type, act_name
            )

        for key, (details, state_text) in after_acts.items():
            act_type, act_name = key
            prev_vals = before_acts.get(key)
            if key not in before_acts or prev_vals != (details, state_text):
                await asyncio.to_thread(
                    database.start_activity_session,
                    guild_id,
                    after.id,
                    after.display_name,
                    act_type,
                    act_name,
                    details,
                    state_text,
                )

    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        """Registra entradas, salidas, mute, sordera y transmisiones en canales de voz."""
        if member.bot or member.guild is None:
            return

        await asyncio.to_thread(
            database.upsert_user, member.id, member.name, member.display_name
        )

        guild_id = member.guild.id
        before_ch = before.channel
        after_ch = after.channel
        now = datetime.now()

        if before_ch is not None and (after_ch is None or before_ch.id != after_ch.id):
            self._live_voice_members.get(before_ch.id, {}).pop(member.id, None)
            await asyncio.to_thread(database.end_voice_session, member.id, before_ch.id)

        if after_ch is not None:
            is_muted = bool(after.self_mute or after.mute)
            is_deaf = bool(after.self_deaf or after.deaf)
            is_streaming = bool(after.self_stream)
            is_video = bool(after.self_video)

            existing = self._live_voice_members[after_ch.id].get(member.id)
            if before_ch is None or before_ch.id != after_ch.id or existing is None:
                self._live_voice_members[after_ch.id][member.id] = {
                    "display_name": member.display_name,
                    "channel_name": after_ch.name,
                    "joined_at": now,
                    "last_spoke_at": None,
                    "spoke_count": 0,
                    "is_muted": is_muted,
                    "is_deafened": is_deaf,
                    "is_streaming": is_streaming,
                    "is_video": is_video,
                }
                await asyncio.to_thread(
                    database.start_voice_session,
                    guild_id,
                    after_ch.id,
                    after_ch.name,
                    member.id,
                    member.display_name,
                    is_muted,
                    is_deaf,
                    is_streaming,
                    is_video,
                )
            else:
                existing.update(
                    {
                        "display_name": member.display_name,
                        "is_muted": is_muted,
                        "is_deafened": is_deaf,
                        "is_streaming": is_streaming,
                        "is_video": is_video,
                    }
                )
                await asyncio.to_thread(
                    database.update_voice_session_flags,
                    member.id,
                    after_ch.id,
                    is_muted,
                    is_deaf,
                    is_streaming,
                    is_video,
                )

    async def record_user_spoke(
        self,
        guild_id: int | None,
        channel_id: int,
        user_id: int,
        display_name: str,
        duration_seconds: float,
    ) -> None:
        """Actualiza cuándo habló por última vez alguien conectado en voz."""
        now = datetime.now()
        entry = self._live_voice_members[channel_id].get(user_id)
        if entry is None:
            self._live_voice_members[channel_id][user_id] = {
                "display_name": display_name,
                "channel_name": str(channel_id),
                "joined_at": now,
                "last_spoke_at": now,
                "spoke_count": 1,
                "is_muted": False,
                "is_deafened": False,
                "is_streaming": False,
                "is_video": False,
            }
        else:
            entry["last_spoke_at"] = now
            entry["spoke_count"] = int(entry.get("spoke_count", 0)) + 1

        await asyncio.to_thread(
            database.record_voice_speech_activity,
            user_id,
            channel_id,
            duration_seconds,
        )

    def _describe_voice_member(
        self,
        member: discord.Member,
        channel_id: int,
        now: datetime,
    ) -> str:
        v = member.voice
        meta = self._live_voice_members.get(channel_id, {}).get(member.id, {})
        tags: list[str] = []

        if v and (v.self_stream):
            tags.append("TRANSMITIENDO")
        if v and (v.self_video):
            tags.append("cámara")
        if v and (v.self_deaf or v.deaf):
            tags.append("ensordecido")
        elif v and (v.self_mute or v.mute):
            tags.append("muteado")

        last_spoke = meta.get("last_spoke_at")
        joined_at = meta.get("joined_at") or now
        spoke_count = int(meta.get("spoke_count") or 0)
        if last_spoke is not None:
            idle_sec = (now - last_spoke).total_seconds()
            if idle_sec >= 180:
                tags.append(f"callado hace {format_duration_short(idle_sec)}")
            else:
                tags.append(f"habló ({spoke_count}x)")
        else:
            joined_sec = (now - joined_at).total_seconds()
            if joined_sec >= 60:
                tags.append(f"sin hablar ({format_duration_short(joined_sec)} en sala)")
            else:
                tags.append("conectado")

        acts = _extract_trackable_activities(getattr(member, "activities", None))
        if acts:
            (a_type, a_name), _ = next(iter(acts.items()))
            tags.append(f"{_ACT_TYPE_ES.get(a_type, a_type)}: {a_name}")

        return f"{member.display_name} [{', '.join(tags)}]"

    @staticmethod
    def is_member_playing_game(guild: discord.Guild | None, user_id: int) -> str | None:
        """Devuelve el nombre del juego si el miembro tiene actividad Playing activa."""
        if guild is None or not user_id:
            return None
        member = guild.get_member(user_id)
        if member is None:
            return None
        for act in getattr(member, "activities", ()) or ():
            act_type = getattr(act, "type", None)
            if act_type == discord.ActivityType.playing:
                name = str(getattr(act, "name", "") or "").strip()
                if name:
                    return name
        return None

    async def build_voice_status_report(
        self,
        guild: discord.Guild | None,
        target_channel: discord.VoiceChannel | discord.StageChannel | None = None,
        allowed_channel_ids: set[int] | None = None,
    ) -> str:
        """Genera un resumen completo en español de quién está en voz, quién no habla y quién transmite."""
        if guild is None:
            return "Este resumen solo funciona dentro de un servidor."

        now = datetime.now()
        channels = (
            [target_channel]
            if target_channel is not None
            else (
                list(getattr(guild, "voice_channels", []) or [])
                + list(getattr(guild, "stage_channels", []) or [])
            )
        )
        if allowed_channel_ids is not None:
            channels = [
                ch for ch in channels if getattr(ch, "id", None) in allowed_channel_ids
            ]

        lines: list[str] = []
        active_humans = 0
        any_stream = False

        for vc in channels:
            humans = [m for m in vc.members if not m.bot]
            bot_in_vc = any(m.id == guild.me.id for m in vc.members) if guild.me else False
            if not humans and not bot_in_vc:
                continue
            active_humans += len(humans)
            marker = " *(Ultron conectado aquí)*" if bot_in_vc else ""
            lines.append(f"**🔊 {vc.name}** ({len(humans)} personas){marker}:")
            if not humans:
                lines.append("- Solo estoy yo en la sala.")
            for m in humans:
                if m.voice and m.voice.self_stream:
                    any_stream = True
                lines.append(f"- {self._describe_voice_member(m, vc.id, now)}")

        if active_humans == 0 and not lines:
            lines.append("Ahora mismo no hay nadie conectado en ningún canal de voz.")

        if any_stream:
            lines.append(
                "\n*(Nota: Discord no permite a los bots ver el video de pantalla compartida; "
                "solo detecto quién está transmitiendo y qué juego/app usa. Si quieren que la vea, manden captura por texto.)*"
            )

        stats = await asyncio.to_thread(database.get_voice_activity_stats, guild.id, None, 30)
        if stats:
            lines.append("\n**Actividad reciente en voz (últimos 30 días en BD):**")
            for row in stats[:6]:
                stream_tag = " | transmitió" if row.get("ever_streamed") else ""
                lines.append(
                    f"- **{row['display_name']}**: {format_duration_short(row['total_seconds'])} "
                    f"({row['sessions_count']} llamadas, habló {row['total_utters']} veces{stream_tag})"
                )

        return "\n".join(lines)

    async def build_activity_report(
        self,
        guild: discord.Guild | None,
        target_member: discord.Member | None = None,
        days: int = 30,
    ) -> str:
        """Resume estados online, qué juegan ahora y cada cuánto juega cada persona."""
        if guild is None:
            return "Esta consulta solo funciona dentro de un servidor."

        if target_member is not None:
            status_es = _STATUS_ES.get(str(getattr(target_member, "status", "offline")), "desconectado")
            acts = _extract_trackable_activities(getattr(target_member, "activities", None))
            lines = [f"**Estado actual de {target_member.display_name}:** `{status_es}`"]
            if acts:
                for (a_type, a_name), (details, state_text) in acts.items():
                    extra = " - ".join(p for p in (details, state_text) if p)
                    lines.append(
                        f"- Ahora {_ACT_TYPE_ES.get(a_type, a_type)}: **{a_name}**"
                        + (f" ({extra})" if extra else "")
                    )
            else:
                lines.append("- No tiene ningún juego o app activa visible ahora mismo.")

            stats = await asyncio.to_thread(database.get_user_activity_stats, target_member.id, days)
            if stats:
                lines.append(f"\n**Historial en últimos {days} días:**")
                for row in stats[:8]:
                    now_tag = " *(jugando ahora)*" if row.get("is_playing_now") else ""
                    lines.append(
                        f"- **{row['activity_name']}** ({_ACT_TYPE_ES.get(row['activity_type'], row['activity_type'])}): "
                        f"{format_duration_short(row['total_seconds'])} en {row['sessions_count']} sesiones "
                        f"({row['active_days']} días distintos){now_tag}"
                    )
            else:
                lines.append(
                    "\nTodavía no tengo sesiones registradas suyas en la BD "
                    "(asegúrate de tener **Presence Intent** activo en Discord Developer Portal)."
                )
            return "\n".join(lines)

        now_playing: list[str] = []
        status_counts: dict[str, int] = defaultdict(int)
        for m in guild.members:
            if m.bot:
                continue
            st = str(getattr(m, "status", "offline") or "offline")
            status_counts[st] += 1
            acts = _extract_trackable_activities(getattr(m, "activities", None))
            if acts:
                desc_list = [f"{_ACT_TYPE_ES.get(t, t)} **{n}**" for (t, n) in acts.keys()]
                now_playing.append(f"- **{m.display_name}** ({_STATUS_ES.get(st, st)}): {', '.join(desc_list)}")

        lines = [
            f"**Estados en {guild.name}:** "
            f"{status_counts.get('online', 0)} en línea, "
            f"{status_counts.get('idle', 0)} ausentes, "
            f"{status_counts.get('dnd', 0)} en no molestar."
        ]
        if now_playing:
            lines.append("\n**Jugando / activos ahora mismo:**")
            lines.extend(now_playing[:15])
        else:
            lines.append("\nNadie aparece jugando o escuchando algo ahora mismo.")

        top_games = await asyncio.to_thread(database.get_guild_activity_leaderboard, guild.id, days, 10)
        if top_games:
            lines.append(f"\n**Juegos y apps más frecuentes ({days} días en BD):**")
            for row in top_games:
                lines.append(
                    f"- **{row['activity_name']}**: {format_duration_short(row['total_seconds'])} totales | "
                    f"{row['sessions_count']} sesiones | {row['unique_players']} jugadores | {row['active_days']} días"
                )
        return "\n".join(lines)

    async def build_live_context_for_llm(
        self,
        guild: discord.Guild | None,
        participant_ids: list[int],
        active_voice_channel_id: int | None = None,
        include_voice: bool = True,
        allowed_channel_ids: set[int] | None = None,
    ) -> str:
        """Contexto breve en tiempo real sobre voz, streams y juegos para inyectar a Qwen."""
        if guild is None:
            return ""

        now = datetime.now()
        sections: list[str] = []

        if include_voice:
            voice_lines: list[str] = []
            all_voice = list(getattr(guild, "voice_channels", []) or []) + list(
                getattr(guild, "stage_channels", []) or []
            )
            for vc in all_voice:
                if (
                    allowed_channel_ids is not None
                    and vc.id not in allowed_channel_ids
                    and vc.id != active_voice_channel_id
                ):
                    continue
                humans = [m for m in vc.members if not m.bot]
                if not humans and vc.id != active_voice_channel_id:
                    continue
                members_desc = [self._describe_voice_member(m, vc.id, now) for m in humans]
                if members_desc:
                    here_tag = " [donde estás conectado]" if vc.id == active_voice_channel_id else ""
                    voice_lines.append(f"#{vc.name}{here_tag}: {'; '.join(members_desc)}")
            if voice_lines:
                sections.append("En canales de voz ahora: " + " | ".join(voice_lines[:3]))

        activity_lines: list[str] = []
        for uid in participant_ids[:5]:
            member = guild.get_member(uid)
            if member is None:
                continue
            st = _STATUS_ES.get(str(getattr(member, "status", "offline") or "offline"), "desconectado")
            acts = _extract_trackable_activities(getattr(member, "activities", None))
            if acts:
                act_txt = ", ".join(f"{_ACT_TYPE_ES.get(t, t)} {n}" for (t, n) in acts.keys())
                activity_lines.append(f"{member.display_name} ({st}, ahora {act_txt})")
            else:
                stats = await asyncio.to_thread(database.get_user_activity_stats, uid, 14)
                if stats:
                    top = stats[0]
                    activity_lines.append(
                        f"{member.display_name} ({st}, suele jugar {top['activity_name']} [{format_duration_short(top['total_seconds'])} en 14d])"
                    )
                else:
                    activity_lines.append(f"{member.display_name} ({st})")
        if activity_lines:
            sections.append("Estados y juegos recientes: " + " | ".join(activity_lines))

        return "\n".join(sections)[:950]
