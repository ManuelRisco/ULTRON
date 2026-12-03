# ULTRON AI — Discord Bot Local con Memoria Evolutiva, Voz en Vivo y Clonación de Voces

**ULTRON AI** es un bot inteligente y autónomo para Discord que corre **100 % en local** sobre Windows/Python, combinando chat con LLM local vía **Ollama**, red de conocimientos e identidades en **PostgreSQL**, investigación web persistente en tiempo real y presencia completa en **canales de voz** (escucha cifrada **DAVE E2EE**, transcripción local con **Faster-Whisper**, síntesis **Edge-TTS** y clonación guiada de voces del servidor con **XTTS-v2**), además de módulos opcionales y desacoplados de visión (**qwen2.5-vl**) y generación de imágenes (**SDXL-Turbo** en GPU NVIDIA CUDA, deshabilitados por defecto en modo ligero).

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

### 1. Chat Natural, Seguimiento Inteligente, Autonomía y Silencio
- **Activación natural sin `!` ni `@`**: basta decir `ultron ...` (o variaciones como `ultrón`, `ultroncito`, `ultro`).
- **Seguimiento inteligente de conversación (`SMART_FOLLOWUP_ENABLED=true`)**: una vez que hablas con Ultron, mantiene una ventana activa (`SMART_FOLLOWUP_WINDOW_SECONDS=180`) y usa un clasificador contextual rápido junto con filtros de destinatario para detectar si sigues hablando con él o refiriéndote a él **sin necesidad de volver a escribir `"ultron"` ni darle Responder**, manteniéndose callado cuando detecta que los humanos hablan entre sí.
- **Modos por canal**:
  - `always`: responde a todo.
  - `spontaneous` (modo *metiche*): escucha todo e interviene de forma espontánea con probabilidad y cooldown configurables, además de revivir el chat tras minutos de silencio dentro de un horario permitido.
  - `listen`: solo escucha y memoriza sin hablar.
  - `off`: responde solo cuando lo mencionan o responden directamente.
- **Silencio instantáneo en lenguaje natural**: frases inequívocas como `"no hables"`, `"solo lee"` o `"ultron cállate"` cambian el canal a `listen` reaccionando con `🤐` sin enviar texto (evitando silencios accidentales cuando los usuarios se dicen `"shhh"` o `"cállate"` entre sí); `"ultron ya puedes hablar"`, `"ultron háblame"` o `"ultron responde"` lo vuelven a activar.

### 2. Memoria Histórica Profunda, Identidades y Red de Conocimientos
- **Red de conocimientos y enlazador de identidades (`knowledge_graph.py`)**: enlaza apodos y nombres reales (`user_aliases`) y construye un grafo de relaciones (`kg_nodes` / `kg_edges`) para saber quién es quién incluso sin `@`, priorizando hechos `[confirmado]` y relevantes al tema actual sin contradicciones.
- **Contexto real de `8192` tokens (`ollama_client.py`) y RAG híbrido**: usa los endpoints nativos `/api/chat` y `/api/embed` de Ollama para garantizar `OLLAMA_NUM_CTX=8192` y `CHAT_HISTORY_LIMIT=28` sin truncamientos silenciosos, combinando episodios consolidados, `server_lore`, `web_knowledge`, embeddings `bge-m3` y Full-Text Search en español.
- **Checkpoints incrementales y control seguro**: guarda `last_fetched_discord_message_id` y `last_consolidated_message_id` en `channel_profiles`; el aprendizaje en segundo plano corre en tandas acotadas (`max_blocks=3`) y cede paso automáticamente al aprendizaje manual.
- **Entrenamiento por toda la comunidad**: cualquier usuario puede enseñarle cómo responder (`"ultron cuando te digan ... responde ..."`, `!ensena`, `!corregir`), consultar perfiles generados de miembros (`user_profiles`) y exportar conversaciones a ChatML `.jsonl` para fine-tuning.

