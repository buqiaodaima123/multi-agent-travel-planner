"""D2 追加结构：规则版本、公共候选、审核快照、发布记录与冲突，不改写 D1 历史。"""

PUBLIC_SCHEMA = """
CREATE TABLE IF NOT EXISTS kb_source_policies (
    id TEXT PRIMARY KEY,
    active_version INTEGER NOT NULL CHECK(active_version>=1)
);
CREATE TABLE IF NOT EXISTS kb_source_policy_versions (
    policy_id TEXT NOT NULL REFERENCES kb_source_policies(id),
    version INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(policy_id,version)
);
CREATE TABLE IF NOT EXISTS kb_public_sources (
    document_id TEXT PRIMARY KEY REFERENCES kb_documents(id),
    canonical_url TEXT NOT NULL UNIQUE,
    latest_version INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS kb_public_candidates (
    document_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    place_id TEXT NOT NULL REFERENCES places(id),
    place_version INTEGER NOT NULL,
    policy_id TEXT NOT NULL,
    policy_version INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('candidate','published','rejected','retracted','superseded','invalidated')),
    created_by TEXT NOT NULL,
    PRIMARY KEY(document_id,version),
    FOREIGN KEY(document_id,version) REFERENCES kb_document_versions(document_id,version),
    FOREIGN KEY(policy_id,policy_version) REFERENCES kb_source_policy_versions(policy_id,version)
);
CREATE INDEX IF NOT EXISTS idx_public_candidates_place ON kb_public_candidates(place_id,state);
CREATE INDEX IF NOT EXISTS idx_public_candidates_policy ON kb_public_candidates(policy_id,policy_version,state);
CREATE TABLE IF NOT EXISTS kb_public_reviews (
    id TEXT PRIMARY KEY,
    target_type TEXT NOT NULL CHECK(target_type IN ('document','fact')),
    target_id TEXT NOT NULL,
    target_version INTEGER NOT NULL,
    snapshot_hash TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    decision TEXT NOT NULL CHECK(decision IN ('approve','reject')),
    checks_json TEXT NOT NULL,
    rationale TEXT NOT NULL,
    reviewer_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    consumed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_public_reviews_target ON kb_public_reviews(target_type,target_id,target_version);
CREATE TABLE IF NOT EXISTS place_fact_publications (
    fact_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('published','conflicted','needs_review','retracted','superseded')),
    review_id TEXT NOT NULL REFERENCES kb_public_reviews(id),
    source_document_id TEXT NOT NULL,
    source_version INTEGER NOT NULL,
    policy_id TEXT NOT NULL,
    policy_version INTEGER NOT NULL,
    place_version INTEGER NOT NULL,
    published_at TEXT,
    reason TEXT,
    PRIMARY KEY(fact_id,version),
    FOREIGN KEY(fact_id,version) REFERENCES place_fact_versions(fact_id,version)
);
CREATE INDEX IF NOT EXISTS idx_fact_publication_source ON place_fact_publications(source_document_id,source_version,status);
CREATE TABLE IF NOT EXISTS place_fact_conflicts (
    id TEXT PRIMARY KEY,
    left_fact_id TEXT NOT NULL,
    left_version INTEGER NOT NULL,
    right_fact_id TEXT NOT NULL,
    right_version INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('open','resolved')),
    reason TEXT NOT NULL,
    resolution TEXT,
    resolved_by TEXT,
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    FOREIGN KEY(left_fact_id,left_version) REFERENCES place_fact_versions(fact_id,version),
    FOREIGN KEY(right_fact_id,right_version) REFERENCES place_fact_versions(fact_id,version)
);
CREATE TABLE IF NOT EXISTS kb_public_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_type TEXT NOT NULL,
    target_id TEXT NOT NULL,
    target_version INTEGER NOT NULL,
    action TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""
