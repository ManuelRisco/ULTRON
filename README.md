# ULTRON AI — Discord Bot Local con Memoria Evolutiva, Voz en Vivo y Clonación de Voces

**ULTRON AI** es un bot inteligente y autónomo para Discord que corre **100 % en local** sobre Windows/Python, combinando modelos LLM y de visión vía **Ollama**, generación de imágenes con **SDXL-Turbo** en GPU NVIDIA CUDA, memoria histórica profunda e incremental en **PostgreSQL**, búsqueda web en tiempo real y presencia completa en **canales de voz** (escucha cifrada **DAVE E2EE**, transcripción local con **Faster-Whisper**, síntesis **Edge-TTS** y clonación guiada de voces del servidor con **XTTS-v2**).

Todo el bot está diseñado para sentirse como **un miembro vivo más del servidor** y controlarse mediante **lenguaje natural en español sin necesidad de usar `!` ni `@`**.

---

## Contexto y Visión del Proyecto

El objetivo de Ultron es ir mucho más allá de un bot tradicional de comandos:

1. **Memoria persistente e incremental (*append-only*)**: recuerda conversaciones, hechos personales, chistes internos y el lore de cada canal. Cuando aprende el historial del servidor, guarda checkpoints por canal para retomar siempre desde donde se quedó; lo que se borre en Discord **nunca** se elimina de su base de datos, y los mensajes nuevos se estudian incrementalmente sin re-procesar todo desde cero.
2. **Personalidad viva y evolutiva**: no tiene un carácter estático; reflexiona periódicamente sobre lo que ocurre en el servidor, guarda pensamientos propios y adapta gradualmente su `system_prompt`, ánimo y jerga en `bot_config`.
3. **Interacción multimodal y en vivo**: lee y comenta imágenes enviadas o respondidas, genera imágenes en local en tu GPU, consulta internet cuando necesita información actual y participa activamente o en silencio según se le pida.
4. **Presencia real en llamadas de voz y seguimiento de actividad**: entra a canales de voz, habla y escucha en tiempo real, distingue quién habla y quién permanece callado/muteado, registra transmisiones y actividad de juegos de los miembros en PostgreSQL, y cuenta con un modo consensual y guiado dentro de llamada para aprender y replicar la voz de miembros del servidor.

---

## Características Principales

### 1. Chat Natural, Autonomía y Silencio
- **Activación natural sin `!` ni `@`**: basta decir `ultron ...` (o variaciones como `ultrón`, `ultroncito`, `ultro`).
- **Modos por canal**:
  - `always`: responde a todo.
  - `spontaneous` (modo *metiche*): escucha todo e interviene de forma espontánea con probabilidad y cooldown configurables, además de revivir el chat tras minutos de silencio dentro de un horario permitido.
  - `listen`: solo escucha y memoriza sin hablar.
  - `off`: responde solo cuando lo mencionan o responden directamente.
- **Silencio instantáneo en lenguaje natural**: frases como `"no hables"` o `"solo lee"` cambian el canal a `listen` reaccionando con `🤐` sin enviar texto; `"ultron ya puedes hablar"` lo vuelve a activar.

### 2. Memoria Histórica Profunda (RAG Híbrido) y Entrenamiento Colaborativo
- **Segmentación en episodios + embeddings**: agrupa el historial en bloques conversacionales, extrae resúmenes, `user_facts` y `server_lore` mediante Ollama y los indexa con `bge-m3` + PostgreSQL Full-Text Search en español.
- **Checkpoints incrementales y control seguro**: guarda `last_fetched_discord_message_id` y `last_consolidated_message_id` en `channel_profiles`; el aprendizaje en segundo plano corre en tandas acotadas (`max_blocks=3`) y cede paso automáticamente al aprendizaje manual.
- **Entrenamiento por toda la comunidad**: cualquier usuario puede enseñarle cómo responder (`"ultron cuando te digan ... responde ..."`, `!ensena`, `!corregir`), consultar perfiles generados de miembros (`user_profiles`) y exportar conversaciones a ChatML `.jsonl` para fine-tuning.

### 3. Visión Local, Generación de Imágenes e Internet en Tiempo Real
- **Visión (`vision_service.py`)**: analiza imágenes adjuntas o respondidas usando `huihui_ai/qwen2.5-vl-abliterated:7b`.
- **Generación de imágenes (`image_gen_service.py`)**: genera imágenes localmente en GPU CUDA con `stabilityai/sdxl-turbo` (fp16) pidiéndoselo de forma natural (`"ultron dibuja un gato cyberpunk"`), descargando temporalmente modelos de Ollama y liberando la pipeline de RAM/VRAM inmediatamente tras generar.
- **Internet (`web_service.py`)**: búsqueda web/noticias en español con `ddgs` y lectura segura de enlaces con `BeautifulSoup` (con protección SSRF).