### 3. Visión Local, Generación de Imágenes e Internet en Tiempo Real
- **Visión (`vision_service.py`)** *(opcional, `VISION_ENABLED=false` por defecto)*: analiza imágenes adjuntas o respondidas usando `huihui_ai/qwen2.5-vl-abliterated:7b`.
- **Generación de imágenes (`image_gen_service.py`)** *(opcional, `IMAGE_GEN_ENABLED=false` por defecto)*: genera imágenes localmente en GPU CUDA con `stabilityai/sdxl-turbo` (fp16) pidiéndoselo de forma natural (`"ultron dibuja un gato cyberpunk"`), descargando temporalmente modelos de Ollama y liberando la pipeline de RAM/VRAM inmediatamente tras generar.
- **Internet (`web_service.py`) y Conocimiento Web Persistente (`web_knowledge`)**: búsqueda multiconsulta con `ddgs` + lectura limpia de páginas relevantes (`<article>`/`<main>`, con protección SSRF). Con `AUTO_WEB_VERIFY_ENABLED=true`, cuando no está seguro de un dato o le falta información actualizada, un planificador automático busca en la web, destila los hechos clave y los guarda/enriquece en PostgreSQL con embeddings `bge-m3` y Full-Text Search en español para recordarlos en futuras conversaciones.

### 4. Canales de Voz en Vivo (DAVE E2EE + Whisper STT + Edge-TTS + XTTS-v2)
- **Transporte RTP + DAVE E2EE (`voice_service.py`)**: descifra paquetes `aead_xchacha20_poly1305_rtpsize` y sesiones E2EE mediante `davey`, decodifica Opus por usuario y transcribe localmente con `faster-whisper` (`small`, CPU `int8`), guardando cada intervención en `voice_transcripts` y `messages`.
- **Modos en llamada y habla natural**: `wake` (responde si dicen `"ultron"` o si hay 1 persona en llamada), `always` (responde a todo) y `listen` (solo transcribe en BD); las respuestas en voz van directo al mensaje de forma natural, sin prefijos robóticos tipo `[En voz ...]`.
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
| [llm_service.py](llm_service.py) | Orquestación de prompts a Ollama (`/api/chat` con `num_ctx=8192`), grafo de entidades, RAG, datos en vivo e internet |
| [knowledge_graph.py](knowledge_graph.py) | Enlazador de identidades (*quién es quién*, apodos) y motor ligero de red de conocimientos |
| [ollama_client.py](ollama_client.py) | Cliente HTTP nativo para Ollama (`/api/chat` y `/api/embed`) con control exacto de `num_ctx` y `keep_alive` |
| [memory_service.py](memory_service.py) | Ingesta incremental por canal, consolidación en episodios, embeddings `bge-m3` y búsqueda híbrida |
| [evolution_service.py](evolution_service.py) | Pensamientos autónomos, evolución gradual de `bot_config`, perfiles de usuarios y exportación ChatML |
| [presence_service.py](presence_service.py) | Seguimiento automático de estados, juegos/apps, frecuencia y actividad en canales de voz |
| [voice_service.py](voice_service.py) | `UltronVoiceClient` (descifrado RTP + DAVE + Opus), cola TTS y flujo guiado de entrenamiento de voz |
| [voice_cloning_service.py](voice_cloning_service.py) | `faster-whisper` STT local, síntesis `edge-tts` por defecto y clonación de voz `XTTS-v2` con carga perezosa (*lazy*) |
| [vision_service.py](vision_service.py) | Análisis local de imágenes adjuntas/respondidas vía Ollama (`qwen2.5-vl`) |
| [image_gen_service.py](image_gen_service.py) | Generación local de imágenes en GPU CUDA con `stabilityai/sdxl-turbo` |
| [web_service.py](web_service.py) | Investigación web multiconsulta (`ddgs`), extracción de artículos y verificación automática con `BeautifulSoup` |
| [database.py](database.py) | Pool PostgreSQL (`ThreadedConnectionPool`) y capa CRUD para las 22 tablas |
| [sql/schema.sql](sql/schema.sql) | Esquema SQL completo no destructivo, índices GIN/FTS en español y configuración inicial |
| [start.bat](start.bat) | Script de inicio en Windows (configura caché cuantizada/keep-alive de Ollama, activa `.venv` y ejecuta `bot.py`) |

