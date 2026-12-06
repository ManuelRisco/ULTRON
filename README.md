# ULTRON AI — Discord Bot Local con Memoria Evolutiva, Voz en Vivo y Clonación de Voces

**ULTRON AI** es un bot inteligente y autónomo para Discord que corre **100 % en local** sobre Windows/Python, combinando chat local con `huihui_ai/qwen2.5-vl-abliterated:7b` y embeddings `bge-m3` vía **Ollama**, red de conocimientos e identidades en **PostgreSQL**, investigación web persistente en tiempo real, **Modo Juego** para convivir con videojuegos sin saturar la GPU, y presencia completa en **canales de voz** (escucha cifrada **DAVE E2EE**, transcripción local con **Faster-Whisper**, síntesis **Edge-TTS** y clonación guiada de voces del servidor con **XTTS-v2**), además de módulos opcionales y desacoplados de visión (**qwen2.5-vl**) y generación de imágenes (**SDXL-Turbo** en GPU NVIDIA CUDA, deshabilitados por defecto en modo ligero).

Todo el bot está diseñado para sentirse como **un miembro vivo más del servidor** y controlarse mediante **lenguaje natural en español sin necesidad de usar `!` ni `@`**.

---

## Contexto y Visión del Proyecto

El objetivo de Ultron es ir mucho más allá de un bot tradicional de comandos:

1. **Memoria histórica permanente, incremental y privada**: captura inmediatamente cada mensaje antes de esperar bloqueos o visión, sincroniza ediciones (`on_message_edit`), recorre **canales de texto, foros e hilos (`threads`/`forums`)** con checkpoints fiables (`last_fetched_discord_message_id` / `last_consolidated_message_id`) y recuperación automática de trabajos interrumpidos. Lo que se borre en Discord **nunca** se elimina de PostgreSQL, separa hechos confirmados de rumores/contradicciones sin convertir chistes en hechos, y aplica aislamiento estricto por permisos de canal (`allowed_channel_ids`).
2. **Personalidad viva y evolutiva**: no tiene un carácter estático; reflexiona periódicamente sobre lo que ocurre en el servidor, guarda pensamientos propios y adapta gradualmente su `system_prompt`, ánimo y jerga en `bot_config`.
3. **Interacción multimodal y en vivo**: lee y comenta imágenes enviadas o respondidas, genera imágenes en local en tu GPU, consulta internet cuando necesita información actual y participa activamente o en silencio según se le pida.
4. **Presencia real en llamadas de voz y seguimiento de actividad**: entra a canales de voz, habla y escucha en tiempo real, distingue quién habla y quién permanece callado/muteado, registra transmisiones y actividad de juegos de los miembros en PostgreSQL, y cuenta con un modo consensual y guiado dentro de llamada para aprender y replicar la voz de miembros del servidor.

---

## Características Principales

### 1. Chat Natural, Seguimiento Inteligente, Autonomía y Silencio
- **Activación natural sin `!` ni `@`**: basta decir `ultron ...` (o variaciones como `ultrón`, `ultroncito`, `ultro`).
- **Seguimiento inteligente de conversación (`SMART_FOLLOWUP_ENABLED=true`)**: una vez que hablas con Ultron, mantiene una ventana activa (`SMART_FOLLOWUP_WINDOW_SECONDS=180`) para seguir la charla **sin repetir `"ultron"` ni darle Responder**, usando heurísticas de coste cero y un clasificador contextual selectivo únicamente cuando hace falta (evitando llamadas innecesarias a Ollama por cada mensaje casual y callándose si detecta conversación entre humanos).
- **Modos por canal (heredados en hilos)**:
  - `always`: responde a todo.
  - `spontaneous` (modo *metiche*): escucha todo e interviene de forma espontánea con probabilidad y cooldown configurables, además de revivir el chat tras minutos de silencio dentro de un horario permitido.
  - `listen`: solo escucha y memoriza sin hablar.
  - `off`: responde solo cuando lo mencionan o responden directamente.
