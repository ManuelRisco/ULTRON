import asyncio
import logging
import re
import struct
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

import davey
import discord
import nacl.secret
from discord.utils import MISSING
from discord.voice_state import VoiceConnectionState

import database
import intent_router
from voice_cloning_service import VoiceCloningService

logger = logging.getLogger(__name__)

VOICE_TRAINING_PROMPTS = [
    "Hola a todos, estoy entrenando mi voz para que Ultron aprenda cómo hablo en este servidor.",
    "Qué onda banda, ¿qué vamos a jugar hoy por la noche? Avísenme cuando entren al canal.",
    "La verdad me da bastante risa cuando nos quedamos hasta tarde charlando de cualquier tontería.",
    "¿Alguien sabe dónde dejé mis cosas? Juro que hace cinco minutos estaban justo aquí arriba.",
    "Perfecto, con estas cinco frases claras y naturales Ultron ya tendrá suficiente para imitar mi tono.",
]

PCM_BYTES_PER_SECOND = 48000 * 2 * 2  # 48 kHz * 2 canales * 2 bytes int16 = 192,000 B/s

_VOICE_WAKE_RE = re.compile(
    r"\b(?:u+l+t+r+[oa]+n*(?:cito|sito|azo|in|zote)?|ultro|ultra|ultran|oltron|eltron)\b",
    re.IGNORECASE,
)

UtteranceCallback = Callable[[int, int, int, bytes, float], Awaitable[None]]
VoiceIntentCallback = Callable[[discord.Guild, discord.Member, discord.abc.Messageable | None, dict[str, Any]], Awaitable[bool]]


def ensure_opus_loaded() -> bool:
    """Asegura que libopus esté cargado en Windows antes de usar voz o decoders."""
    if discord.opus.is_loaded():
        return True
    base = Path(discord.__file__).resolve().parent / "bin"
    for name in ("libopus-0.x64.dll", "libopus-0.x86.dll"):
        candidate = base / name
        if candidate.is_file():
            try:
                discord.opus.load_opus(str(candidate))
                if discord.opus.is_loaded():
                    logger.info("Opus cargado desde %s", candidate)
                    return True
            except Exception as exc:
                logger.warning("No se pudo cargar %s: %s", candidate, exc)
    return discord.opus.is_loaded()


def decrypt_rtp_audio_packet(
    packet: bytes,
    secret_key: bytes | list[int],
    mode: str,
) -> tuple[int, bytes] | None:
    """Descifra la capa de transporte RTP de Discord y devuelve (ssrc, payload_opus)."""
    if not packet or len(packet) < 28 or not secret_key:
        return None
    if (packet[0] & 0xC0) != 0x80:
        return None
    if 200 <= packet[1] <= 204:
        return None
    if (packet[1] & 0x7F) != 120:
        return None

    ssrc = struct.unpack_from(">I", packet, 8)[0]
    key_bytes = bytes(secret_key)
    csrc_count = packet[0] & 0x0F
    has_ext = bool(packet[0] & 0x10)
    has_pad = bool(packet[0] & 0x20)
    base_len = 12 + 4 * csrc_count

    if mode == "aead_xchacha20_poly1305_rtpsize":
        if has_ext:
            if len(packet) < base_len + 4 + 20:
                return None
            ext_words = struct.unpack_from(">H", packet, base_len + 2)[0]
            aad_len = base_len + 4
        else:
            if len(packet) < base_len + 20:
                return None
            ext_words = 0
            aad_len = base_len

        aad = packet[:aad_len]
        nonce = packet[-4:].ljust(24, b"\x00")
        ciphertext = packet[aad_len:-4]
        try:
            plaintext = nacl.secret.Aead(key_bytes).decrypt(ciphertext, aad, nonce)
        except Exception:
            return None

        ext_body_len = ext_words * 4
        if ext_body_len:
            if len(plaintext) <= ext_body_len:
                return None
            payload = plaintext[ext_body_len:]
        else:
            payload = plaintext
    elif mode == "xsalsa20_poly1305_lite":
        if len(packet) < base_len + 20:
            return None
        nonce = packet[-4:].ljust(24, b"\x00")
        try:
            plaintext = nacl.secret.SecretBox(key_bytes).decrypt(
                packet[base_len:-4], nonce
            )
        except Exception:
            return None
        payload = plaintext
        if has_ext and len(payload) >= 4:
            ext_words = struct.unpack_from(">H", payload, 2)[0]
            offset = 4 + ext_words * 4
            if len(payload) <= offset:
                return None
            payload = payload[offset:]
    else:
        return None

    if has_pad and payload:
        pad_len = payload[-1]
        if 0 < pad_len <= len(payload):
            payload = payload[:-pad_len]

    return ssrc, payload


