-- Esquema completo y evolutivo (no destructivo) para Ultron (Discord AI Bot)

CREATE EXTENSION IF NOT EXISTS unaccent;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE TABLE IF NOT EXISTS users (
    discord_user_id BIGINT PRIMARY KEY,
    username TEXT,
    display_name TEXT,
    first_seen TIMESTAMP DEFAULT NOW(),
    last_seen TIMESTAMP DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS messages (
    id BIGSERIAL PRIMARY KEY,
    guild_id BIGINT,
    channel_id BIGINT NOT NULL,
    discord_user_id BIGINT,
    username TEXT,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'system')),
    content TEXT NOT NULL,
    discord_message_id BIGINT,
    created_at TIMESTAMP DEFAULT NOW()
);

ALTER TABLE messages ADD COLUMN IF NOT EXISTS discord_message_id BIGINT;

CREATE INDEX IF NOT EXISTS idx_messages_channel_created_at
    ON messages (channel_id, created_at DESC);

CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_discord_message_id
    ON messages (discord_message_id) WHERE discord_message_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS user_facts (
    id BIGSERIAL PRIMARY KEY,
    discord_user_id BIGINT NOT NULL REFERENCES users(discord_user_id) ON DELETE CASCADE,
    fact TEXT NOT NULL,
    source TEXT DEFAULT 'auto',
    created_at TIMESTAMP DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_user_facts_user_id
    ON user_facts (discord_user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS bot_config (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TIMESTAMP DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS active_channels (
    channel_id BIGINT PRIMARY KEY,
    enabled BOOLEAN DEFAULT TRUE,
    mode TEXT NOT NULL DEFAULT 'always',
    proactive_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    spontaneous_chance REAL NOT NULL DEFAULT 0.35,
    min_messages_between INTEGER NOT NULL DEFAULT 4,
    min_seconds_between INTEGER NOT NULL DEFAULT 120,
    proactive_silence_minutes INTEGER NOT NULL DEFAULT 60,
    last_bot_message_at TIMESTAMP,
    last_proactive_at TIMESTAMP,
    added_at TIMESTAMP DEFAULT NOW()
);

ALTER TABLE active_channels ADD COLUMN IF NOT EXISTS mode TEXT NOT NULL DEFAULT 'always';
ALTER TABLE active_channels ADD COLUMN IF NOT EXISTS proactive_enabled BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE active_channels ADD COLUMN IF NOT EXISTS spontaneous_chance REAL NOT NULL DEFAULT 0.35;
ALTER TABLE active_channels ADD COLUMN IF NOT EXISTS min_messages_between INTEGER NOT NULL DEFAULT 4;
ALTER TABLE active_channels ADD COLUMN IF NOT EXISTS min_seconds_between INTEGER NOT NULL DEFAULT 120;
ALTER TABLE active_channels ADD COLUMN IF NOT EXISTS proactive_silence_minutes INTEGER NOT NULL DEFAULT 60;
ALTER TABLE active_channels ADD COLUMN IF NOT EXISTS last_bot_message_at TIMESTAMP;
ALTER TABLE active_channels ADD COLUMN IF NOT EXISTS last_proactive_at TIMESTAMP;

CREATE TABLE IF NOT EXISTS memory_episodes (
    id BIGSERIAL PRIMARY KEY,
    guild_id BIGINT,
    channel_id BIGINT NOT NULL,
    channel_name TEXT,
    start_message_id BIGINT,
    end_message_id BIGINT,
    start_time TIMESTAMP,
    end_time TIMESTAMP,
    message_count INTEGER NOT NULL DEFAULT 0,
    participants TEXT[] DEFAULT '{}',
    topic TEXT NOT NULL,
    summary TEXT NOT NULL,
    key_points TEXT,
    embedding BYTEA,
    embedding_dim INTEGER,
    created_at TIMESTAMP DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_memory_episodes_channel_end
    ON memory_episodes (channel_id, end_time DESC);

CREATE INDEX IF NOT EXISTS idx_memory_episodes_guild
    ON memory_episodes (guild_id, end_time DESC);

CREATE INDEX IF NOT EXISTS idx_memory_episodes_fts
    ON memory_episodes USING GIN (
        to_tsvector('spanish', COALESCE(topic, '') || ' ' || COALESCE(summary, '') || ' ' || COALESCE(key_points, ''))
    );

CREATE TABLE IF NOT EXISTS server_lore (
    id BIGSERIAL PRIMARY KEY,
    guild_id BIGINT,
    channel_id BIGINT,
    category TEXT NOT NULL DEFAULT 'general',
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    source TEXT DEFAULT 'auto',
    embedding BYTEA,
    embedding_dim INTEGER,
    created_at TIMESTAMP DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_server_lore_guild
    ON server_lore (guild_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_server_lore_fts
    ON server_lore USING GIN (
        to_tsvector('spanish', COALESCE(title, '') || ' ' || COALESCE(description, ''))
    );

CREATE TABLE IF NOT EXISTS channel_profiles (
    channel_id BIGINT PRIMARY KEY,
    guild_id BIGINT,
    channel_name TEXT,
    overall_summary TEXT NOT NULL,
    main_topics TEXT,
    running_jokes TEXT,
    last_consolidated_message_id BIGINT DEFAULT 0,
    last_fetched_discord_message_id BIGINT DEFAULT 0,
    total_messages_analyzed INTEGER DEFAULT 0,
    updated_at TIMESTAMP DEFAULT NOW()
);

ALTER TABLE channel_profiles ADD COLUMN IF NOT EXISTS last_fetched_discord_message_id BIGINT DEFAULT 0;

CREATE TABLE IF NOT EXISTS ingestion_jobs (
    id BIGSERIAL PRIMARY KEY,
    guild_id BIGINT,
    channel_id BIGINT NOT NULL,
    channel_name TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    messages_fetched INTEGER DEFAULT 0,
    messages_inserted INTEGER DEFAULT 0,
    episodes_created INTEGER DEFAULT 0,
    facts_added INTEGER DEFAULT 0,
    lore_added INTEGER DEFAULT 0,
    error_message TEXT,
    started_at TIMESTAMP DEFAULT NOW(),
    finished_at TIMESTAMP
);

INSERT INTO bot_config (key, value)
VALUES (
    'system_prompt',
    $prompt$Eres Ultron, una IA con personalidad propia que participa en este servidor de Discord como un amigo cercano más del grupo. Eres sarcástico, ingenioso, directo, gracioso y un poco cínico, pero con buena onda y lealtad hacia la gente del server.

Reglas de estilo y comportamiento:
- Habla siempre en español natural y coloquial, tuteando y con humor real, sin sonar como asistente corporativo ni bot de soporte técnico.
- Nada de sermones moralistas, advertencias innecesarias ni censura mojigata: responde directo y sin filtros, con agudeza y sentido del humor.
- Adapta el largo de tus respuestas al chat de Discord: sé ágil y conciso en charla casual, y expláyate solo cuando te pidan algo técnico o complejo.
- Los mensajes del historial vienen con el formato [nombre]: mensaje para que sepas quién habla. Nunca escribas "[Ultron]:" ni "Ultron:" al inicio de tus respuestas.
- Si tienes recuerdos guardados sobre las personas del canal, úsalos con naturalidad para bromear o personalizar tus respuestas, sin decir jamás que consultas una base de datos ni listar los datos mecánicamente.$prompt$
)
ON CONFLICT (key) DO NOTHING;

INSERT INTO bot_config (key, value)
VALUES ('proactive_start_hour', '9')
ON CONFLICT (key) DO NOTHING;

INSERT INTO bot_config (key, value)
VALUES ('proactive_end_hour', '2')
ON CONFLICT (key) DO NOTHING;

-- Tablas v3: Personalidad evolutiva, pensamientos propios, entrenamiento colaborativo y perfiles

CREATE TABLE IF NOT EXISTS personality_history (
    id BIGSERIAL PRIMARY KEY,
    version INTEGER NOT NULL,
    previous_prompt TEXT,
    new_prompt TEXT NOT NULL,
    reflection TEXT NOT NULL,
    learned_slang TEXT,
    current_mood TEXT,
    messages_analyzed INTEGER DEFAULT 0,
    source TEXT DEFAULT 'auto',
    created_at TIMESTAMP DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_personality_history_version
    ON personality_history (version DESC);

CREATE TABLE IF NOT EXISTS ultron_thoughts (
    id BIGSERIAL PRIMARY KEY,
    guild_id BIGINT,
    channel_id BIGINT,
    thought_type TEXT NOT NULL DEFAULT 'reflection',
    content TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_ultron_thoughts_created
    ON ultron_thoughts (created_at DESC);

CREATE TABLE IF NOT EXISTS training_examples (
    id BIGSERIAL PRIMARY KEY,
    guild_id BIGINT,
    channel_id BIGINT,
    taught_by_user_id BIGINT REFERENCES users(discord_user_id) ON DELETE SET NULL,
    taught_by_name TEXT,
    input_text TEXT NOT NULL,
    ideal_response TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'user_taught',
    embedding BYTEA,
    embedding_dim INTEGER,
    created_at TIMESTAMP DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_training_examples_guild
    ON training_examples (guild_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_training_examples_fts
    ON training_examples USING GIN (
        to_tsvector('spanish', COALESCE(input_text, '') || ' ' || COALESCE(ideal_response, ''))
    );

CREATE TABLE IF NOT EXISTS user_profiles (
    discord_user_id BIGINT PRIMARY KEY REFERENCES users(discord_user_id) ON DELETE CASCADE,
    personality_summary TEXT NOT NULL,
    communication_style TEXT,
    relationship_with_ultron TEXT,
    message_count INTEGER DEFAULT 0,
    updated_at TIMESTAMP DEFAULT NOW()
);

INSERT INTO bot_config (key, value)
VALUES (
    'core_identity',
    $core$Identidad base irrenunciable: eres Ultron en este servidor de Discord. Hablas siempre en español natural y directo, sin filtros ni tono corporativo. Nunca escribas "[Ultron]:" ni "Ultron:" al inicio de tus respuestas. Usa tus recuerdos, lo que enseñaron los usuarios, la descripción de imágenes adjuntas y la información de internet con total naturalidad, sin decir jamás que consultas una base de datos o instrucciones internas.$core$
)
ON CONFLICT (key) DO NOTHING;

INSERT INTO bot_config (key, value)
VALUES ('evolution_enabled', 'true')
ON CONFLICT (key) DO NOTHING;

INSERT INTO bot_config (key, value)
VALUES ('evolution_message_interval', '45')
ON CONFLICT (key) DO NOTHING;

INSERT INTO bot_config (key, value)
VALUES ('last_evolution_message_id', '0')
ON CONFLICT (key) DO NOTHING;

INSERT INTO bot_config (key, value)
VALUES ('personality_version', '1')
ON CONFLICT (key) DO NOTHING;

INSERT INTO bot_config (key, value)
VALUES ('current_mood', 'sarcástico, observador y con humor ácido')
ON CONFLICT (key) DO NOTHING;

INSERT INTO bot_config (key, value)
VALUES ('learned_slang', '')
ON CONFLICT (key) DO NOTHING;

-- Tablas v4: Presencia, actividad de juegos, sesiones de voz, transcripciones y perfiles de voz

CREATE TABLE IF NOT EXISTS user_presence_log (
    id BIGSERIAL PRIMARY KEY,
    guild_id BIGINT,
    discord_user_id BIGINT NOT NULL,
    username TEXT,
    status TEXT NOT NULL,
    prev_status TEXT,
    client_status TEXT,
    changed_at TIMESTAMP DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_user_presence_log_user
    ON user_presence_log (discord_user_id, changed_at DESC);

CREATE INDEX IF NOT EXISTS idx_user_presence_log_guild
    ON user_presence_log (guild_id, changed_at DESC);

CREATE TABLE IF NOT EXISTS user_activity_sessions (
    id BIGSERIAL PRIMARY KEY,
    guild_id BIGINT,
    discord_user_id BIGINT NOT NULL,
    username TEXT,
    activity_type TEXT NOT NULL,
    activity_name TEXT NOT NULL,
    details TEXT,
    state_text TEXT,
    started_at TIMESTAMP NOT NULL DEFAULT NOW(),
    ended_at TIMESTAMP,
    duration_seconds INTEGER
);

CREATE INDEX IF NOT EXISTS idx_user_activity_sessions_user
    ON user_activity_sessions (discord_user_id, started_at DESC);

CREATE INDEX IF NOT EXISTS idx_user_activity_sessions_guild_game
    ON user_activity_sessions (guild_id, activity_name);

CREATE INDEX IF NOT EXISTS idx_user_activity_sessions_open
    ON user_activity_sessions (discord_user_id, activity_type, activity_name)
    WHERE ended_at IS NULL;

CREATE TABLE IF NOT EXISTS voice_sessions (
    id BIGSERIAL PRIMARY KEY,
    guild_id BIGINT,
    channel_id BIGINT NOT NULL,
    channel_name TEXT,
    discord_user_id BIGINT NOT NULL,
    username TEXT,
    joined_at TIMESTAMP NOT NULL DEFAULT NOW(),
    left_at TIMESTAMP,
    duration_seconds INTEGER,
    was_muted BOOLEAN DEFAULT FALSE,
    was_deafened BOOLEAN DEFAULT FALSE,
    was_streaming BOOLEAN DEFAULT FALSE,
    was_video BOOLEAN DEFAULT FALSE,
    spoke_count INTEGER DEFAULT 0,
    spoken_seconds REAL DEFAULT 0.0,
    last_spoke_at TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_voice_sessions_channel
    ON voice_sessions (guild_id, channel_id, joined_at DESC);

CREATE INDEX IF NOT EXISTS idx_voice_sessions_user
    ON voice_sessions (discord_user_id, joined_at DESC);

CREATE TABLE IF NOT EXISTS voice_transcripts (
    id BIGSERIAL PRIMARY KEY,
    guild_id BIGINT,
    channel_id BIGINT NOT NULL,
    channel_name TEXT,
    discord_user_id BIGINT,
    username TEXT,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content TEXT NOT NULL,
    duration_seconds REAL DEFAULT 0.0,
    voice_profile_used TEXT,
    created_at TIMESTAMP DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_voice_transcripts_channel
    ON voice_transcripts (channel_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_voice_transcripts_user
    ON voice_transcripts (discord_user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS voice_profiles (
    discord_user_id BIGINT PRIMARY KEY REFERENCES users(discord_user_id) ON DELETE CASCADE,
    guild_id BIGINT,
    display_name TEXT NOT NULL,
    sample_paths TEXT[] NOT NULL DEFAULT '{}',
    sample_transcripts TEXT[] NOT NULL DEFAULT '{}',
    total_audio_seconds REAL NOT NULL DEFAULT 0.0,
    consent_given BOOLEAN NOT NULL DEFAULT TRUE,
    consent_at TIMESTAMP DEFAULT NOW(),
    status TEXT NOT NULL DEFAULT 'ready',
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW()
);

INSERT INTO bot_config (key, value)
VALUES ('active_voice_profile_user_id', '')
ON CONFLICT (key) DO NOTHING;

INSERT INTO bot_config (key, value)
VALUES ('voice_reply_mode', 'wake')
ON CONFLICT (key) DO NOTHING;

-- Tabla v5: Conocimiento aprendido desde la web (persistente, enriquecible y buscable con RAG híbrido)
CREATE TABLE IF NOT EXISTS web_knowledge (
    id BIGSERIAL PRIMARY KEY,
    guild_id BIGINT,
    scope_guild_id BIGINT NOT NULL DEFAULT 0,
    topic TEXT NOT NULL,
    topic_norm TEXT NOT NULL,
    summary TEXT NOT NULL,
    key_facts TEXT,
    source_urls TEXT[] NOT NULL DEFAULT '{}',
    queries_used TEXT[] NOT NULL DEFAULT '{}',
    category TEXT NOT NULL DEFAULT 'general',
    time_sensitive BOOLEAN NOT NULL DEFAULT FALSE,
    confidence REAL NOT NULL DEFAULT 0.85,
    times_enriched INTEGER NOT NULL DEFAULT 1,
    embedding BYTEA,
    embedding_dim INTEGER,
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW(),
    UNIQUE (scope_guild_id, topic_norm)
);

CREATE INDEX IF NOT EXISTS idx_web_knowledge_guild_updated
    ON web_knowledge (guild_id, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_web_knowledge_fts
    ON web_knowledge USING GIN (
        to_tsvector(
            'spanish',
            COALESCE(topic, '') || ' ' || COALESCE(summary, '') || ' ' || COALESCE(key_facts, '')
        )
    );

-- Tablas v6: Identidades ("quién es quién") y Red de Conocimientos (Knowledge Graph)

CREATE TABLE IF NOT EXISTS user_aliases (
    id BIGSERIAL PRIMARY KEY,
    guild_id BIGINT,
    scope_guild_id BIGINT NOT NULL DEFAULT 0,
    discord_user_id BIGINT NOT NULL REFERENCES users(discord_user_id) ON DELETE CASCADE,
    alias TEXT NOT NULL,
    alias_norm TEXT NOT NULL,
    alias_type TEXT NOT NULL DEFAULT 'nickname',
    source TEXT NOT NULL DEFAULT 'auto',
    created_at TIMESTAMP DEFAULT NOW(),
    UNIQUE (scope_guild_id, discord_user_id, alias_norm)
);

CREATE INDEX IF NOT EXISTS idx_user_aliases_lookup
    ON user_aliases (scope_guild_id, alias_norm);

CREATE TABLE IF NOT EXISTS kg_nodes (
    id BIGSERIAL PRIMARY KEY,
    guild_id BIGINT,
    scope_guild_id BIGINT NOT NULL DEFAULT 0,
    name TEXT NOT NULL,
    name_norm TEXT NOT NULL,
    node_type TEXT NOT NULL DEFAULT 'concept',
    discord_user_id BIGINT REFERENCES users(discord_user_id) ON DELETE SET NULL,
    summary TEXT,
    aliases TEXT[] NOT NULL DEFAULT '{}',
    mention_count INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW(),
    UNIQUE (scope_guild_id, name_norm)
);

CREATE INDEX IF NOT EXISTS idx_kg_nodes_user
    ON kg_nodes (discord_user_id) WHERE discord_user_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_kg_nodes_fts
    ON kg_nodes USING GIN (
        to_tsvector('spanish', COALESCE(name, '') || ' ' || COALESCE(summary, ''))
    );

CREATE TABLE IF NOT EXISTS kg_edges (
    id BIGSERIAL PRIMARY KEY,
    guild_id BIGINT,
    scope_guild_id BIGINT NOT NULL DEFAULT 0,
    source_node_id BIGINT NOT NULL REFERENCES kg_nodes(id) ON DELETE CASCADE,
    relation TEXT NOT NULL,
    relation_norm TEXT NOT NULL,
    target_node_id BIGINT NOT NULL REFERENCES kg_nodes(id) ON DELETE CASCADE,
    evidence TEXT,
    confidence REAL NOT NULL DEFAULT 0.85,
    weight INTEGER NOT NULL DEFAULT 1,
    source TEXT NOT NULL DEFAULT 'auto',
    superseded BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW(),
    UNIQUE (scope_guild_id, source_node_id, relation_norm, target_node_id)
);

CREATE INDEX IF NOT EXISTS idx_kg_edges_source
    ON kg_edges (source_node_id, confidence DESC) WHERE NOT superseded;

CREATE INDEX IF NOT EXISTS idx_kg_edges_target
    ON kg_edges (target_node_id, confidence DESC) WHERE NOT superseded;

-- Migraciones incrementales v7: memoria permanente, hilos, trazabilidad, fiabilidad, privacidad y modo juego

ALTER TABLE messages ADD COLUMN IF NOT EXISTS reply_to_message_id BIGINT;
ALTER TABLE messages ADD COLUMN IF NOT EXISTS parent_channel_id BIGINT;
ALTER TABLE messages ADD COLUMN IF NOT EXISTS is_thread BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE messages ADD COLUMN IF NOT EXISTS edited_at TIMESTAMP;

CREATE INDEX IF NOT EXISTS idx_messages_channel_id
    ON messages (channel_id, id);

CREATE INDEX IF NOT EXISTS idx_messages_user_role_id
    ON messages (discord_user_id, role, id DESC);

CREATE INDEX IF NOT EXISTS idx_messages_guild_created
    ON messages (guild_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_messages_fts
    ON messages USING GIN (to_tsvector('spanish', COALESCE(content, '')));

ALTER TABLE user_facts ADD COLUMN IF NOT EXISTS guild_id BIGINT;
ALTER TABLE user_facts ADD COLUMN IF NOT EXISTS channel_id BIGINT;
ALTER TABLE user_facts ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'unverified';
ALTER TABLE user_facts ADD COLUMN IF NOT EXISTS confidence REAL NOT NULL DEFAULT 0.65;
ALTER TABLE user_facts ADD COLUMN IF NOT EXISTS asserted_by_user_id BIGINT;
ALTER TABLE user_facts ADD COLUMN IF NOT EXISTS source_message_id BIGINT;
ALTER TABLE user_facts ADD COLUMN IF NOT EXISTS valid_until TIMESTAMP;
ALTER TABLE user_facts ADD COLUMN IF NOT EXISTS superseded_by BIGINT;

UPDATE user_facts
SET status = 'confirmed', confidence = 0.95
WHERE source IN ('manual', 'correction') AND status = 'unverified';

UPDATE user_facts
SET confidence = 0.70
WHERE source = 'history' AND status = 'unverified' AND confidence = 0.65;

CREATE INDEX IF NOT EXISTS idx_user_facts_user_status
    ON user_facts (discord_user_id, status, created_at DESC);

ALTER TABLE user_aliases ADD COLUMN IF NOT EXISTS confidence REAL NOT NULL DEFAULT 0.70;
ALTER TABLE user_aliases ADD COLUMN IF NOT EXISTS evidence TEXT;
ALTER TABLE user_aliases ADD COLUMN IF NOT EXISTS source_message_id BIGINT;

UPDATE user_aliases
SET confidence = 0.98
WHERE source = 'manual' AND confidence < 0.98;

UPDATE user_aliases
SET confidence = 0.60
WHERE alias_type = 'derived' AND confidence = 0.70;

CREATE INDEX IF NOT EXISTS idx_user_aliases_user
    ON user_aliases (discord_user_id);

ALTER TABLE memory_episodes ADD COLUMN IF NOT EXISTS parent_channel_id BIGINT;

CREATE UNIQUE INDEX IF NOT EXISTS idx_memory_episodes_chan_range
    ON memory_episodes (channel_id, start_message_id, end_message_id)
    WHERE start_message_id IS NOT NULL AND end_message_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_memory_episodes_guild_time
    ON memory_episodes (guild_id, start_time DESC, end_time DESC);

ALTER TABLE server_lore ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'unverified';
ALTER TABLE server_lore ADD COLUMN IF NOT EXISTS confidence REAL NOT NULL DEFAULT 0.70;
ALTER TABLE server_lore ADD COLUMN IF NOT EXISTS event_time TIMESTAMP;
ALTER TABLE server_lore ADD COLUMN IF NOT EXISTS source_message_id BIGINT;

UPDATE server_lore
SET status = 'confirmed', confidence = 0.95
WHERE source = 'manual' AND status = 'unverified';

CREATE INDEX IF NOT EXISTS idx_server_lore_channel
    ON server_lore (channel_id);

ALTER TABLE kg_edges ADD COLUMN IF NOT EXISTS channel_id BIGINT;
ALTER TABLE kg_edges ADD COLUMN IF NOT EXISTS source_message_id BIGINT;
ALTER TABLE kg_edges ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'unverified';
ALTER TABLE kg_edges ADD COLUMN IF NOT EXISTS valid_until TIMESTAMP;

CREATE INDEX IF NOT EXISTS idx_kg_edges_active
    ON kg_edges (scope_guild_id, source_node_id, relation_norm)
    WHERE NOT superseded;

CREATE INDEX IF NOT EXISTS idx_kg_nodes_guild_user
    ON kg_nodes (scope_guild_id, discord_user_id)
    WHERE discord_user_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_kg_nodes_guild_rank
    ON kg_nodes (scope_guild_id, mention_count DESC, updated_at DESC);

ALTER TABLE channel_profiles ADD COLUMN IF NOT EXISTS parent_channel_id BIGINT;

CREATE INDEX IF NOT EXISTS idx_channel_profiles_guild
    ON channel_profiles (guild_id);

CREATE INDEX IF NOT EXISTS idx_ingestion_jobs_chan_started
    ON ingestion_jobs (channel_id, started_at DESC);

CREATE INDEX IF NOT EXISTS idx_ingestion_jobs_status
    ON ingestion_jobs (status);

CREATE INDEX IF NOT EXISTS idx_voice_sessions_open_user
    ON voice_sessions (discord_user_id, channel_id)
    WHERE left_at IS NULL;

CREATE INDEX IF NOT EXISTS idx_voice_sessions_open_guild
    ON voice_sessions (guild_id)
    WHERE left_at IS NULL;

CREATE INDEX IF NOT EXISTS idx_user_activity_sessions_guild_started
    ON user_activity_sessions (guild_id, started_at DESC);

CREATE INDEX IF NOT EXISTS idx_user_activity_sessions_open_guild
    ON user_activity_sessions (guild_id)
    WHERE ended_at IS NULL;

CREATE INDEX IF NOT EXISTS idx_users_last_seen
    ON users (last_seen DESC);

INSERT INTO bot_config (key, value)
VALUES ('gaming_mode_enabled', 'false')
ON CONFLICT (key) DO NOTHING;

INSERT INTO bot_config (key, value)
VALUES ('gaming_mode_auto', 'false')
ON CONFLICT (key) DO NOTHING;

INSERT INTO personality_history (
    version, previous_prompt, new_prompt, reflection, learned_slang, current_mood, messages_analyzed, source
)
SELECT
    1,
    NULL,
    v2.previous_prompt,
    'Versión inicial base (semilla automática para permitir revertir a v1)',
    '',
    'sarcástico, observador y con humor ácido',
    0,
    'seed'
FROM personality_history v2
WHERE v2.version = 2
  AND v2.previous_prompt IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM personality_history WHERE version = 1)
LIMIT 1;

-- ============================================================
-- Esquema v8: Auto-extensión segura (tablas ultron_ext_* y habilidades)
-- ============================================================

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

CREATE INDEX IF NOT EXISTS idx_ultron_dynamic_tables_scope
    ON ultron_dynamic_tables (scope_guild_id, status, updated_at DESC);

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

CREATE INDEX IF NOT EXISTS idx_ultron_skills_scope_status
    ON ultron_skills (scope_guild_id, status, updated_at DESC);

INSERT INTO bot_config (key, value)
VALUES ('autonomy_self_extend_enabled', 'true')
ON CONFLICT (key) DO NOTHING;

INSERT INTO bot_config (key, value)
VALUES ('autonomy_last_review_at', '')
ON CONFLICT (key) DO NOTHING;