### 4. Canales de Voz en Vivo (DAVE E2EE + Whisper STT + Edge-TTS + XTTS-v2)
- **Transporte RTP + DAVE E2EE (`voice_service.py`)**: descifra paquetes `aead_xchacha20_poly1305_rtpsize` y sesiones E2EE mediante `davey`, decodifica Opus por usuario y transcribe localmente con `faster-whisper` (`small`, CPU `int8`), guardando cada intervención en `voice_transcripts` y `messages`.
- **Modos en llamada**: `wake` (responde si dicen `"ultron"` o si hay 1 persona en llamada), `always` (responde a todo) y `listen` (solo transcribe en BD).
- **Clonación guiada y consensual de voz (`voice_cloning_service.py`)**:
  - Solo se entrena cuando el propio usuario lo pide (`"ultron entrena mi voz"`) o confirma explícitamente (`"sí confirmo"` cuando alguien pide `"ultron entrena la voz de @persona"`).
  - Dentro de la llamada, Ultron guía al usuario dictándole **5 frases variadas** en español, valida duración y recorta silencios (`24 kHz` WAV en `voices/<user_id>/`), guarda el perfil en `voice_profiles` y habla imitando esa voz con `XTTS-v2`.
  - Cualquiera puede volver a la voz normal o eliminar su propia voz y sus muestras (`"ultron borra mi voz"`).

### 5. Monitoreo Automático de Presencia, Juegos y Transmisiones (`presence_service.py`)
- Registra automáticamente en PostgreSQL cambios de estado (`online`, `idle`, `dnd`, `offline`), sesiones de juegos/apps/Spotify con duración y días distintos jugados, y sesiones en canales de voz (conectados, muteados, ensordecidos, cámara, quién habló y quién está callado).
- **Nota sobre transmisiones (*Go Live*)**: por restricción oficial de la API de Discord, los bots no pueden recibir el stream de video ni ver la pantalla compartida. Ultron detecta y registra con exactitud quién está transmitiendo (`self_stream`) y qué juego/app usa; si deseas que vea algo de la pantalla, puedes enviar una captura en el chat de texto.

---

## Arquitectura del Proyecto

| Archivo / Ruta | Responsabilidad |
| :--- | :--- |
| [bot.py](bot.py) | Punto de entrada Discord, eventos (`on_message`, `on_presence_update`, `on_voice_state_update`), loops proactivos/evolutivos, enrutador natural y comandos `!` de respaldo |
| [intent_router.py](intent_router.py) | Detector de intenciones en español sin `!` ni `@` (voz, clonación, juegos/estados, memoria y administración) |
| [llm_service.py](llm_service.py) | Orquestación de prompts a Ollama integrando personalidad evolutiva, RAG, datos en vivo de voz/juegos e internet |
| [memory_service.py](memory_service.py) | Ingesta incremental por canal, consolidación en episodios, embeddings `bge-m3` y búsqueda híbrida |
| [evolution_service.py](evolution_service.py) | Pensamientos autónomos, evolución gradual de `bot_config`, perfiles de usuarios y exportación ChatML |
| [presence_service.py](presence_service.py) | Seguimiento automático de estados, juegos/apps, frecuencia y actividad en canales de voz |
| [voice_service.py](voice_service.py) | `UltronVoiceClient` (descifrado RTP + DAVE + Opus), cola TTS y flujo guiado de entrenamiento de voz |
| [voice_cloning_service.py](voice_cloning_service.py) | `faster-whisper` STT local, síntesis `edge-tts` por defecto y clonación de voz `XTTS-v2` con gestión de memoria |
| [vision_service.py](vision_service.py) | Análisis local de imágenes adjuntas/respondidas vía Ollama (`qwen2.5-vl`) |
| [image_gen_service.py](image_gen_service.py) | Generación local de imágenes en GPU CUDA con `stabilityai/sdxl-turbo` |
| [web_service.py](web_service.py) | Búsqueda web en tiempo real (`ddgs`) y lectura de URLs (`BeautifulSoup`) |
| [database.py](database.py) | Pool PostgreSQL (`ThreadedConnectionPool`) y capa CRUD para las 18 tablas |
| [sql/schema.sql](sql/schema.sql) | Esquema SQL completo no destructivo, índices GIN/FTS en español y configuración inicial |
| [start.bat](start.bat) | Script de inicio en Windows (verifica Ollama, activa `.venv` y ejecuta `bot.py`) |

---

## Base de Datos PostgreSQL (18 Tablas)

- **Identidad, chat y configuración**: `users`, `messages`, `user_facts`, `bot_config`, `active_channels`
- **Memoria profunda RAG e ingesta**: `memory_episodes`, `server_lore`, `channel_profiles`, `ingestion_jobs`
- **Evolución y entrenamiento colaborativo**: `personality_history`, `ultron_thoughts`, `training_examples`, `user_profiles`
- **Presencia, juegos y voz en vivo**: `user_presence_log`, `user_activity_sessions`, `voice_sessions`, `voice_transcripts`, `voice_profiles`

