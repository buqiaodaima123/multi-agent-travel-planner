package com.xingjian.travel.web;

import java.util.List;
import java.util.Map;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Service;
import com.xingjian.travel.internal.ApiException;

@Service
class PlanningTrace {
    private final JdbcTemplate db;

    PlanningTrace(JdbcTemplate db) { this.db=db; }

    static void record(JdbcTemplate db,String task,int generation,String component,String phase,String outcome,Long duration){
        db.update("""
            INSERT INTO planning_trace_event(task_id,generation,component,phase,outcome,duration_ms)
            VALUES(?,?,?,?,?,?)
            """,task,generation,component,phase,outcome,duration);
    }

    Map<String,Object> read(String trip,String task){
        var tasks=db.queryForList("""
            SELECT t.id,t.kind,t.status,t.execution_generation,d.publish_attempts,
                   (SELECT occurred_at FROM planning_trace_event WHERE task_id=t.id AND phase='submitted' ORDER BY id LIMIT 1) AS created_at,
                   first_claim.occurred_at AS started_at,
                   first_claim.duration_ms AS queue_ms, finished.occurred_at AS finished_at,
                   CASE WHEN first_claim.occurred_at IS NOT NULL THEN
                     GREATEST(0,(EXTRACT(EPOCH FROM (COALESCE(finished.occurred_at,clock_timestamp())-first_claim.occurred_at))*1000)::bigint)
                   END AS execution_ms
            FROM planning_task t JOIN planning_dispatch d ON d.task_id=t.id
            LEFT JOIN LATERAL (SELECT duration_ms,occurred_at FROM planning_trace_event WHERE task_id=t.id AND phase='claimed' ORDER BY id LIMIT 1) first_claim ON TRUE
            LEFT JOIN LATERAL (SELECT occurred_at FROM planning_trace_event WHERE task_id=t.id AND phase='finished' ORDER BY id DESC LIMIT 1) finished ON TRUE
            WHERE t.id=? AND t.trip_id=?
            """,task,trip);
        if(tasks.isEmpty())throw new ApiException(404,"task_missing","规划任务不存在");
        var events=db.queryForList("""
            SELECT id,generation,component,phase,name,outcome,duration_ms,occurred_at
            FROM (SELECT * FROM planning_trace_event WHERE task_id=? ORDER BY id DESC LIMIT 301) recent ORDER BY id DESC
            """,task);
        var services=db.queryForList("""
            SELECT service,COUNT(*) AS calls,
              COUNT(*) FILTER (WHERE outcome='failed') AS failed,
              COUNT(*) FILTER (WHERE outcome IN ('started','unknown')) AS unresolved,
              SUM(input_tokens) AS input_tokens,SUM(output_tokens) AS output_tokens,
              SUM(reserved_credits) AS reserved_credits,SUM(estimated_cny) AS estimated_cny,
              COUNT(estimated_cny) AS priced_calls,COUNT(input_tokens) AS usage_reported_calls,
              MAX(duration_ms) AS slowest_ms
            FROM planning_service_call WHERE task_id=? GROUP BY service ORDER BY service
            """,task);
        var calls=db.queryForList("""
            SELECT generation,run_id,agent,service,operation,outcome,error_code,input_tokens,output_tokens,
                   reserved_credits,estimated_cny,duration_ms,started_at
            FROM planning_service_call WHERE task_id=? ORDER BY started_at DESC,id DESC LIMIT 100
            """,task);
        return Map.of("task",tasks.get(0),"events",List.copyOf(events.subList(0,Math.min(events.size(),300))),
                      "events_truncated",events.size()>300,"services",services,"recent_calls",calls);
    }
}
