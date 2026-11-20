ALTER TABLE planning_task ADD COLUMN execution_generation INTEGER NOT NULL DEFAULT 0;
ALTER TABLE planning_task ADD COLUMN lease_until TIMESTAMPTZ;
ALTER TABLE planning_task ADD COLUMN execution_deadline TIMESTAMPTZ;
ALTER TABLE planning_task ADD COLUMN effect_sequence INTEGER NOT NULL DEFAULT 0;
ALTER TABLE planning_dispatch ADD COLUMN graph_json TEXT;
CREATE INDEX planning_task_expired_lease ON planning_task(lease_until)
    WHERE status IN ('running','cancelling');
DROP INDEX planning_task_active;
DROP INDEX planning_task_scope_active;
CREATE UNIQUE INDEX planning_task_active ON planning_task(trip_id)
    WHERE execution_scope IS NULL AND status IN ('queued','submitting','running','cancelling');
CREATE UNIQUE INDEX planning_task_scope_active ON planning_task(execution_scope)
    WHERE execution_scope IS NOT NULL AND status IN ('queued','running','cancelling');