class UltronVoiceClient(discord.VoiceClient):
    """VoiceClient de Discord con descifrado DAVE E2EE + RTP y captura por usuario."""

    def __init__(self, client: discord.Client, channel: discord.abc.Connectable) -> None:
        ensure_opus_loaded()
        self._recv_lock = threading.Lock()
        self._ssrc_to_user: dict[int, int] = {}
        self._decoders: dict[int, discord.opus.Decoder] = {}
        self._pcm_buffers: dict[int, bytearray] = defaultdict(bytearray)
        self._last_packet_at: dict[int, float] = {}
        self._first_packet_at: dict[int, float] = {}
        self._utterance_callback: UtteranceCallback | None = None
        self._utterance_task: asyncio.Task | None = None
        self._listening = False
        self._dave_ok = 0
        self._dave_err = 0
        self._dave_passthrough = 0
        self._last_dave_warn_at = 0.0
        super().__init__(client, channel)

    def create_connection_state(self) -> VoiceConnectionState:
        return VoiceConnectionState(self, hook=self._ws_hook)

    async def _ws_hook(self, ws: Any, msg: dict[str, Any]) -> None:
        op = msg.get("op")
        data = msg.get("d")
        if not isinstance(data, dict):
            return

        if op == 5:  # SPEAKING
            ssrc = data.get("ssrc")
            uid = data.get("user_id")
            if ssrc is not None and uid is not None:
                with self._recv_lock:
                    self._ssrc_to_user[int(ssrc)] = int(uid)
        elif op == 12:  # CLIENT_CONNECT
            ssrc = data.get("audio_ssrc")
            uid = data.get("user_id")
            if ssrc is not None and uid is not None:
                with self._recv_lock:
                    self._ssrc_to_user[int(ssrc)] = int(uid)
        elif op == 13:  # CLIENT_DISCONNECT
            uid = data.get("user_id")
            if uid is not None:
                uid_int = int(uid)
                with self._recv_lock:
                    self._pcm_buffers.pop(uid_int, None)
                    self._last_packet_at.pop(uid_int, None)
                    self._first_packet_at.pop(uid_int, None)
                    self._decoders.pop(uid_int, None)
                    for ssrc_k in [k for k, v in self._ssrc_to_user.items() if v == uid_int]:
                        self._ssrc_to_user.pop(ssrc_k, None)

    def clear_user_buffer(self, user_id: int) -> None:
        with self._recv_lock:
            self._pcm_buffers.pop(int(user_id), None)
            self._last_packet_at.pop(int(user_id), None)
            self._first_packet_at.pop(int(user_id), None)

    def start_listening(self, callback: UtteranceCallback) -> None:
        if self._listening:
            self._utterance_callback = callback
            return
        self._utterance_callback = callback
        self._connection.add_socket_listener(self._on_udp_packet)
        self._listening = True
        if self._utterance_task is None or self._utterance_task.done():
            self._utterance_task = self.loop.create_task(self._utterance_loop())

    def stop_listening(self) -> None:
        if self._listening:
            try:
                self._connection.remove_socket_listener(self._on_udp_packet)
            except Exception:
                pass
            self._listening = False
        if self._utterance_task is not None and not self._utterance_task.done():
            self._utterance_task.cancel()
        self._utterance_task = None

    async def disconnect(self, *, force: bool = False) -> None:
        self.stop_listening()
        await super().disconnect(force=force)

    def cleanup(self) -> None:
        self.stop_listening()
        super().cleanup()

    def _on_udp_packet(self, data: bytes) -> None:
        if not self.is_connected() or self.secret_key is MISSING:
            return
        try:
            decrypted = decrypt_rtp_audio_packet(data, self.secret_key, str(self.mode))
            if decrypted is None:
                return
            ssrc, payload = decrypted
            if self.ssrc is not MISSING and ssrc == self.ssrc:
                return

            with self._recv_lock:
                user_id = self._ssrc_to_user.get(ssrc)
            if user_id is None or (self.user and user_id == self.user.id):
                return

            dave_session = self._connection.dave_session
            if (
                dave_session is not None
                and self._connection.dave_protocol_version > 0
                and dave_session.ready
            ):
                try:
                    payload = dave_session.decrypt(user_id, davey.MediaType.audio, payload)
                    self._dave_ok += 1
                except Exception as exc:
                    can_pass = hasattr(dave_session, "can_passthrough") and dave_session.can_passthrough(user_id)
                    if can_pass:
                        self._dave_passthrough += 1
                    else:
                        self._dave_err += 1
                        now_w = time.monotonic()
                        if now_w - self._last_dave_warn_at >= 30.0:
                            self._last_dave_warn_at = now_w
                            logger.warning(
                                "[Voz DAVE] Error descifrando audio de user=%s (v=%s, ok=%d, err=%d): %s",
                                user_id,
                                self._connection.dave_protocol_version,
                                self._dave_ok,
                                self._dave_err,
                                exc,
                            )
                        return

            if not payload or payload == b"\xf8\xff\xfe" or len(payload) <= 3:
                return

            with self._recv_lock:
                decoder = self._decoders.get(user_id)
                if decoder is None:
                    decoder = discord.opus.Decoder()
                    self._decoders[user_id] = decoder
                pcm = decoder.decode(payload, fec=False)
                if not pcm:
                    return
                now = time.monotonic()
                buf = self._pcm_buffers[user_id]
                if not buf:
                    self._first_packet_at[user_id] = now
                buf.extend(pcm)
                self._last_packet_at[user_id] = now
        except Exception:
            return

    async def _utterance_loop(self) -> None:
        try:
            while self.is_connected():
                await asyncio.sleep(0.15)
                now = time.monotonic()
                ready: list[tuple[int, bytes, float]] = []

                with self._recv_lock:
                    for uid in list(self._pcm_buffers.keys()):
                        buf = self._pcm_buffers.get(uid)
                        if not buf:
                            continue
                        last_t = self._last_packet_at.get(uid, now)
                        first_t = self._first_packet_at.get(uid, now)
                        duration = len(buf) / float(PCM_BYTES_PER_SECOND)
                        silence_gap = now - last_t
                        total_elapsed = now - first_t

                        if silence_gap >= 0.95 or duration >= 14.0 or total_elapsed >= 18.0:
                            pcm_copy = bytes(buf)
                            self._pcm_buffers.pop(uid, None)
                            self._last_packet_at.pop(uid, None)
                            self._first_packet_at.pop(uid, None)
                            if duration >= 0.45:
                                ready.append((uid, pcm_copy, duration))

                if ready and self._utterance_callback is not None:
                    guild_id = self.guild.id
                    channel_id = self.channel.id
                    for uid, pcm_copy, dur in ready:
                        asyncio.create_task(
                            self._dispatch_utterance(guild_id, channel_id, uid, pcm_copy, dur)
                        )
        except asyncio.CancelledError:
            return

    async def _dispatch_utterance(
        self,
        guild_id: int,
        channel_id: int,
        user_id: int,
        pcm_bytes: bytes,
        duration: float,
    ) -> None:
        if self._utterance_callback is None:
            return
        try:
            await self._utterance_callback(guild_id, channel_id, user_id, pcm_bytes, duration)
        except Exception:
            logger.exception("Error procesando audio entrante en canal de voz %s", channel_id)


