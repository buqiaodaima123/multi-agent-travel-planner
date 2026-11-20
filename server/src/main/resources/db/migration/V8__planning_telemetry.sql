CREATE TABLE planning_trace_event (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    task_id VARCHAR(100) NOT NULL REFERENCES planning_task(id),
    generation INTEGER NOT NULL DEFAULT 0,
    component VARCHAR(24) NOT NULL,
    phase VARCHAR(40) NOT NULL,
    name VARCHAR(80),
    outcome VARCHAR(32),
    duration_ms BIGINT,
    occurred_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX planning_trace_task ON planning_trace_event(task_id,id);
CREATE INDEX planning_trace_recent ON planning_trace_event(occurred_at);

CREATE TABLE planning_service_call (
    id UUID PRIMARY KEY,
    task_id VARCHAR(100) NOT NULL REFERENCES planning_task(id),
    generation INTEGER NOT NULL,
    run_id VARCHAR(100),
    agent VARCHAR(32),
    service VARCHAR(40) NOT NULL,
    operation VARCHAR(80) NOT NULL,
    model VARCHAR(160),
    outcome VARCHAR(24) NOT NULL DEFAULT 'started',
    error_code VARCHAR(80),
    input_tokens BIGINT,
    output_tokens BIGINT,
    reserved_credits INTEGER,
    input_cny_per_million NUMERIC(20,8),
    output_cny_per_million NUMERIC(20,8),
    estimated_cny NUMERIC(28,12),
    duration_ms BIGINT,
    started_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX planning_calls_task ON planning_service_call(task_id,started_at);
CREATE INDEX planning_calls_recent ON planning_service_call(started_at);
CREATE INDEX planning_task_queued ON planning_task(created_at) WHERE status='queued';
