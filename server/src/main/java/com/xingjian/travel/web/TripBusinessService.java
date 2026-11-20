package com.xingjian.travel.web;

import java.nio.charset.StandardCharsets;
import java.sql.Connection;
import java.util.*;
import java.util.function.Supplier;
import javax.sql.DataSource;
import com.fasterxml.jackson.databind.*;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.springframework.stereotype.Service;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.transaction.support.TransactionTemplate;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.http.*;
import com.xingjian.travel.internal.ApiException;

/** Java owns official versions, task state and publication delivery. */
@Service
public class TripBusinessService {
    private final JdbcTemplate db; private final DataSource source; private final TransactionTemplate tx;
    private final PythonWorkspaceClient python; private final ObjectMapper json;
    private final com.xingjian.travel.redis.PlanningRateLimiter limiter;
    private final PlanningQueue queue;
    public TripBusinessService(JdbcTemplate db,DataSource source,PlatformTransactionManager manager,PythonWorkspaceClient python,ObjectMapper json,com.xingjian.travel.redis.PlanningRateLimiter limiter,PlanningQueue queue){
        this.db=db;this.source=source;this.tx=new TransactionTemplate(manager);this.python=python;this.json=json;
        this.limiter=limiter;
        this.queue=queue;
    }
    private String id(String prefix){return prefix+UUID.randomUUID().toString().replace("-","");}
    private JsonNode parse(byte[] body){try{return json.readTree(body);}catch(Exception e){throw new ApiException(502,"invalid_agent_response","规划服务返回格式不合法");}}
    private JsonNode parse(String body){return parse(body.getBytes(StandardCharsets.UTF_8));}
    private byte[] bytes(JsonNode node){return node.toString().getBytes(StandardCharsets.UTF_8);}
    private ResponseEntity<byte[]> response(JsonNode node){return ResponseEntity.ok().contentType(MediaType.APPLICATION_JSON).body(bytes(node));}
    private JsonNode call(String method,String path,JsonNode body,String actor){
        var r=python.call(method,path,body==null?new byte[0]:bytes(body),body==null?null:"application/json",actor);
        JsonNode result=parse(r.getBody());
        if(!r.getStatusCode().is2xxSuccessful())throw new ApiException(r.getStatusCode().value(),result.path("error").path("code").asText("agent_failed"),result.path("error").path("message").asText("规划服务请求未完成"));
        return result;
    }
    private Map<String,Object> head(String trip){return db.queryForMap("SELECT current_version_id,version_number,authority_initialized,owner_id FROM shared_trip WHERE trip_id=?",trip);}
    private String currentId(Map<String,Object> head){return (String)head.get("current_version_id");}
    private <T> T locked(String trip,Supplier<T> work){
        // Session advisory lock spans calls without holding a database transaction during model I/O.
        try(Connection c=source.getConnection()){
            try(var statement=c.prepareStatement("SELECT pg_try_advisory_lock(18734,hashtext(?))")){
                statement.setString(1,trip);try(var rows=statement.executeQuery()){rows.next();if(!rows.getBoolean(1))throw new ApiException(409,"trip_busy","当前旅行正在处理其他操作，请稍后重试");}
            }
            try{return work.get();}finally{try(var statement=c.prepareStatement("SELECT pg_advisory_unlock(18734,hashtext(?))")){statement.setString(1,trip);statement.execute();}}
        }catch(ApiException e){throw e;}catch(java.sql.SQLException e){throw new ApiException(503,"business_store_unavailable","业务数据库暂不可用");}
    }
    private void initialize(String trip,String actor){
        var h=head(trip);if(Boolean.TRUE.equals(h.get("authority_initialized")))return;
        JsonNode old=call("GET","/internal/trips/"+trip+"/publications/bootstrap",null,actor);
        tx.executeWithoutResult(status->{
            for(JsonNode version:old.path("versions"))db.update("INSERT INTO official_trip_version(id,trip_id,version_number,base_version_id,source_target_id,payload_json,published_by) VALUES(?,?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING",
                version.path("id").asText(),trip,version.path("version_number").asInt(),version.path("base_version_id").isNull()?null:version.path("base_version_id").asText(),version.path("id").asText(),version.toString(),actor);
            String current=old.path("current_version_id").isNull()?null:old.path("current_version_id").asText();
            Integer number=current==null?0:db.queryForObject("SELECT version_number FROM official_trip_version WHERE id=? AND trip_id=?",Integer.class,current,trip);
            db.update("UPDATE shared_trip SET current_version_id=?,version_number=?,authority_initialized=TRUE WHERE trip_id=?",current,number,trip);
        });
    }
    private void deliver(String trip,String actor){
        var pending=db.queryForList("SELECT id,payload_json FROM publication_delivery WHERE trip_id=? AND status='pending' ORDER BY created_at",trip);
        for(var row:pending){
            try{
                call("POST","/internal/trips/"+trip+"/publications/project",parse((String)row.get("payload_json")),actor);
                db.update("UPDATE publication_delivery SET status='delivered',attempts=attempts+1,last_error=NULL WHERE id=?",row.get("id"));
            }catch(RuntimeException e){
                db.update("UPDATE publication_delivery SET attempts=attempts+1,last_error=? WHERE id=?","执行投影尚未同步，下次访问将重试",row.get("id"));
                throw new ApiException(503,"publication_sync_pending","正式版本已由 Java 保存，执行状态同步未完成；请刷新重试，不会重复提交版本");
            }
        }
    }
    private JsonNode official(String trip){
        String current=currentId(head(trip));if(current==null)return null;
        return parse(db.queryForObject("SELECT payload_json FROM official_trip_version WHERE id=? AND trip_id=?",String.class,current,trip));
    }
    private JsonNode view(String trip,String actor){
        JsonNode state=call("GET","/api/trips/"+trip,null,actor);refreshTasks(trip,state);
        ObjectNode result=(ObjectNode)state;JsonNode version=official(trip);
        result.set("accepted_version",version==null?json.nullNode():version);
        ((ObjectNode)result.path("trip")).put("accepted_version_id",version==null?null:version.path("id").asText());
        result.putObject("business").put("authority","java").put("version_number",((Number)head(trip).get("version_number")).intValue());
        var tasks=db.queryForList("SELECT id,kind,status,execution_generation,base_version_id,target_id,error_message,created_at,updated_at FROM planning_task WHERE trip_id=? ORDER BY created_at DESC LIMIT 20",trip);
        result.set("business_tasks",json.valueToTree(tasks));
        var task=queue.latest(trip);
        if(!task.isEmpty()){
            var execution=(ObjectNode)result.path("execution");
            execution.put("task_id",(String)task.get("id")).put("task_status",(String)task.get("status"));
            if(queue.active(task))execution.put("running",true);
            if(task.get("error_message")!=null)execution.put("error",(String)task.get("error_message"));
            String visible=candidate(result);
            if(queue.suppressCandidate(task,visible)||(queue.active(task)&&visible!=null&&!Objects.equals(visible,task.get("previous_target_id")))){
                result.putNull("draft");result.putNull("proposal");result.putNull("pending_action");
            }
        }
        return result;
    }
    private String candidate(JsonNode view){
        return view.path("proposal").path("id").asText(view.path("draft").path("id").asText(null));
    }
    private void refreshTasks(String trip,JsonNode state){
        var tasks=db.queryForList("SELECT id,status,target_id,previous_target_id,kind,base_version_id FROM planning_task t WHERE trip_id=? AND status IN ('submitting','dispatch_unknown','running','awaiting_confirmation') AND NOT EXISTS (SELECT 1 FROM planning_dispatch d WHERE d.task_id=t.id)",trip);
        JsonNode candidate=!state.path("proposal").isNull()&&!state.path("proposal").isMissingNode()?state.path("proposal"):state.path("draft");
        for(var task:tasks){
            String status=(String)task.get("status"),target=(String)task.get("target_id"),error=null;
            if(!Objects.equals(task.get("base_version_id"),currentId(head(trip)))){status="stale";error="任务基于旧正式版本，结果不允许提交";}
            else if(state.path("execution").path("running").asBoolean())status="running";
            else if(!candidate.isNull()&&!candidate.isMissingNode()&&!candidate.path("id").asText().equals(task.get("previous_target_id"))){
                if(status.equals("awaiting_confirmation")&&!Objects.equals(target,candidate.path("id").asText()))status="cancelled";
                else{status="awaiting_confirmation";target=candidate.path("id").asText();}
            }else if(status.equals("awaiting_confirmation"))status="cancelled";
            else if(task.get("kind").equals("message"))status="needs_input";
            else if(List.of("clarification","requirements_confirmation").contains(state.path("pending_action").path("type").asText()))status="needs_input";
            else{status="failed";error=state.path("pending_action").path("message").asText("执行已中断或未产生候选方案，原正式版本保留");}
            db.update("UPDATE planning_task SET status=?,target_id=?,error_message=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",status,target,error,task.get("id"));
        }
    }
    private void checkBase(String trip,JsonNode expected){
        String base=expected==null||expected.isNull()||expected.isMissingNode()?null:expected.asText();
        if(!Objects.equals(currentId(head(trip)),base))throw new ApiException(409,"version_conflict","正式版本已变化，请刷新并重新审核");
    }
    private JsonNode publish(String trip,String actor,String target,JsonNode expectedBase){
        return publish(trip,actor,target,expectedBase,null,null);
    }
    private JsonNode publish(String trip,String actor,String target,JsonNode expectedBase,String collaborationId,String sessionId){
        if(queue.suppressCandidate(queue.latest(trip),target)&&!Objects.equals(target,currentId(head(trip))))
            throw new ApiException(409,"planning_interrupted","此草案未完成核验，请重新规划");
        var existing=db.queryForList("SELECT id FROM official_trip_version WHERE trip_id=? AND source_target_id=?",trip,target);
        if(!existing.isEmpty()){
            if(!existing.get(0).get("id").equals(currentId(head(trip))))throw new ApiException(409,"version_conflict","旧确认不能覆盖当前正式版本");
            return view(trip,actor);
        }
        checkBase(trip,expectedBase);
        var state=view(trip,actor);
        if(state.path("accepted_version").path("id").asText().equals(target)&&state.path("pending_action").isNull())return state;
        var ready=db.queryForList("SELECT base_version_id FROM planning_task WHERE trip_id=? AND target_id=? AND status='awaiting_confirmation'",trip,target);
        if(!ready.isEmpty()&&!Objects.equals(ready.get(0).get("base_version_id"),currentId(head(trip))))throw new ApiException(409,"version_conflict","该候选来自旧版本任务，请重新规划");
        ObjectNode request=json.createObjectNode().put("target_id",target);
        if(sessionId!=null)request.put("session_id",sessionId);
        JsonNode prepared=call("POST","/internal/trips/"+trip+"/publications/prepare",request,actor);
        checkBase(trip,prepared.path("base_version_id"));
        if(!java.time.LocalDateTime.parse(prepared.path("expires_at").asText()).isAfter(java.time.LocalDateTime.now()))throw new ApiException(409,"validation_expired","提交前核验已过期，请重试");
        ObjectNode version=((ObjectNode)prepared.path("version")).deepCopy();version.put("status","accepted");
        String publication=id("pub_");String base=currentId(head(trip));int number=version.path("version_number").asInt();
        if(number<=((Number)head(trip).get("version_number")).intValue())throw new ApiException(409,"version_conflict","候选版本号已过期");
        ObjectNode delivery=json.createObjectNode().put("publication_id",publication).put("receipt_id",prepared.path("receipt_id").asText());delivery.set("version",version);
        tx.executeWithoutResult(status->{
            int changed=db.update("UPDATE shared_trip SET current_version_id=?,version_number=? WHERE trip_id=? AND current_version_id IS NOT DISTINCT FROM ?",version.path("id").asText(),number,trip,base);
            if(changed!=1)throw new ApiException(409,"version_conflict","正式版本已被其他提交更新");
            db.update("INSERT INTO official_trip_version(id,trip_id,version_number,base_version_id,source_target_id,payload_json,published_by) VALUES(?,?,?,?,?,?,?)",version.path("id").asText(),trip,number,base,target,version.toString(),actor);
            db.update("INSERT INTO publication_delivery(id,trip_id,version_id,payload_json) VALUES(?,?,?,?)",publication,trip,version.path("id").asText(),delivery.toString());
            db.update("UPDATE planning_task SET status='completed',updated_at=CURRENT_TIMESTAMP WHERE trip_id=? AND target_id=? AND status='awaiting_confirmation'",trip,target);
            db.update("""
                INSERT INTO planning_trace_event(task_id,generation,component,phase,outcome)
                SELECT t.id,t.execution_generation,'java','published_version','completed'
                FROM planning_task t JOIN planning_dispatch d ON d.task_id=t.id
                WHERE t.trip_id=? AND t.target_id=? AND t.status='completed'
                """,trip,target);
            if(collaborationId!=null&&db.update("""
                UPDATE trip_proposal SET status='saved',
                    result_json=(result_json::jsonb || jsonb_build_object('status','saved','saved_version_id',?::text))::text
                WHERE id=? AND trip_id=? AND status='reviewing'
                """,version.path("id").asText(),collaborationId,trip)!=1)throw new ApiException(409,"proposal_changed","提案状态已变化");
            db.update("""
                UPDATE trip_proposal SET status='stale' WHERE trip_id=? AND execution_mode='isolated'
                AND status IN ('pending','failed','reviewing') AND patch_json::jsonb->>'base_version_id' IS DISTINCT FROM ?
                """,trip,version.path("id").asText());
            db.update("""
                UPDATE planning_task SET status='stale',error_message='正式版本已更新，请重新生成提案',updated_at=CURRENT_TIMESTAMP
                WHERE trip_id=? AND execution_scope IS NOT NULL AND status='awaiting_confirmation' AND base_version_id IS DISTINCT FROM ?
                """,trip,version.path("id").asText());
        });
        deliver(trip,actor);return view(trip,actor);
    }
    ResponseEntity<byte[]> queueIsolatedRevision(String trip,String proposalId,String actor,String expected,boolean rebase){
        return locked(trip,()->{
            initialize(trip,actor);deliver(trip,actor);
            var rows=db.queryForList("""
                SELECT p.patch_json FROM trip_proposal p JOIN shared_trip s ON s.trip_id=p.trip_id
                JOIN trip_invite i ON i.trip_id=p.trip_id AND i.invitee_id=p.author_id AND i.status='accepted'
                WHERE p.trip_id=? AND p.id=? AND s.owner_id=? AND p.status=?
                """,trip,proposalId,actor,expected);
            if(rows.isEmpty())throw new ApiException(409,"proposal_unavailable","提案状态或成员权限已变化");
            var patch=(ObjectNode)parse((String)rows.get(0).get("patch_json"));
            if(!"itinerary".equals(patch.path("kind").asText()))throw new ApiException(400,"invalid_kind","仅行程提案支持独立执行");
            var base=official(trip);
            if(base==null)throw new ApiException(409,"base_required","请先保存正式方案");
            String baseId=base.path("id").asText();
            if(rebase){
                var old=db.queryForList("SELECT payload_json FROM official_trip_version WHERE trip_id=? AND id=?",trip,patch.path("base_version_id").asText());
                if(old.isEmpty()||!sameRequestedDates(parse((String)old.get(0).get("payload_json")),base,patch.path("scope_day_indexes")))
                    throw new ApiException(409,"scope_changed","旅行日期已变化，请让同行人重新选择要修改的日期");
                patch.put("base_version_id",baseId).put("base_version_number",base.path("version_number").asInt());
            }else if(!baseId.equals(patch.path("base_version_id").asText())){
                db.update("UPDATE trip_proposal SET status='stale',execution_mode='isolated' WHERE trip_id=? AND id=? AND status=?",trip,proposalId,expected);
                throw new ApiException(409,"proposal_stale","正式版本已更新，请重新打开提案并基于当前版本生成");
            }
            ObjectNode payload=json.createObjectNode().put("request_id",proposalId).put("base_version_id",baseId)
                .put("instruction",patch.path("instruction").asText());
            payload.set("scope_day_indexes",patch.path("scope_day_indexes"));
            payload.set("proposal_patch",patch);
            limiter.acquire(actor);
            queue.enqueue(trip,actor,"isolated_revision",payload,baseId,null,null,expected);
            return pendingResponse(json.createObjectNode().put("status","planning").put("task_status","queued"));
        });
    }
    private boolean sameRequestedDates(JsonNode old,JsonNode current,JsonNode scope){
        for(JsonNode index:scope){
            String date=old.path("days").path(index.asInt()).path("date").asText(null);
            if(date==null||!date.equals(current.path("days").path(index.asInt()).path("date").asText(null)))return false;
        }
        return true;
    }
    ResponseEntity<byte[]> publishIsolatedRevision(String trip,String proposalId,String actor,String target,String base){
        return locked(trip,()->{
            initialize(trip,actor);deliver(trip,actor);
            var rows=db.queryForList("""
                SELECT p.execution_mode,p.status,p.result_json, s.owner_id,
                    EXISTS(SELECT 1 FROM trip_invite i WHERE i.trip_id=p.trip_id AND i.invitee_id=p.author_id AND i.status='accepted') AS member
                FROM trip_proposal p JOIN shared_trip s ON s.trip_id=p.trip_id WHERE p.trip_id=? AND p.id=?
                """,trip,proposalId);
            if(rows.isEmpty()||!actor.equals(rows.get(0).get("owner_id")))throw new ApiException(404,"proposal_missing","提案不存在");
            var row=rows.get(0);
            if(!"isolated".equals(row.get("execution_mode"))||row.get("result_json")==null)throw new ApiException(409,"proposal_not_ready","提案尚未生成或已变化");
            var result=parse((String)row.get("result_json"));
            if(!Objects.equals(result.path("target_id").asText(null),target)||
                !Objects.equals(result.path("base_version_id").asText(null),base))
                throw new ApiException(409,"proposal_changed","候选已变化，请查看最新差异后确认");
            if("saved".equals(row.get("status"))&&Objects.equals(currentId(head(trip)),result.path("saved_version_id").asText(null)))return response(view(trip,actor));
            if(!"reviewing".equals(row.get("status")))throw new ApiException(409,"proposal_stale","提案已过期或不再等待确认");
            if(!Boolean.TRUE.equals(row.get("member")))throw new ApiException(409,"proposal_unavailable","提案作者已不在旅行中");
            if(queue.active(queue.latest(trip)))throw new ApiException(409,"trip_running","请等待旅行主任务结束再保存提案");
            return response(publish(trip,actor,target,json.getNodeFactory().textNode(base),proposalId,result.path("session_id").asText()));
        });
    }
    Map<String,String> discardIsolatedRevision(String trip,String proposalId,String actor,String target){
        return locked(trip,()->{
            tx.executeWithoutResult(status->{
                int changed=db.update("""
                    UPDATE trip_proposal SET status='cancelled' WHERE trip_id=? AND id=? AND execution_mode='isolated'
                    AND status IN ('reviewing','stale') AND result_json::jsonb->>'target_id'=?
                    AND EXISTS(SELECT 1 FROM shared_trip WHERE trip_id=? AND owner_id=?)
                    """,trip,proposalId,target,trip,actor);
                if(changed!=1)throw new ApiException(409,"proposal_changed","提案状态已变化，请刷新");
                db.update("UPDATE planning_task SET status='cancelled',updated_at=CURRENT_TIMESTAMP WHERE trip_id=? AND execution_scope=? AND target_id=? AND status='awaiting_confirmation'",
                    trip,proposalId,target);
            });
            return Map.of("status","cancelled");
        });
    }
    Map<String,String> cancelIsolatedRevision(String trip,String proposalId,String taskId){
        return locked(trip,()->Map.of("status",queue.cancel(trip,taskId,proposalId)));
    }
    public ResponseEntity<byte[]> handle(String method,String target,byte[] data,String contentType,String actor){
        return handle(method,target,data,contentType,actor,null,null);
    }
    boolean queueEnabled(){return queue.enabled;}
    ResponseEntity<byte[]> handle(String method,String target,byte[] data,String contentType,String actor,String idempotencyKey,String expectedRevisionStatus){
        String path=target.split("\\?",2)[0];String[] segments=path.split("/");
        if(segments.length<4||!segments[2].equals("trips"))return python.call(method,target,data,contentType,actor);
        String trip=segments[3];String suffix=path.substring(("/api/trips/"+trip).length());
        return locked(trip,()->{
            initialize(trip,actor);deliver(trip,actor);
            if(method.equals("GET")&&suffix.isEmpty())return response(view(trip,actor));
            if(method.equals("GET")&&suffix.equals("/versions"))return response(json.valueToTree(db.queryForList("SELECT id,version_number,base_version_id,source_target_id,published_by,created_at FROM official_trip_version WHERE trip_id=? ORDER BY version_number",trip)));
            if(method.equals("GET")&&suffix.equals("/tasks"))return response(json.valueToTree(db.queryForList("SELECT id,kind,status,execution_generation,base_version_id,target_id,error_message,created_at,updated_at FROM planning_task WHERE trip_id=? ORDER BY created_at DESC",trip)));
            if(method.equals("GET")&&suffix.startsWith("/collaboration-revisions/")){
                var revision=queue.revisionStatus(trip,suffix.substring("/collaboration-revisions/".length()),json);
                if(revision!=null)return response(revision);
            }
            JsonNode body=contentType!=null&&contentType.startsWith("application/json")&&data.length>0?parse(data):json.createObjectNode();
            Map<String,Object> active=queue.latest(trip);
            String queueKind=queue.enabled?queuedKind(method,suffix,body):null;
            if(queueKind!=null&&queue.idempotentTask(trip,actor,queueKind,body,idempotencyKey)!=null)return response(view(trip,actor));
            if(!method.equals("GET")&&queue.active(active)){
                if(method.equals("POST")&&suffix.equals("/cancel")){
                    String taskId=body.path("task_id").asText(null);
                    if(!Objects.equals(taskId,active.get("id")))throw new ApiException(409,"task_changed","请选择当前任务再取消");
                    String cancelled=queue.cancel(trip,taskId,null);
                    return cancelled.equals("cancelling")?pendingResponse(view(trip,actor)):response(view(trip,actor));
                }
                if(method.equals("POST")&&suffix.equals("/plan")&&"plan".equals(active.get("kind")))return pendingResponse(view(trip,actor));
                throw new ApiException(409,"trip_running","当前旅行有排队或执行中的请求，请等待完成后再修改");
            }
            if(method.equals("POST")&&suffix.equals("/cancel")&&body.has("task_id"))
                throw new ApiException(409,"task_changed","任务已结束，请刷新");
            if(method.equals("POST")&&suffix.equals("/save")){
                if(!body.has("base_version_id"))throw new ApiException(400,"base_required","确认保存需携带所查看的基础版本");
                String candidate=body.path("target_id").asText();if(candidate.isBlank())throw new ApiException(400,"target_required","请选择当前候选方案");
                return response(publish(trip,actor,candidate,body.path("base_version_id")));
            }
            if(method.equals("POST")&&suffix.equals("/respond")&&List.of("accept","confirm").contains(body.path("action").asText())){
                var state=view(trip,actor);String kind=state.path("pending_action").path("type").asText();
                if(List.of("plan_confirmation","proposal_confirmation").contains(kind)){
                    if(!body.has("target_id")||!body.has("base_version_id"))throw new ApiException(400,"confirmation_target_required","确认需要指定候选与基础版本，请使用确认保存入口");
                    return response(publish(trip,actor,body.path("target_id").asText(),body.path("base_version_id")));
                }
            }
            if(method.equals("POST")&&suffix.equals("/export")){
                var state=view(trip,actor);String candidate=body.path("target_id").asText();
                if(!state.path("accepted_version").path("id").asText().equals(candidate)||!state.path("proposal").isNull()||!state.path("draft").isNull()){
                    JsonNode published=publish(trip,actor,candidate,state.path("accepted_version").path("id"));
                    ((ObjectNode)body).put("target_id",published.path("accepted_version").path("id").asText());
                }
                return python.call(method,target,bytes(body),contentType,actor);
            }
            if(queueKind!=null){
                var state=view(trip,actor);
                if(state.path("execution").path("running").asBoolean())throw new ApiException(409,"trip_running","当前旅行正在规划");
                if(queueKind.equals("message")&&(!body.path("message").isTextual()||body.path("message").asText().isBlank()))
                    throw new ApiException(422,"invalid_message","消息不能为空");
                if(queueKind.equals("revision"))checkBase(trip,body.path("base_version_id"));
                limiter.acquire(actor);
                queue.enqueue(trip,actor,queueKind,body,currentId(head(trip)),candidate(state),idempotencyKey,expectedRevisionStatus);
                if(queueKind.equals("revision"))return pendingResponse(json.createObjectNode().put("status","planning").put("task_status","queued"));
                return pendingResponse(view(trip,actor));
            }
            boolean planning=method.equals("POST")&&(suffix.equals("/plan")||suffix.equals("/collaboration-revisions")||suffix.equals("/messages")||(suffix.equals("/respond")&&body.path("action").asText().equals("confirm")));
            String task=null;
            if(planning){
                var state=view(trip,actor);
                if(state.path("execution").path("running").asBoolean()&&!suffix.equals("/messages"))return response(state);
                if(state.path("execution").path("running").asBoolean()){limiter.acquire(actor);return python.call(method,target,data,contentType,actor);}
                task=suffix.equals("/collaboration-revisions")?body.path("request_id").asText():id("task_");
                if(task.isBlank()||task.length()>100)throw new ApiException(400,"invalid_task_id","任务编号不合法");
                String fingerprint;
                try{fingerprint=java.util.HexFormat.of().formatHex(java.security.MessageDigest.getInstance("SHA-256").digest(data));}catch(Exception e){throw new IllegalStateException(e);}
                var existing=db.queryForList("SELECT request_fingerprint,status FROM planning_task WHERE id=?",task);
                if(!existing.isEmpty()&&!existing.get(0).get("request_fingerprint").equals(fingerprint))throw new ApiException(409,"idempotency_conflict","任务编号已用于不同请求");
                if(!existing.isEmpty()&&!existing.get(0).get("status").equals("failed")){
                    if(suffix.equals("/collaboration-revisions"))return response(call("GET","/api/trips/"+trip+"/collaboration-revisions/"+task,null,actor));
                    return response(state);
                }
                limiter.acquire(actor);
                db.update("UPDATE planning_task SET status='cancelled',updated_at=CURRENT_TIMESTAMP WHERE trip_id=? AND execution_scope IS NULL AND status='awaiting_confirmation'",trip);
                JsonNode previous=!state.path("proposal").isNull()&&!state.path("proposal").isMissingNode()?state.path("proposal"):state.path("draft");
                String previousTarget=previous.isNull()||previous.isMissingNode()?null:previous.path("id").asText();
                db.update("INSERT INTO planning_task(id,trip_id,actor_id,kind,base_version_id,request_fingerprint,previous_target_id,status) VALUES(?,?,?,?,?,?,?,'submitting') ON CONFLICT(id) DO UPDATE SET status='submitting',error_message=NULL,previous_target_id=excluded.previous_target_id,updated_at=CURRENT_TIMESTAMP WHERE planning_task.status='failed'",task,trip,actor,suffix.equals("/messages")?"message":suffix.equals("/collaboration-revisions")?"revision":"plan",currentId(head(trip)),fingerprint,previousTarget);
            }
            try{
                var result=python.call(method,target,data,contentType,actor);
                if(result.getStatusCode().is2xxSuccessful()&&method.equals("POST")&&(suffix.equals("/cancel")||
                    (suffix.equals("/respond")&&body.path("action").asText().equals("cancel"))))
                    db.update("UPDATE planning_task SET status='cancelled',updated_at=CURRENT_TIMESTAMP WHERE trip_id=? AND execution_scope IS NULL AND status='awaiting_confirmation'",trip);
                if(task!=null){
                    if(result.getStatusCode().is2xxSuccessful()){db.update("UPDATE planning_task SET status='running',updated_at=CURRENT_TIMESTAMP WHERE id=? AND status='submitting'",task);refreshTasks(trip,call("GET","/api/trips/"+trip,null,actor));}
                    else db.update("UPDATE planning_task SET status='failed',error_message=?,updated_at=CURRENT_TIMESTAMP WHERE id=?","规划请求未被接受",task);
                }
                return result;
            }catch(RuntimeException e){if(task!=null)db.update("UPDATE planning_task SET status='dispatch_unknown',error_message=?,updated_at=CURRENT_TIMESTAMP WHERE id=?","提交结果待核对，请读取任务状态，不自动重复派发",task);throw e;}
        });
    }
    private ResponseEntity<byte[]> pendingResponse(JsonNode node){
        return ResponseEntity.accepted().contentType(MediaType.APPLICATION_JSON).body(bytes(node));
    }
    private String queuedKind(String method,String suffix,JsonNode body){
        if(method.equals("PATCH")&&suffix.equals("/requirements")&&body.path("continue_run").asBoolean())return "requirements";
        if(!method.equals("POST"))return null;
        return switch(suffix){
            case "/plan" -> "plan";
            case "/messages" -> "message";
            case "/collaboration-revisions" -> "revision";
            case "/respond" -> body.path("action").asText().equals("confirm")?"confirm":null;
            default -> null;
        };
    }
}