---

## Base de Datos PostgreSQL (22 Tablas)

- **Identidad, chat y configuración**: `users`, `user_aliases`, `messages`, `user_facts`, `bot_config`, `active_channels`
- **Memoria profunda RAG, red de conocimientos e ingesta**: `memory_episodes`, `server_lore`, `web_knowledge`, `kg_nodes`, `kg_edges`, `channel_profiles`, `ingestion_jobs`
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
- **Identidades, red de conocimientos y memoria**:
  - `"ultron <apodo> es @persona"` / `"ultron a @persona le dicen <apodo>"` / `"ultron mi nombre real es ..."`
  - `"ultron quién es <nombre>"` / `"ultron muestra tu red de conocimientos"`
  - `"ultron <dato>, no lo olvides"` / `"ultron recuerda que ..."`
- **Web, imágenes, aprendizaje y control**:
  - `"ultron busca últimas noticias de ..."` / `"ultron qué aprendiste de internet"`
  - *(Opcional activando `IMAGE_GEN_ENABLED=true` o `VISION_ENABLED=true` en `.env`)*: `"ultron dibuja un dragón neón"` / envía o responde a una imagen con `"ultron qué ves aquí"`
  - `"ultron aprende este canal"` / `"ultron aprende el servidor"` / `"ultron deten el aprendizaje"`
  - `"ultron escucha todo el servidor"` / `"ultron resumen del canal"`
  - `"no hables"` o `"solo lee"` → silencia con `🤐`; `"ultron ya puedes hablar"`, `"ultron háblame"` o `"ultron responde"` → reactiva el habla

*(Los comandos clásicos con `!` como `!ayuda`, `!estado`, `!aprender_canal`, `!autonomo`, `!buscar`, `!leer_web`, `!conocimiento`, `!olvidar_web`, `!alias`, `!quien_es`, `!red`, `!ensena`, `!evolucion`, etc., también siguen disponibles como respaldo opcional).*

---

## Gestión de Recursos y Privacidad

- **Control de RAM, VRAM y modo ligero**:
  - Por defecto, visión (`VISION_ENABLED=false`) y generación de imágenes (`IMAGE_GEN_ENABLED=false`) quedan deshabilitadas, mientras voz (`VOICE_ENABLED=true`) usa carga perezosa (*lazy*) de `torch`, `scipy` y `soundfile` y caché de mensajes acotada (`max_messages=250`), manteniendo Python cerca de ~100–130 MB en reposo.
  - `faster-whisper` se descarga de RAM al salir del canal de voz o tras inactividad (`WHISPER_IDLE_UNLOAD_SECONDS=240`), `XTTS-v2` tras `XTTS_IDLE_UNLOAD_SECONDS=180`, `bge-m3` usa `OLLAMA_EMBED_KEEP_ALIVE=90s` y el LLM `OLLAMA_CHAT_KEEP_ALIVE=3m` con `OLLAMA_FLASH_ATTENTION=1` y `OLLAMA_KV_CACHE_TYPE=q8_0` configurados en [start.bat](start.bat).
- **Consentimiento y seguridad**: `.env`, muestras de audio (`voices/`), audios temporales (`tmp_audio/`), imágenes generadas (`generated_images/`) y datasets (`training_data/`) están excluidos en [.gitignore](.gitignore). El entrenamiento de voz ajena exige confirmación explícita del usuario dueño de la voz y cualquiera puede eliminar su perfil cuando quiera.
