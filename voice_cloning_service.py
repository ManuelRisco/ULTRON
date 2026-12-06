import asyncio
import gc
import logging
import os
import re
import shutil
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import edge_tts
import imageio_ffmpeg
import numpy as np
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

_SPEECH_META_PREFIX_RE = re.compile(
    r"^(?:\s*(?:"
    r"\[\s*(?:en\s+voz(?:\s*\([^)]*\))?|ultron|voz(?:\s+de\s+[^\]]+)?)\s*\]\s*:?\s*"
    r"|\[\s*imagen\s+generada\s*:[^\]]*\]\s*"
    r"|\[?ultron\]?\s*:\s*"
    r"))+",
    re.IGNORECASE,
)
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_CUSTOM_EMOJI_RE = re.compile(r"<a?:([a-zA-Z0-9_]+):\d+>")
_CODE_BLOCK_RE = re.compile(r"```.*?```", re.DOTALL)
_MARKDOWN_RE = re.compile(r"[*_`~|>]")

_HALLUCINATION_EXACT = {
    "subtitulos realizados por la comunidad de amara.org",
    "subtitulos por la comunidad de amara.org",
    "gracias por ver el video",
    "gracias por ver",
    "suscribete",
    "amara.org",
    "you",
    "thank you",
    "thanks for watching",
}