@dataclass
class VoiceTrainingSession:
    guild_id: int
    voice_channel_id: int
    text_channel: Any
    requester_id: int
    target_user_id: int
    target_display_name: str
    state: str = "awaiting_consent"  # awaiting_consent | recording
    step_index: int = 0
    sample_paths: list[str] = field(default_factory=list)
    sample_transcripts: list[str] = field(default_factory=list)
    total_audio_seconds: float = 0.0
    prompt_ready_at: float = 0.0
    created_at: float = field(default_factory=time.monotonic)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class VoiceManager:
    """Coordina llamadas de voz, TTS normal/clonado, escucha Whisper y entrenamiento guiado."""

    def __init__(
        self,
        bot: discord.Client,
        voice_cloning: VoiceCloningService,
        presence: Any,
        llm: Any,
        intent_callback: VoiceIntentCallback | None = None,
    ) -> None:
        self.bot = bot
        self.voice_cloning = voice_cloning
        self.presence = presence
        self.llm = llm
        self.intent_callback = intent_callback

        self._bound_text_channels: dict[int, discord.abc.Messageable] = {}
        self._speak_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._reply_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._training_sessions: dict[int, VoiceTrainingSession] = {}

    def get_voice_client(self, guild_id: int) -> UltronVoiceClient | None:
        guild = self.bot.get_guild(guild_id)
        if guild is None or guild.voice_client is None:
            return None
        vc = guild.voice_client
        return vc if isinstance(vc, UltronVoiceClient) else None

    def get_active_voice_channel_id(self, guild_id: int | None) -> int | None:
        if guild_id is None:
            return None
        vc = self.get_voice_client(guild_id)
        if vc and vc.is_connected() and vc.channel:
            return int(vc.channel.id)
        return None

    def has_active_voice_connections(self) -> bool:
        """Indica si Ultron está conectado actualmente a algún canal de voz."""
        return any(
            guild.voice_client is not None and guild.voice_client.is_connected()
            for guild in self.bot.guilds
        )

    def _get_active_training_session(self, guild_id: int) -> VoiceTrainingSession | None:
        sess = self._training_sessions.get(guild_id)
        if sess is None:
            return None
        if sess.state == "awaiting_consent" and (time.monotonic() - sess.created_at) >= 180.0:
            self._training_sessions.pop(guild_id, None)
            logger.info("Solicitud de consentimiento de voz expirada tras 180s en guild %s.", guild_id)
            return None
        return sess

    def get_pending_training_for_user(self, guild_id: int | None, user_id: int) -> VoiceTrainingSession | None:
        if guild_id is None:
            return None
        sess = self._get_active_training_session(guild_id)
        if sess and sess.target_user_id == user_id:
            return sess
        return None

    async def join_channel(
        self,
        voice_channel: discord.VoiceChannel | discord.StageChannel,
        bound_text_channel: discord.abc.Messageable | None = None,
    ) -> UltronVoiceClient:
        ensure_opus_loaded()
        guild = voice_channel.guild
        if bound_text_channel is not None:
            self._bound_text_channels[guild.id] = bound_text_channel

        vc = guild.voice_client
        if vc is not None and isinstance(vc, UltronVoiceClient) and vc.is_connected():
            if vc.channel.id != voice_channel.id:
                await vc.move_to(voice_channel)
            vc.start_listening(self._handle_utterance)
            return vc

        if vc is not None:
            try:
                await vc.disconnect(force=True)
            except Exception:
                pass

        new_vc = await voice_channel.connect(
            cls=UltronVoiceClient,
            timeout=25.0,
            reconnect=True,
            self_deaf=False,
            self_mute=False,
        )
        new_vc.start_listening(self._handle_utterance)
        return new_vc

    async def leave_guild(self, guild_id: int) -> bool:
        sess = self._training_sessions.pop(guild_id, None)
        if sess is not None:
            logger.info("Sesión de entrenamiento cancelada al salir de voz en guild %s.", guild_id)

        guild = self.bot.get_guild(guild_id)
        if guild is None or guild.voice_client is None:
            return False
        vc = guild.voice_client
        if vc.is_playing():
            vc.stop()
        await vc.disconnect(force=True)
        if not self.has_active_voice_connections():
            await self.voice_cloning.unload_whisper()
            await self.voice_cloning.unload_xtts()
        return True

    async def close_all(self) -> None:
        self._training_sessions.clear()
        for guild in list(self.bot.guilds):
            if guild.voice_client is not None:
                try:
                    await guild.voice_client.disconnect(force=True)
                except Exception:
                    pass

    async def speak(
        self,
        guild_id: int,
        text: str,
        *,
        force_default_voice: bool = False,
        text_channel: discord.abc.Messageable | None = None,
    ) -> str:
        """Sintetiza y reproduce voz en el canal conectado del servidor."""
        vc = self.get_voice_client(guild_id)
        if vc is None or not vc.is_connected():
            return "default"

        voice_profile: dict[str, Any] | None = None
        if not force_default_voice:
            active_uid = await asyncio.to_thread(database.get_active_voice_profile_user_id)
            if active_uid is not None:
                voice_profile = await asyncio.to_thread(database.get_voice_profile, active_uid)

        async with self._speak_locks[guild_id]:
            vc = self.get_voice_client(guild_id)
            if vc is None or not vc.is_connected():
                return "default"

            audio_path, voice_used = await self.voice_cloning.synthesize(text, voice_profile)
            done = asyncio.Event()
            loop = asyncio.get_running_loop()

            def _after_play(err: Exception | None) -> None:
                if err:
                    logger.warning("Error reproduciendo audio en voz: %s", err)
                try:
                    audio_path.unlink(missing_ok=True)
                except OSError:
                    pass
                loop.call_soon_threadsafe(done.set)

            try:
                if vc.is_playing():
                    vc.stop()
                source = discord.FFmpegPCMAudio(
                    str(audio_path),
                    executable=self.voice_cloning.ffmpeg_exe,
                )
                vc.play(source, after=_after_play)
                await done.wait()
            except Exception:
                try:
                    audio_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise

            if text_channel is not None:
                self._bound_text_channels[guild_id] = text_channel

            return voice_used

    async def _send_text(self, channel: discord.abc.Messageable | None, text: str) -> None:
        if channel is None:
            return
        try:
            await channel.send(text[:1950])
        except discord.HTTPException:
            pass

    async def request_voice_training(
        self,
        guild: discord.Guild,
        voice_channel: discord.VoiceChannel | discord.StageChannel | None,
        text_channel: discord.abc.Messageable | None,
        requester: discord.Member,
        target_member: discord.Member,
    ) -> str:
        """Inicia o solicita consentimiento para entrenar una nueva voz guiada en llamada."""
        if voice_channel is None:
            vc = self.get_voice_client(guild.id)
            voice_channel = vc.channel if (vc and vc.channel) else None
        if voice_channel is None:
            return "Para entrenar una voz, primero entra a un canal de voz y dime que me conecte."

        if text_channel is None:
            text_channel = self._bound_text_channels.get(guild.id)

        await self.join_channel(voice_channel, bound_text_channel=text_channel)

        if target_member.id not in [m.id for m in voice_channel.members]:
            return (
                f"Ya estoy en **{voice_channel.name}**, pero **{target_member.display_name}** "
                "tiene que entrar también a esta llamada para que pueda escuchar y estudiar su voz."
            )

        existing = self._get_active_training_session(guild.id)
        if existing is not None:
            return (
                f"Ya hay un entrenamiento de voz activo para **{existing.target_display_name}**. "
                "Termina o di `cancelar` primero."
            )

        sess = VoiceTrainingSession(
            guild_id=guild.id,
            voice_channel_id=voice_channel.id,
            text_channel=text_channel,
            requester_id=requester.id,
            target_user_id=target_member.id,
            target_display_name=target_member.display_name,
        )
        self._training_sessions[guild.id] = sess

        if requester.id == target_member.id:
            await self._begin_guided_recording(sess)
            return (
                f"Perfecto **{target_member.display_name}**, vamos a entrenar tu voz en **{voice_channel.name}**. "
                "Te iré diciendo 5 frases cortas para que las leas."
            )

        ask_msg = (
            f"{target_member.display_name}, pidieron que estudie y replique tu voz. "
            "Si estás de acuerdo, di en voz o escribe: sí confirmo."
        )
        await self.speak(guild.id, ask_msg, force_default_voice=True, text_channel=text_channel)
        return (
            f"{target_member.mention}, pidieron entrenar tu voz con Ultron. "
            "Para confirmar tu consentimiento, di **\"sí confirmo\"** en el canal de voz o responde **\"sí\"** aquí "
            "(o di **\"no\"** para cancelar)."
        )

    async def confirm_voice_training(self, guild: discord.Guild, member: discord.Member) -> str:
        sess = self._get_active_training_session(guild.id)
        if sess is None:
            return "No hay ningún entrenamiento de voz pendiente ahora mismo."
        if sess.target_user_id != member.id:
            return f"Solo **{sess.target_display_name}** puede confirmar este entrenamiento."
        if sess.state == "recording":
            return "Ya estamos grabando tu entrenamiento de voz."
        await self._begin_guided_recording(sess)
        return f"¡Listo **{member.display_name}**! Empezamos en el canal de voz."

    async def cancel_voice_training(
        self,
        guild_id: int,
        requester_id: int | None = None,
        is_admin: bool = False,
        notify: bool = True,
    ) -> str:
        sess = self._get_active_training_session(guild_id)
        if sess is None:
            return "No había ningún entrenamiento de voz en curso."
        if (
            requester_id is not None
            and not is_admin
            and requester_id not in (sess.target_user_id, sess.requester_id)
        ):
            return f"Solo **{sess.target_display_name}** o quien inició el entrenamiento puede cancelarlo."
        self._training_sessions.pop(guild_id, None)
        msg = f"Entrenamiento de voz de **{sess.target_display_name}** cancelado."
        if notify:
            await self.speak(guild_id, "Entrenamiento de voz cancelado.", force_default_voice=True)
        return msg

    async def _begin_guided_recording(self, sess: VoiceTrainingSession) -> None:
        sess.state = "recording"
        sess.step_index = 0
        await self._prompt_next_training_phrase(sess, is_retry=False)

    async def _prompt_next_training_phrase(self, sess: VoiceTrainingSession, is_retry: bool) -> None:
        total = len(VOICE_TRAINING_PROMPTS)
        phrase = VOICE_TRAINING_PROMPTS[sess.step_index]
        prefix = "Esa quedó muy cortita o con poco audio, repítela porfa." if is_retry else f"Frase {sess.step_index + 1} de {total}."
        spoken = f"{prefix} Di en voz alta: {phrase}"
        chat_msg = (
            f"🎙️ **Entrenamiento de voz de {sess.target_display_name} — Frase {sess.step_index + 1}/{total}:**\n"
            f"> {phrase}\n"
            "*(Léela con naturalidad en la llamada; di `cancelar` si quieres parar.)*"
        )
        await self._send_text(sess.text_channel, chat_msg)
        await self.speak(sess.guild_id, spoken, force_default_voice=True)
        vc = self.get_voice_client(sess.guild_id)
        if vc is not None:
            vc.clear_user_buffer(sess.target_user_id)
        sess.prompt_ready_at = time.monotonic() + 0.35

    async def _process_training_utterance(
        self,
        sess: VoiceTrainingSession,
        pcm_bytes: bytes,
    ) -> None:
        if sess.lock.locked():
            return
        async with sess.lock:
            if self._training_sessions.get(sess.guild_id) is not sess or sess.state != "recording":
                return

            transcript, _ = await self.voice_cloning.transcribe_pcm_48k_stereo(pcm_bytes)
            if transcript and "cancelar" in intent_router.normalize_text(transcript):
                self._training_sessions.pop(sess.guild_id, None)
                await self._send_text(sess.text_channel, f"Entrenamiento de voz de **{sess.target_display_name}** cancelado.")
                await self.speak(sess.guild_id, "Entrenamiento cancelado.", force_default_voice=True)
                return

            wav_path, clean_dur = await self.voice_cloning.save_training_sample_wav(
                sess.target_user_id,
                sess.step_index + 1,
                pcm_bytes,
            )
            if wav_path is None:
                await self._prompt_next_training_phrase(sess, is_retry=True)
                return

            sess.sample_paths.append(str(wav_path))
            sess.sample_transcripts.append(transcript or VOICE_TRAINING_PROMPTS[sess.step_index])
            sess.total_audio_seconds += clean_dur
            sess.step_index += 1

            if sess.step_index < len(VOICE_TRAINING_PROMPTS):
                await self._prompt_next_training_phrase(sess, is_retry=False)
                return

            # Entrenamiento completado (5 muestras)
            self._training_sessions.pop(sess.guild_id, None)
            await asyncio.to_thread(
                database.upsert_voice_profile,
                sess.target_user_id,
                sess.guild_id,
                sess.target_display_name,
                sess.sample_paths,
                sess.sample_transcripts,
                sess.total_audio_seconds,
                True,
                "ready",
            )
            await asyncio.to_thread(database.set_active_voice_profile_user_id, sess.target_user_id)

            done_text = (
                f"✅ Listo, ya estudié **{len(sess.sample_paths)} muestras** "
                f"({sess.total_audio_seconds:.1f} s útiles) de la voz de **{sess.target_display_name}** "
                "y la guardé en PostgreSQL. Desde ahora hablo con esa voz!"
            )
            await self._send_text(sess.text_channel, done_text)
            demo_spoken = (
                f"Listo, ya aprendí la voz de {sess.target_display_name}. "
                "A partir de ahora puedo hablar así en el servidor."
            )
            await self.speak(sess.guild_id, demo_spoken, force_default_voice=False)

    async def _handle_utterance(
        self,
        guild_id: int,
        channel_id: int,
        user_id: int,
        pcm_bytes: bytes,
        duration_sec: float,
    ) -> None:
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return
        member = guild.get_member(user_id)
        if member is None or member.bot:
            return

        await asyncio.to_thread(
            database.upsert_user, member.id, member.name, member.display_name
        )
        await self.presence.record_user_spoke(
            guild_id=guild_id,
            channel_id=channel_id,
            user_id=member.id,
            display_name=member.display_name,
            duration_seconds=duration_sec,
        )

        sess = self._training_sessions.get(guild_id)
        if sess is not None and sess.target_user_id == member.id:
            if sess.state == "recording":
                if time.monotonic() >= sess.prompt_ready_at:
                    await self._process_training_utterance(sess, pcm_bytes)
                return

        transcript, _ = await self.voice_cloning.transcribe_pcm_48k_stereo(pcm_bytes)
        vc = self.get_voice_client(guild_id)
        channel_name = vc.channel.name if (vc and vc.channel) else str(channel_id)
        dave_v = vc._connection.dave_protocol_version if (vc and vc._connection) else 0
        if not transcript:
            logger.info(
                "[Voz #%s] %s habló (%.2fs, dave_v=%s) -> sin texto reconocible.",
                channel_name,
                member.display_name,
                duration_sec,
                dave_v,
            )
            return

        logger.info(
            "[Voz #%s] %s (%.2fs, dave_v=%s): %r",
            channel_name,
            member.display_name,
            duration_sec,
            dave_v,
            transcript,
        )
        bound_text = self._bound_text_channels.get(guild_id)

        if sess is not None and sess.target_user_id == member.id and sess.state == "awaiting_consent":
            pend_intent = intent_router.detect_natural_intent(
                transcript, pending_voice_training_for_speaker=True
            )
            if pend_intent and pend_intent["intent"] in ("voice_train_confirm", "voice_train_cancel"):
                if self.intent_callback is not None:
                    await self.intent_callback(guild, member, bound_text, pend_intent)
                return

        await asyncio.to_thread(
            database.save_voice_transcript,
            guild_id,
            channel_id,
            channel_name,
            member.id,
            member.display_name,
            "user",
            transcript,
            duration_sec,
            None,
        )
        await asyncio.to_thread(
            database.save_message,
            guild_id,
            channel_id,
            member.id,
            member.display_name,
            "user",
            transcript,
            None,
            parent_channel_id=None,
            is_thread=False,
        )

        norm_tr = intent_router.normalize_text(transcript)
        addressed = bool(
            intent_router._LEADING_VOCATIVE_RE.search(transcript)
            or _VOICE_WAKE_RE.search(norm_tr)
        )

        if addressed and self.intent_callback is not None:
            intent_data = intent_router.detect_natural_intent(transcript)
            if intent_data is not None:
                handled = await self.intent_callback(guild, member, bound_text, intent_data)
                if handled:
                    return

        reply_mode = await asyncio.to_thread(database.get_voice_reply_mode)
        if reply_mode == "listen":
            return

        humans_in_call = [
            m for m in (vc.channel.members if vc and vc.channel else []) if not m.bot
        ]
        should_reply = (
            reply_mode == "always"
            or addressed
            or (reply_mode == "wake" and len(humans_in_call) == 1)
        )
        if not should_reply:
            return

        if self._reply_locks[guild_id].locked():
            return

        async with self._reply_locks[guild_id]:
            allowed_ids: list[int] | None = None
            if guild is not None:
                call_humans = [h for h in (humans_in_call or [member]) if isinstance(h, discord.Member)]
                if call_humans:
                    common_ids: set[int] | None = None
                    visible_channels = (
                        list(getattr(guild, "text_channels", []) or [])
                        + list(getattr(guild, "threads", []) or [])
                        + list(getattr(guild, "voice_channels", []) or [])
                        + list(getattr(guild, "stage_channels", []) or [])
                    )
                    for h in call_humans:
                        h_ids: set[int] = set()
                        for ch in visible_channels:
                            try:
                                perms = ch.permissions_for(h)
                                if getattr(perms, "view_channel", False) and getattr(
                                    perms, "read_message_history", True
                                ):
                                    h_ids.add(ch.id)
                            except Exception:
                                continue
                        common_ids = h_ids if common_ids is None else (common_ids & h_ids)
                    if common_ids is not None:
                        common_ids.add(channel_id)
                        allowed_ids = sorted(common_ids)

            live_ctx = await self.presence.build_live_context_for_llm(
                guild=guild,
                participant_ids=[m.id for m in humans_in_call],
                active_voice_channel_id=channel_id,
                allowed_channel_ids=set(allowed_ids) if allowed_ids is not None else None,
            )
            bot_uid = self.bot.user.id if self.bot.user else None
            reply_text = await self.llm.generate_reply(
                channel_id=channel_id,
                current_user_id=member.id,
                extra_user_ids=None,
                bot_user_id=bot_uid,
                guild_id=guild_id,
                live_server_context=live_ctx,
                voice_mode=True,
                allowed_channel_ids=allowed_ids,
            )
            used_voice = await self.speak(guild_id, reply_text)
            logger.info(
                "[Voz #%s] Ultron respondió (%s): %s",
                channel_name,
                used_voice,
                reply_text,
            )
            await asyncio.to_thread(
                database.save_voice_transcript,
                guild_id,
                channel_id,
                channel_name,
                bot_uid,
                self.bot.user.display_name if self.bot.user else "Ultron",
                "assistant",
                reply_text,
                0.0,
                used_voice,
            )
            if bot_uid:
                await asyncio.to_thread(
                    database.save_message,
                    guild_id,
                    channel_id,
                    bot_uid,
                    self.bot.user.display_name if self.bot.user else "Ultron",
                    "assistant",
                    reply_text,
                    None,
                    parent_channel_id=None,
                    is_thread=False,
                )
