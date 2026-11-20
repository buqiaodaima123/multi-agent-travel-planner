package com.xingjian.travel.web;

import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.HexFormat;
import java.util.Map;
import java.util.Set;
import java.util.Objects;
import java.util.UUID;
import com.fasterxml.jackson.databind.JsonNode;
import com.xingjian.travel.internal.ApiException;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Service;
import org.springframework.transaction.support.TransactionTemplate;
import org.springframework.transaction.PlatformTransactionManager;

@Service
class PlanningQueue {
    private final JdbcTemplate db;
    private final TransactionTemplate transaction;
    final boolean enabled;

    PlanningQueue(JdbcTemplate db, PlatformTransactionManager manager,
                  @Value("${travel.planning-queue.enabled}") boolean enabled) {
        this.db = db;
        this.transaction = new TransactionTemplate(manager);
        this.enabled = enabled;
    }

    Map<String,Object> latest(String trip) {
        var rows = db.queryForList("""
            SELECT t.id,t.kind,t.status,t.error_message,t.previous_target_id,t.target_id,d.revision_id
            FROM planning_task t JOIN planning_dispatch d ON d.task_id=t.id
            WHERE t.trip_id=? AND t.execution_scope IS NULL ORDER BY t.created_at DESC,t.id DESC LIMIT 1
            """, trip);
        return rows.isEmpty() ? Map.of() : rows.get(0);
    }

    boolean active(Map<String,Object> task) {
        return Set.of("queued","running","cancelling").contains(Objects.toString(task.get("status"),""));
    }

    boolean suppressCandidate(Map<String,Object> task, String candidate) {
        return candidate != null && Set.of("interrupted","timed_out","cancelled","cancelling").contains(Objects.toString(task.get("status"),""))
            && !Objects.equals(task.get("previous_target_id"), candidate);
    }

    private static String hash(String value) {
        try {
            return HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(value.getBytes(StandardCharsets.UTF_8)));
        } catch (NoSuchAlgorithmException e) {
            throw new IllegalStateException(e);
        }
    }

    String idempotentTask(String trip, String actor, String kind, JsonNode payload, String key) {
        if (key == null) return null;
        if (!key.matches("[A-Za-z0-9._-]{1,100}")) throw new ApiException(400,"invalid_idempotency_key","任务幂等键不合法");
        String id = "task_" + hash(trip+"\n"+actor+"\n"+kind+"\n"+key);
        var existing = db.queryForList("SELECT request_fingerprint FROM planning_task WHERE id=?", id);
        if (existing.isEmpty()) return null;
        if (!hash(payload.toString()).equals(existing.get(0).get("request_fingerprint")))
            throw new ApiException(409,"idempotency_conflict","任务幂等键已用于不同请求");
        return id;
    }

    void enqueue(String trip, String actor, String kind, JsonNode payload, String base, String previous,
                 String key, String expectedRevisionStatus) {
        String id = "task_" + (key == null ? UUID.randomUUID().toString().replace("-", "") : hash(trip+"\n"+actor+"\n"+kind+"\n"+key));
        String revision = kind.equals("revision") || kind.equals("isolated_revision") ? payload.path("request_id").asText() : null;
        boolean isolated = kind.equals("isolated_revision");
        transaction.executeWithoutResult(status -> {
            db.queryForList("SELECT pg_advisory_xact_lock(18738,0)");
            if (db.queryForObject("SELECT COUNT(*) FROM planning_task WHERE status IN ('queued','running','cancelling')", Long.class) >= 200)
                throw new ApiException(503,"planning_queue_full","待规划任务过多，请稍后再试");
            if (revision != null && (expectedRevisionStatus == null || db.update(
                """
                UPDATE trip_proposal SET status='planning',execution_mode=?,patch_json=COALESCE(?,patch_json),
                stale_result_json=CASE WHEN status='stale' THEN COALESCE(result_json,stale_result_json) ELSE stale_result_json END,
                result_json=NULL WHERE id=? AND trip_id=? AND status=?
                """, isolated?"isolated":"legacy",isolated?payload.path("proposal_patch").toString():null,revision,trip,expectedRevisionStatus) != 1))
                throw new ApiException(409,"proposal_busy","提案不存在或已在处理");
            if(!isolated) db.update("UPDATE planning_task SET status='cancelled',updated_at=CURRENT_TIMESTAMP WHERE trip_id=? AND execution_scope IS NULL AND status='awaiting_confirmation'", trip);
            db.update("INSERT INTO planning_task(id,trip_id,actor_id,kind,base_version_id,request_fingerprint,previous_target_id,status,execution_scope) VALUES(?,?,?,?,?,?,?,'queued',?)",
                id,trip,actor,kind,base,hash(payload.toString()),previous,isolated?revision:null);
            db.update("INSERT INTO planning_dispatch(task_id,payload_json,revision_id) VALUES(?,?,?)",id,payload.toString(),revision);
            PlanningTrace.record(db,id,0,"java","submitted","queued",null);
        });
    }

    String cancel(String trip,String taskId,String revision) {
        return transaction.execute(status -> {
            var rows=db.queryForList("""
                UPDATE planning_task SET status=CASE WHEN status='queued' THEN 'cancelled' ELSE 'cancelling' END,
                    updated_at=clock_timestamp()
                WHERE id=? AND trip_id=? AND execution_scope IS NOT DISTINCT FROM ?::varchar AND status IN ('queued','running','cancelling')
                RETURNING status
                """,taskId,trip,revision);
            if(rows.isEmpty())throw new ApiException(409,"task_changed","任务已结束或变化，请刷新");
            String next=(String)rows.get(0).get("status");
            PlanningTrace.record(db,taskId,0,"java","cancel_requested",next,null);
            if("cancelled".equals(next))db.update("""
                UPDATE trip_proposal SET status='cancelled',result_json=NULL
                WHERE id=(SELECT revision_id FROM planning_dispatch WHERE task_id=?) AND status='planning'
                """,taskId);
            return next;
        });
    }

    JsonNode revisionStatus(String trip, String revision, com.fasterxml.jackson.databind.ObjectMapper json) {
        var rows = db.queryForList("""
            SELECT t.status,t.error_message FROM planning_task t JOIN planning_dispatch d ON d.task_id=t.id
            WHERE t.trip_id=? AND d.revision_id=? ORDER BY t.created_at DESC,t.id DESC LIMIT 1
            """,trip,revision);
        if (rows.isEmpty()) return null;
        var row = rows.get(0);
        if (active(row)) return json.createObjectNode().put("status","planning").put("task_status",(String)row.get("status"));
        if ("awaiting_confirmation".equals(row.get("status")) || "completed".equals(row.get("status"))) return null;
        return json.createObjectNode().put("status","failed").put("error",Objects.toString(row.get("error_message"),"修改未完成，可以重试"));
    }
}