def resolve_ffmpeg_executable() -> str:
    """Devuelve la ruta de ffmpeg (PATH del sistema o binario incluido de imageio-ffmpeg)."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    return imageio_ffmpeg.get_ffmpeg_exe()


def clean_text_for_speech(text: str) -> str:
    """Limpia prefijos de metadatos, acotaciones, URLs, bloques de código y markdown antes de sintetizar voz."""
    txt = _SPEECH_META_PREFIX_RE.sub("", text or "")
    txt = _CODE_BLOCK_RE.sub(" ", txt)
    txt = re.sub(r"(?m)^\s*\*[^*\n]{2,80}\*\s*$", " ", txt)
    txt = _URL_RE.sub(" ", txt)
    txt = _CUSTOM_EMOJI_RE.sub(r"\1", txt)
    txt = _MARKDOWN_RE.sub("", txt)
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt


def split_for_xtts(text: str, max_chars: int = 210) -> list[str]:
    """Divide textos largos en oraciones manejables para XTTS-v2 en español."""
    cleaned = clean_text_for_speech(text)
    if not cleaned:
        return []
    if len(cleaned) <= max_chars:
        return [cleaned]

    parts = re.split(r"(?<=[.!?])\s+", cleaned)
    chunks: list[str] = []
    current = ""
    for part in parts:
        p = part.strip()
        if not p:
            continue
        if len(p) > max_chars:
            subparts = [sp.strip() for sp in re.split(r"(?<=[,;:])\s+", p) if sp.strip()]
        else:
            subparts = [p]
        for sub in subparts:
            if len(sub) > max_chars:
                words = sub.split()
                buf = ""
                for w in words:
                    cand = f"{buf} {w}".strip()
                    if len(cand) > max_chars and buf:
                        chunks.append(buf)
                        buf = w
                    else:
                        buf = cand
                if buf:
                    if current:
                        chunks.append(current)
                        current = ""
                    chunks.append(buf)
                continue
            cand = f"{current} {sub}".strip()
            if len(cand) > max_chars and current:
                chunks.append(current)
                current = sub
            else:
                current = cand
    if current:
        chunks.append(current)
    return chunks


def _fold_simple(text: str) -> str:
    import unicodedata

    nfkd = unicodedata.normalize("NFKD", (text or "").lower())
    return re.sub(r"[^a-z0-9.\s]", "", "".join(c for c in nfkd if not unicodedata.combining(c))).strip()


class VoiceCloningService:
    """Gestiona Whisper STT local, Edge-TTS por defecto y clonación de voz con XTTS-v2."""

    def __init__(
        self,
        base_dir: Path | None = None,
        default_voice: str | None = None,
        whisper_model_name: str | None = None,
        whisper_device: str | None = None,
        xtts_idle_seconds: int | None = None,
    ) -> None:
        root = base_dir or Path(__file__).resolve().parent
        self.voices_dir = root / "voices"
        self.tmp_audio_dir = root / "tmp_audio"
        self.voices_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_audio_dir.mkdir(parents=True, exist_ok=True)

        self.default_voice = default_voice or os.getenv("ULTRON_TTS_VOICE", "es-MX-JorgeNeural")
        self.whisper_model_name = whisper_model_name or os.getenv("WHISPER_MODEL", "small")
        self.whisper_device = whisper_device or os.getenv("WHISPER_DEVICE", "cpu")
        self.xtts_idle_seconds = (
            xtts_idle_seconds
            if xtts_idle_seconds is not None
            else int(os.getenv("XTTS_IDLE_UNLOAD_SECONDS", "180"))
        )
        self.whisper_idle_seconds = int(os.getenv("WHISPER_IDLE_UNLOAD_SECONDS", "240"))
        self.ffmpeg_exe = resolve_ffmpeg_executable()

        self._whisper = None
        self._whisper_lock = asyncio.Lock()
        self._last_whisper_used = 0.0
        self._xtts = None
        self._xtts_device = "cpu"
        self._xtts_lock = asyncio.Lock()
        self._last_xtts_used = 0.0

    def _ensure_whisper_sync(self):
        if self._whisper is not None:
            return self._whisper
        from faster_whisper import WhisperModel

        logger.info(
            "Cargando faster-whisper (%s en %s)...",
            self.whisper_model_name,
            self.whisper_device,
        )
        compute_type = "int8" if self.whisper_device == "cpu" else "float16"
        kwargs: dict[str, Any] = {"device": self.whisper_device, "compute_type": compute_type}
        if self.whisper_device == "cpu":
            kwargs["cpu_threads"] = 6
        self._whisper = WhisperModel(self.whisper_model_name, **kwargs)
        return self._whisper

    @staticmethod
    def _pcm_48k_stereo_to_mono_f32(pcm_bytes: bytes) -> tuple[np.ndarray, float]:
        if not pcm_bytes:
            return np.zeros(0, dtype=np.float32), 0.0
        aligned = len(pcm_bytes) - (len(pcm_bytes) % 4)
        if aligned <= 0:
            return np.zeros(0, dtype=np.float32), 0.0
        arr = np.frombuffer(pcm_bytes[:aligned], dtype=np.int16).astype(np.float32) / 32768.0
        stereo = arr.reshape(-1, 2)
        mono = stereo.mean(axis=1)
        duration = float(len(mono)) / 48000.0
        return mono, duration

    @staticmethod
    def _prepare_16k_audio_sync(pcm_bytes: bytes) -> tuple[np.ndarray | None, float]:
        mono, duration = VoiceCloningService._pcm_48k_stereo_to_mono_f32(pcm_bytes)
        if duration < 0.35:
            return None, duration

        rms = float(np.sqrt(np.mean(np.square(mono))))
        if rms < 0.0035:
            return None, duration

        from scipy.signal import resample_poly

        audio_16k = resample_poly(mono, 1, 3).astype(np.float32)
        peak = float(np.max(np.abs(audio_16k))) if audio_16k.size else 0.0
        if 0.003 < peak < 0.55:
            gain = min(0.65 / peak, 8.0)
            audio_16k = np.clip(audio_16k * gain, -0.99, 0.99)

        pad_sil = np.zeros(4000, dtype=np.float32)
        return np.concatenate([pad_sil, audio_16k, pad_sil]), duration

    async def transcribe_pcm_48k_stereo(self, pcm_bytes: bytes) -> tuple[str, float]:
        """Transcribe audio PCM 48kHz estéreo recibido de Discord usando faster-whisper."""
        padded_16k, duration = await asyncio.to_thread(self._prepare_16k_audio_sync, pcm_bytes)
        if padded_16k is None:
            return "", duration

        async with self._whisper_lock:
            def _run_stt() -> str:
                model = self._ensure_whisper_sync()
                segments, _ = model.transcribe(
                    padded_16k,
                    language="es",
                    beam_size=2,
                    vad_filter=False,
                    condition_on_previous_text=False,
                    initial_prompt="Ultron, conversación en español en Discord.",
                )
                texts = [seg.text.strip() for seg in segments if seg.text and seg.text.strip()]
                return re.sub(r"\s+", " ", " ".join(texts)).strip()

            transcript = await asyncio.to_thread(_run_stt)
            self._last_whisper_used = time.monotonic()

        if not transcript:
            return "", duration

        folded = _fold_simple(transcript)
        if not folded or folded in _HALLUCINATION_EXACT:
            return "", duration
        return transcript, duration

    @staticmethod
    def _save_training_sample_sync(
        pcm_bytes: bytes,
        user_dir: Path,
        sample_index: int,
    ) -> tuple[Path | None, float]:
        mono, raw_duration = VoiceCloningService._pcm_48k_stereo_to_mono_f32(pcm_bytes)
        if raw_duration < 1.2:
            return None, raw_duration

        from scipy.signal import resample_poly
        import soundfile as sf

        audio_24k = resample_poly(mono, 1, 2).astype(np.float32)
        energy = np.abs(audio_24k)
        active_idx = np.where(energy > 0.012)[0]
        if active_idx.size == 0:
            return None, 0.0

        pad = int(0.12 * 24000)
        start = max(0, int(active_idx[0]) - pad)
        end = min(len(audio_24k), int(active_idx[-1]) + pad)
        trimmed = audio_24k[start:end]
        clean_duration = float(len(trimmed)) / 24000.0
        if clean_duration < 1.8:
            return None, clean_duration

        peak = float(np.max(np.abs(trimmed)))
        if peak < 0.015:
            return None, clean_duration
        normalized = np.clip((trimmed / peak) * 0.90, -0.99, 0.99)

        user_dir.mkdir(parents=True, exist_ok=True)
        out_path = user_dir / f"sample_{int(sample_index)}_{uuid.uuid4().hex[:6]}.wav"
        sf.write(str(out_path), normalized, 24000, "PCM_16")
        return out_path, clean_duration

    async def save_training_sample_wav(
        self,
        user_id: int,
        sample_index: int,
        pcm_bytes: bytes,
    ) -> tuple[Path | None, float]:
        """Limpia silencios, normaliza y guarda una muestra WAV 24kHz para XTTS-v2."""
        user_dir = self.voices_dir / str(int(user_id))
        return await asyncio.to_thread(
            self._save_training_sample_sync, pcm_bytes, user_dir, sample_index
        )

    async def synthesize_default_tts(self, text: str) -> Path:
        """Sintetiza voz rápida por defecto en español usando Edge-TTS."""
        clean = clean_text_for_speech(text) or "Hola."
        out_path = self.tmp_audio_dir / f"tts_{uuid.uuid4().hex}.mp3"
        comm = edge_tts.Communicate(clean[:1000], self.default_voice)
        await comm.save(str(out_path))
        return out_path

    def _ensure_xtts_loaded_sync(self):
        if self._xtts is not None:
            return self._xtts

        import soundfile as sf
        import torch
        import torchaudio

        if not getattr(torchaudio, "_ultron_sf_patched", False):
            orig_load = torchaudio.load

            def _soundfile_load(uri, *args, **kwargs):
                try:
                    data, sr = sf.read(str(uri), dtype="float32", always_2d=True)
                    return torch.from_numpy(data.T.copy()), int(sr)
                except Exception:
                    return orig_load(uri, *args, **kwargs)

            torchaudio.load = _soundfile_load
            torchaudio._ultron_sf_patched = True

        from TTS.tts.layers.xtts.gpt_inference import GPT2InferenceModel

        if not getattr(GPT2InferenceModel, "_ultron_cache_patched", False):
            orig_gpt_forward = GPT2InferenceModel.forward

            def _compat_gpt_forward(self_gpt, *args, past_key_values=None, **kwargs):
                cache = kwargs.pop("cache", None)
                if past_key_values is None and cache is not None:
                    past_key_values = cache
                return orig_gpt_forward(
                    self_gpt, *args, past_key_values=past_key_values, **kwargs
                )

            GPT2InferenceModel.forward = _compat_gpt_forward
            GPT2InferenceModel._ultron_cache_patched = True

        os.environ["COQUI_TOS_AGREED"] = "1"
        from TTS.api import TTS

        device = "cpu"
        if torch.cuda.is_available():
            try:
                free_bytes, _ = torch.cuda.mem_get_info()
                free_gb = free_bytes / (1024**3)
                if free_gb >= 2.8:
                    device = "cuda"
                else:
                    logger.info(
                        "VRAM libre (%.2f GB) insuficiente para XTTS junto a Ollama; cargando XTTS en CPU.",
                        free_gb,
                    )
            except Exception:
                device = "cpu"

        logger.info("Cargando modelo XTTS-v2 para clonación de voz en %s...", device)
        model = TTS("tts_models/multilingual/multi-dataset/xtts_v2", progress_bar=False)
        model = model.to(device)
        self._xtts = model
        self._xtts_device = device
        return self._xtts

    async def synthesize_cloned_tts(
        self,
        text: str,
        sample_paths: list[str],
    ) -> Path:
        """Genera audio en español imitando la voz de las muestras WAV indicadas."""
        import soundfile as sf

        valid_samples = [p for p in sample_paths if p and Path(p).is_file()]
        if not valid_samples:
            raise FileNotFoundError("No hay muestras WAV válidas para clonar esa voz.")

        chunks = split_for_xtts(text, max_chars=210)
        if not chunks:
            chunks = ["Hola."]

        out_path = self.tmp_audio_dir / f"clone_{uuid.uuid4().hex}.wav"

        async with self._xtts_lock:
            def _synth() -> None:
                tts = self._ensure_xtts_loaded_sync()
                sr = int(getattr(tts.synthesizer, "output_sample_rate", 24000) or 24000)
                pause = np.zeros(int(sr * 0.10), dtype=np.float32)
                pieces: list[np.ndarray] = []
                for idx, chunk in enumerate(chunks):
                    wav = tts.tts(
                        text=chunk,
                        speaker_wav=valid_samples,
                        language="es",
                        split_sentences=False,
                    )
                    arr = np.asarray(wav, dtype=np.float32).reshape(-1)
                    if arr.size > 0:
                        pieces.append(arr)
                        if idx < len(chunks) - 1:
                            pieces.append(pause)
                full_wav = np.concatenate(pieces) if pieces else np.zeros(int(sr * 0.2), dtype=np.float32)
                sf.write(str(out_path), full_wav, sr, subtype="PCM_16")

            await asyncio.to_thread(_synth)
            self._last_xtts_used = time.monotonic()

        return out_path

    async def synthesize(
        self,
        text: str,
        voice_profile: dict[str, Any] | None = None,
    ) -> tuple[Path, str]:
        """Sintetiza audio usando la voz clonada activa o Edge-TTS por defecto."""
        if voice_profile and voice_profile.get("sample_paths"):
            try:
                path = await self.synthesize_cloned_tts(
                    text, list(voice_profile["sample_paths"])
                )
                return path, str(voice_profile.get("display_name") or "Clonada")
            except Exception as exc:
                logger.warning("Fallo XTTS-v2 (%s); usando Edge-TTS como respaldo.", exc)

        path = await self.synthesize_default_tts(text)
        return path, "default"

    async def unload_xtts_if_idle(self) -> None:
        """Libera XTTS-v2 de RAM/VRAM tras inactividad prolongada."""
        if self._xtts is None or self._xtts_lock.locked():
            return
        if self._last_xtts_used and (time.monotonic() - self._last_xtts_used) >= self.xtts_idle_seconds:
            await self.unload_xtts()

    @staticmethod
    def _gc_and_empty_cache_sync() -> None:
        gc.collect()
        if "torch" in sys.modules:
            torch_mod = sys.modules["torch"]
            if torch_mod.cuda.is_available():
                torch_mod.cuda.empty_cache()

    async def unload_xtts(self) -> None:
        """Descarga explícitamente XTTS-v2 de memoria."""
        async with self._xtts_lock:
            if self._xtts is not None:
                self._xtts = None
                self._last_xtts_used = 0.0
                await asyncio.to_thread(self._gc_and_empty_cache_sync)
                logger.info("Modelo XTTS-v2 descargado de RAM/VRAM.")

    async def unload_whisper_if_idle(self) -> None:
        """Libera faster-whisper de RAM tras inactividad sin voz."""
        if self._whisper is None or self._whisper_lock.locked():
            return
        if (
            self._last_whisper_used
            and (time.monotonic() - self._last_whisper_used) >= self.whisper_idle_seconds
        ):
            await self.unload_whisper()

    async def unload_whisper(self) -> None:
        """Descarga explícitamente faster-whisper de memoria RAM."""
        async with self._whisper_lock:
            if self._whisper is not None:
                self._whisper = None
                self._last_whisper_used = 0.0
                await asyncio.to_thread(self._gc_and_empty_cache_sync)
                logger.info("Modelo faster-whisper descargado de RAM.")

    def cleanup_orphan_tmp_audio(self, max_age_seconds: int = 3600) -> int:
        """Elimina archivos temporales huérfanos en tmp_audio/ tras reinicios abruptos."""
        if not self.tmp_audio_dir.exists():
            return 0
        now = time.time()
        removed = 0
        for item in self.tmp_audio_dir.iterdir():
            if not item.is_file():
                continue
            try:
                if (now - item.stat().st_mtime) >= max_age_seconds:
                    item.unlink(missing_ok=True)
                    removed += 1
            except OSError:
                pass
        return removed

    def delete_user_voice_files(self, user_id: int) -> None:
        """Borra las muestras locales WAV del usuario indicado."""
        user_dir = self.voices_dir / str(int(user_id))
        if user_dir.exists() and user_dir.is_dir():
            shutil.rmtree(user_dir, ignore_errors=True)