- **Silencio instantáneo en lenguaje natural**: frases inequívocas como `"no hables"`, `"solo lee"` o `"ultron cállate"` cambian el canal a `listen` reaccionando con `🤐` sin enviar texto (evitando silencios accidentales cuando los usuarios se dicen `"shhh"` o `"cállate"` entre sí); `"ultron ya puedes hablar"`, `"ultron háblame"` o `"ultron responde"` lo vuelven a activar sin falsos positivos ante frases como `"ultron háblame de minecraft"`.

### 2. Memoria Histórica Profunda, Identidades y Red de Conocimientos
- **Red de conocimientos y enlazador de identidades (`knowledge_graph.py`)**: enlaza apodos y nombres reales (`user_aliases` con nivel de confianza y aislamiento por servidor) y construye un grafo de relaciones (`kg_nodes` / `kg_edges`) para saber quién es quién incluso sin `@`, distinguiendo `[confirmado]` de `[sin confirmar]` y respetando contradicciones/negaciones sin resucitar aristas desactivadas.
- **Contexto real de `8192` tokens (`ollama_client.py`) y RAG híbrido completo**: usa los endpoints nativos `/api/chat` y `/api/embed` de Ollama con presupuesto explícito por secciones, uniendo episodios consolidados, mensajes originales históricos (Full-Text Search en español + ventanas temporales + conversaciones entre dos usuarios), `server_lore`, `web_knowledge` y embeddings `bge-m3` con bloqueo anti-inyección para datos históricos/web.
- **Checkpoints incrementales, hilos/foros y privacidad por canal**: lee historial por bloques acotados (en lotes de 400 mensajes para no inflar la RAM), incluye hilos activos/archivados y foros (`ForumChannel`), recupera trabajos interrumpidos al reiniciar y filtra toda recuperación RAG/hechos/grafo según los canales visibles para el usuario que pregunta (`allowed_channel_ids`).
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
| [bot.py](bot.py) | Punto de entrada Discord, captura inmediata (`on_message` / `on_message_edit`), Modo Juego, loops proactivos/evolutivos, enrutador natural y comandos `!` |
| [intent_router.py](intent_router.py) | Detector de intenciones en español sin `!` ni `@` (voz, clonación, Modo Juego, juegos/estados, memoria y administración) |
| [llm_service.py](llm_service.py) | Orquestación de prompts a Ollama (`/api/chat` con presupuesto `8192` tokens y aislamiento anti-inyección), grafo de entidades, RAG, datos en vivo e internet |
| [knowledge_graph.py](knowledge_graph.py) | Enlazador de identidades (*quién es quién*, apodos) y grafo relacional aislado por servidor y permisos de canal |
| [ollama_client.py](ollama_client.py) | Cliente HTTP nativo para `/api/chat`, `/api/embed` y `/api/ps` con cola prioritaria (`INTERACTIVE > HELPER > BACKGROUND`), Modo Juego y descarga segura de VRAM |
| [memory_service.py](memory_service.py) | Ingesta incremental de canales/hilos/foros, consolidación en lotes acotados, embeddings `bge-m3`, búsqueda temporal/FTS en mensajes originales y RAG híbrido |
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

### 2. Modelos de Ollama Utilizados
```bash
ollama pull huihui_ai/qwen2.5-vl-abliterated:7b
ollama pull bge-m3
```
*(Se utiliza `huihui_ai/qwen2.5-vl-abliterated:7b` como modelo conversacional principal y de visión opcional conservando su comportamiento original, y `bge-m3` exclusivamente para embeddings semánticos. `stabilityai/sdxl-turbo`, `faster-whisper` y `XTTS-v2` se descargan automáticamente al usarse).*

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
3. **Importante en Windows**: si ya tenías la app de Ollama abierta en la bandeja del sistema, ciérrala antes de ejecutar [start.bat](start.bat) para que el servidor inicie con las optimizaciones de GPU (`OLLAMA_FLASH_ATTENTION=1`, `OLLAMA_KV_CACHE_TYPE=q8_0`, `OLLAMA_MAX_LOADED_MODELS=2`, `OLLAMA_NUM_PARALLEL=1`). Luego ejecuta [start.bat](start.bat).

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
- **Modo Juego y separación de 3 procesos GPU**:
  - `"ultron modo juego"` / `"ultron desactiva el modo juego"` / `"ultron estas en modo juego?"`
  - Con `!modo_juego [on|off|throttle|defer|normal|auto on|auto off|estado]` (alias `!gaming`) puedes controlar el Modo Juego o habilitar detección automática (`GAMING_HOST_USER_ID` en `.env`) sin apagar voz, memoria, presencia ni seguimiento.
