ALTER TABLE shared_trip ADD COLUMN current_version_id VARCHAR(100);
ALTER TABLE shared_trip ADD COLUMN version_number INTEGER NOT NULL DEFAULT 0;
ALTER TABLE shared_trip ADD COLUMN authority_initialized BOOLEAN NOT NULL DEFAULT FALSE;

CREATE TABLE official_trip_version (
    id VARCHAR(100) PRIMARY KEY,
    trip_id VARCHAR(80) NOT NULL REFERENCES shared_trip(trip_id),
    version_number INTEGER NOT NULL,
    base_version_id VARCHAR(100),
    source_target_id VARCHAR(100) NOT NULL,
    payload_json TEXT NOT NULL,
    published_by VARCHAR(64) NOT NULL REFERENCES app_user(id),
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(trip_id, version_number), UNIQUE(trip_id, source_target_id)
);
CREATE TABLE publication_delivery (
    id VARCHAR(100) PRIMARY KEY,
    trip_id VARCHAR(80) NOT NULL REFERENCES shared_trip(trip_id),
    version_id VARCHAR(100) NOT NULL REFERENCES official_trip_version(id),
    payload_json TEXT NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error VARCHAR(500),
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX publication_delivery_pending ON publication_delivery(trip_id,status);
CREATE TABLE planning_task (
    id VARCHAR(100) PRIMARY KEY,
    trip_id VARCHAR(80) NOT NULL REFERENCES shared_trip(trip_id),
    actor_id VARCHAR(64) NOT NULL REFERENCES app_user(id),
    kind VARCHAR(40) NOT NULL,
    base_version_id VARCHAR(100),
    request_fingerprint VARCHAR(64) NOT NULL,
    status VARCHAR(30) NOT NULL,
    target_id VARCHAR(100),
    previous_target_id VARCHAR(100),
    error_message VARCHAR(500),
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX planning_task_trip ON planning_task(trip_id,created_at);
CREATE UNIQUE INDEX planning_task_active ON planning_task(trip_id) WHERE status IN ('submitting','running');
CREATE TABLE agent_run_ledger (
    run_id VARCHAR(100) PRIMARY KEY,
    actor_id VARCHAR(64) NOT NULL REFERENCES app_user(id),
    request_fingerprint VARCHAR(64) NOT NULL,
    snapshot_json TEXT NOT NULL,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
