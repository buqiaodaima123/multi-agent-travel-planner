CREATE TABLE planning_dispatch (
    task_id VARCHAR(100) PRIMARY KEY REFERENCES planning_task(id),
    payload_json TEXT NOT NULL,
    revision_id VARCHAR(64) REFERENCES trip_proposal(id),
    publish_attempts INTEGER NOT NULL DEFAULT 0,
    next_publish_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    published_at TIMESTAMP,
    started_at TIMESTAMP,
    restore_json TEXT,
    result_json TEXT
);
CREATE INDEX planning_dispatch_pending ON planning_dispatch(next_publish_at) WHERE published_at IS NULL;
CREATE INDEX planning_dispatch_revision ON planning_dispatch(revision_id);
DROP INDEX planning_task_active;
CREATE UNIQUE INDEX planning_task_active ON planning_task(trip_id) WHERE status IN ('queued','submitting','running');
