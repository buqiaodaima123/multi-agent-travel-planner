ALTER TABLE planning_task ADD COLUMN execution_scope VARCHAR(100);
DROP INDEX planning_task_active;
CREATE UNIQUE INDEX planning_task_active ON planning_task(trip_id)
    WHERE execution_scope IS NULL AND status IN ('queued','submitting','running');
CREATE UNIQUE INDEX planning_task_scope_active ON planning_task(execution_scope)
    WHERE execution_scope IS NOT NULL AND status IN ('queued','running');
CREATE INDEX planning_task_scope_history ON planning_task(execution_scope,created_at DESC,id DESC)
    WHERE execution_scope IS NOT NULL;
ALTER TABLE trip_proposal ADD COLUMN execution_mode VARCHAR(16) NOT NULL DEFAULT 'legacy';
ALTER TABLE trip_proposal ADD COLUMN stale_result_json TEXT;
