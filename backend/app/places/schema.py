"""D1 增量结构：身份、平台 ID 与不可变候选事实版本，不迁移或发布私人资料。"""

PLACE_SCHEMA = """
CREATE TABLE IF NOT EXISTS places (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    city_code TEXT NOT NULL CHECK(length(city_code)=6),
    payload_json TEXT NOT NULL,
    version INTEGER NOT NULL CHECK(version>=1),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_places_city_name ON places(city_code,name);
CREATE TABLE IF NOT EXISTS place_provider_ids (
    provider TEXT NOT NULL,
    external_id TEXT NOT NULL,
    place_id TEXT NOT NULL REFERENCES places(id) ON DELETE CASCADE,
    PRIMARY KEY(provider,external_id),
    UNIQUE(place_id,provider)
);
CREATE TABLE IF NOT EXISTS place_facts (
    id TEXT PRIMARY KEY,
    place_id TEXT NOT NULL REFERENCES places(id),
    fact_type TEXT NOT NULL CHECK(fact_type IN ('opening_hours','ticket','reservation','notice')),
    variant_key TEXT NOT NULL,
    active_version INTEGER NOT NULL CHECK(active_version>=1),
    status TEXT NOT NULL DEFAULT 'candidate' CHECK(status='candidate'),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_place_facts_scope ON place_facts(place_id,fact_type,variant_key);
CREATE TABLE IF NOT EXISTS place_fact_versions (
    fact_id TEXT NOT NULL REFERENCES place_facts(id),
    version INTEGER NOT NULL CHECK(version>=1),
    payload_json TEXT NOT NULL,
    valid_from TEXT,
    valid_to TEXT,
    source_document_id TEXT NOT NULL,
    source_version INTEGER NOT NULL,
    char_start INTEGER NOT NULL CHECK(char_start>=0),
    char_end INTEGER NOT NULL CHECK(char_end>char_start),
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(fact_id,version),
    FOREIGN KEY(source_document_id,source_version)
        REFERENCES kb_document_versions(document_id,version) ON DELETE RESTRICT,
    CHECK(valid_from IS NULL OR valid_to IS NULL OR valid_from<=valid_to)
);
CREATE INDEX IF NOT EXISTS idx_place_fact_sources ON place_fact_versions(source_document_id,source_version);
"""