---

## Requisitos e Instalación

### 1. Requisitos del Sistema
- **Python 3.14** (Windows 64-bit recomendado)
- **PostgreSQL** (`>= 16`, probado en PostgreSQL 19) con extensiones `unaccent` y `pg_trgm`
- **Ollama** activo en `http://localhost:11434`
- **GPU NVIDIA con CUDA** (probado en RTX 5060 Ti 16 GB VRAM con PyTorch `+cu130`)
- FFmpeg se resuelve desde `PATH` o automáticamente mediante `imageio-ffmpeg`.

### 2. Modelos de Ollama Recomendados
```bash
ollama pull huihui_ai/qwen2.5-abliterate:14b
ollama pull bge-m3
ollama pull huihui_ai/qwen2.5-vl-abliterated:7b
```
*(Los modelos `stabilityai/sdxl-turbo`, `faster-whisper` y `XTTS-v2` se descargan automáticamente en el primer uso).*

### 3. Configuración en Discord Developer Portal
1. Crea una aplicación y su **Bot** en Discord Developer Portal.
2. En **Bot → Privileged Gateway Intents**, activa los 3 intents:
   - **Presence Intent** *(necesario para detectar estados y juegos en tiempo real)*
   - **Server Members Intent**
   - **Message Content Intent**
3. Invita el bot al servidor con permisos para leer/enviar mensajes, leer historial, reaccionar, adjuntar archivos y conectar/hablar en canales de voz.

### 4. Entorno Python y Base de Datos
```powershell
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
```
1. Crea la base de datos en PostgreSQL (`discord_ai_bot`) y ejecuta [sql/schema.sql](sql/schema.sql).
2. Copia `.env.example` a `.env` y completa tus credenciales (`DISCORD_APP_ID`, `DISCORD_TOKEN` y `DB_*`):
   ```powershell
   Copy-Item .env.example .env
   ```
3. Inicia Ollama y ejecuta [start.bat](start.bat).

---

## Guía Rápida de Uso (Sin `!`)

Puedes hablarle directamente tanto en texto como dentro de una llamada de voz:

- **Voz y presencia en llamada**:
  - `"ultron entra al canal de voz"` / `"ultron metete a general"` / `"ultron sal de voz"`
  - `"ultron quién está en voz"` *(muestra conectados, silenciosos, muteados y quién transmite)*
  - `"ultron en voz solo escucha"` / `"ultron en voz responde siempre"` / `"ultron en voz responde cuando te llamen"`
- **Clonación guiada de voces**:
  - `"ultron entrena mi voz"` *(entra a llamada y te guía con 5 frases)*
  - `"ultron entrena la voz de @persona"` *(pide confirmación explícita `"sí confirmo"` a esa persona)*
  - `"ultron usa la voz de @persona"` / `"ultron usa tu voz normal"` / `"ultron qué voces tienes"` / `"ultron borra mi voz"`
- **Estados y actividad de juegos**:
  - `"ultron qué están jugando"` / `"ultron cada cuánto juega @persona"` / `"ultron ver estados"`
- **Imágenes, web, memoria y control**:
  - `"ultron dibuja un dragón neón"`
  - `"ultron busca últimas noticias de ..."` / envía o responde a una imagen con `"ultron qué ves aquí"`
  - `"ultron aprende este canal"` / `"ultron aprende el servidor"` / `"ultron deten el aprendizaje"`
  - `"ultron escucha todo el servidor"` / `"ultron resumen del canal"` / `"ultron recuerda que ..."`
  - `"no hables"` o `"solo lee"` → silencia con `🤐`; `"ultron ya puedes hablar"` → reactiva el habla

*(Los comandos clásicos con `!` como `!ayuda`, `!estado`, `!aprender_canal`, `!autonomo`, `!ensena`, `!evolucion`, etc., también siguen disponibles como respaldo opcional).*

---

## Gestión de Recursos y Privacidad

- **Control de RAM y VRAM**: `sdxl-turbo` se descarga de memoria tras cada imagen generada, `XTTS-v2` se descarga automáticamente tras inactividad configurable (`XTTS_IDLE_UNLOAD_SECONDS`), y Ollama se recicla periódicamente durante ingestas históricas extensas.
- **Consentimiento y seguridad**: `.env`, muestras de audio (`voices/`), audios temporales (`tmp_audio/`), imágenes generadas (`generated_images/`) y datasets (`training_data/`) están excluidos en [.gitignore](.gitignore). El entrenamiento de voz ajena exige confirmación explícita del usuario dueño de la voz y cualquiera puede eliminar su perfil cuando quiera.