- **Web, imágenes, aprendizaje y control**:
  - `"ultron busca últimas noticias de ..."` / `"ultron qué aprendiste de internet"`
  - *(Opcional activando `IMAGE_GEN_ENABLED=true` o `VISION_ENABLED=true` en `.env`)*: `"ultron dibuja un dragón neón"` / envía o responde a una imagen con `"ultron qué ves aquí"`
  - `"ultron aprende este canal"` / `"ultron aprende el servidor"` / `"ultron deten el aprendizaje"` *(el aprendizaje de canal/servidor ahora también recorre hilos activos, archivados y foros)*
  - `"ultron escucha todo el servidor"` / `"ultron resumen del canal"`
  - `"no hables"` o `"solo lee"` → silencia con `🤐`; `"ultron ya puedes hablar"`, `"ultron háblame"` o `"ultron responde"` → reactiva el habla

*(Los comandos clásicos con `!` como `!ayuda`, `!estado`, `!modo_juego`, `!aprender_canal`, `!autonomo`, `!buscar`, `!leer_web`, `!conocimiento`, `!olvidar_web`, `!alias`, `!quien_es`, `!red`, `!ensena`, `!evolucion`, etc., también siguen disponibles; los comandos globales o destructivos requieren permiso `Manage Server`).*

---

## Gestión de Recursos, Modo Juego y Privacidad

- **Cola prioritaria, separación de 3 procesos y bajo impacto (BGE-M3 + Qwen)**:
  - **Proceso 1 (Captura PostgreSQL + Presencia + Voz + Seguimiento)**: permanece siempre activo sin desactivar funciones ni perder mensajes.
  - **Proceso 2 (`bge-m3` + RAG + Consolidación/Memoria)**: usa prioridad configurable (`OLLAMA_RAG_PRIORITY=1` / `OLLAMA_MEMORY_BG_PRIORITY=2`), contexto reducido en Modo Juego (`OLLAMA_GAMING_EMBED_NUM_CTX=1024` vs `2048`), `keep_alive=15s`, cooldown configurable entre bloques/embeddings y liberación de VRAM de `bge-m3` al concluir. Política configurable con `!modo_juego throttle` (activo a baja prioridad, por defecto), `defer` o `normal`.
  - **Proceso 3 (`huihui_ai/qwen2.5-vl-abliterated:7b`)**: prioridad interactiva (`OLLAMA_CHAT_PRIORITY=0`), `OLLAMA_MAX_CONCURRENCY=1`, preempción sobre tareas en segundo plano, límite de salida ajustable bajo Modo Juego (`OLLAMA_GAMING_MAX_TOKENS=512`), `keep_alive=45s` y descarga inmediata al activar Modo Juego (`unload_all_models`).
  - Visión (`VISION_ENABLED=false`) e imágenes (`IMAGE_GEN_ENABLED=false`) quedan deshabilitadas por defecto; Python lee consolidaciones históricas en lotes acotados (`400` mensajes por chunk).
- **Privacidad estricta, consentimiento y respaldos**:
  - Toda recuperación RAG (`memory_episodes`, `server_lore`, `messages`), recuerdos (`user_facts`) y grafo (`kg_edges`) filtra por los canales visibles para el interlocutor (`allowed_channel_ids`), evitando filtraciones de canales privados hacia canales públicos.
  - `.env`, respaldos (`backups/`), muestras de audio (`voices/`), audios temporales (`tmp_audio/`), imágenes generadas (`generated_images/`) y datasets (`training_data/`) están excluidos en [.gitignore](.gitignore). El entrenamiento de voz ajena exige confirmación explícita del usuario dueño de la voz y cualquiera puede eliminar su perfil cuando quiera.
