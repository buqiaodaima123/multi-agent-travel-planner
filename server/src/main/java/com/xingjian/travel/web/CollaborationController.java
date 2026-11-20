package com.xingjian.travel.web;

import java.security.Principal;
import java.nio.charset.StandardCharsets;
import java.util.*;
import com.fasterxml.jackson.databind.*;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.*;
import com.xingjian.travel.internal.ApiException;

@RestController
@RequestMapping("/api/collab")
public class CollaborationController {
    private final JdbcTemplate db; private final WorkspaceProxyController proxy; private final ObjectMapper json;
    public CollaborationController(JdbcTemplate db,WorkspaceProxyController proxy,ObjectMapper json){this.db=db;this.proxy=proxy;this.json=json;}
    public record Invite(String username) {}
    public record Proposal(String note,JsonNode requirements,String kind,List<Integer> scopeDayIndexes,String baseVersionId) {}
    public record Confirmation(String targetId,String baseVersionId) {}
    public record CancelTask(String taskId) {}
    private String owner(String trip){return db.query("SELECT owner_id FROM shared_trip WHERE trip_id=?",(rs,n)->rs.getString(1),trip).stream().findFirst().orElseThrow(()->new ApiException(404,"trip_missing","找不到这段旅行"));}
    private void requireOwner(String trip,String actor){if(!owner(trip).equals(actor))throw new ApiException(403,"owner_required","只有创建者可以操作");}
    private void requireMember(String trip,String actor){if(db.query("SELECT 1 FROM trip_invite WHERE trip_id=? AND invitee_id=? AND status='accepted'",(rs,n)->rs.getInt(1),trip,actor).isEmpty())throw new ApiException(403,"member_required","请先接受邀请");}
    private JsonNode view(String trip,String actor){
        try {var response=proxy.executePlanning("GET","/api/trips/"+trip,new byte[0],null,actor);if(!response.getStatusCode().is2xxSuccessful())throw new ApiException(409,"trip_unavailable","无法读取当前行程");return json.readTree(response.getBody());}
        catch(ApiException e){throw e;}catch(Exception e){throw new IllegalStateException(e);}
    }
    private String revision(JsonNode state){
        try {
            var snapshot=json.createObjectNode();
            for(String key:List.of("requirements","accepted_version","draft","proposal","pending_action"))snapshot.set(key,state.path(key));
            return java.util.HexFormat.of().formatHex(java.security.MessageDigest.getInstance("SHA-256").digest(snapshot.toString().getBytes(StandardCharsets.UTF_8)));
        }catch(Exception e){throw new IllegalStateException(e);}
    }
    @GetMapping("/trips") public List<Map<String,Object>> trips(Principal principal){return db.query("SELECT s.trip_id,s.title,u.username AS owner_name FROM shared_trip s JOIN trip_invite i ON i.trip_id=s.trip_id JOIN app_user u ON u.id=s.owner_id WHERE i.invitee_id=? AND i.status='accepted'",(rs,n)->Map.<String,Object>of("id",rs.getString("trip_id"),"title",rs.getString("title"),"owner",rs.getString("owner_name")),principal.getName());}
    @GetMapping("/invites") public List<Map<String,Object>> invites(Principal principal){return db.query("SELECT i.id,s.trip_id,s.title,u.username FROM trip_invite i JOIN shared_trip s ON s.trip_id=i.trip_id JOIN app_user u ON u.id=s.owner_id WHERE i.invitee_id=? AND i.status='pending'",(rs,n)->Map.<String,Object>of("id",rs.getString(1),"tripId",rs.getString(2),"title",rs.getString(3),"from",rs.getString(4)),principal.getName());}
    @PostMapping("/trips/{trip}/invites") public Map<String,String> invite(@PathVariable String trip,@RequestBody Invite input,Principal principal){
        requireOwner(trip,principal.getName());String invitee=db.query("SELECT id FROM app_user WHERE username=?",(rs,n)->rs.getString(1),input.username()).stream().findFirst().orElseThrow(()->new ApiException(404,"user_missing","找不到这个用户"));
        if(invitee.equals(principal.getName()))throw new ApiException(400,"self_invite","不能邀请自己");
        String id="inv_"+UUID.randomUUID().toString().replace("-","");
        db.update("INSERT INTO trip_invite(id,trip_id,invitee_id,status) VALUES(?,?,?,'pending') ON CONFLICT(trip_id,invitee_id) DO UPDATE SET status='pending'",id,trip,invitee);
        return Map.of("status","pending");
    }
    @PostMapping("/invites/{id}/accept") public Map<String,String> accept(@PathVariable String id,Principal principal){int count=db.update("UPDATE trip_invite SET status='accepted' WHERE id=? AND invitee_id=? AND status='pending'",id,principal.getName());if(count==0)throw new ApiException(404,"invite_missing","邀请不存在或已处理");return Map.of("status","accepted");}
    @GetMapping("/trips/{trip}/members") public List<Map<String,String>> members(@PathVariable String trip,Principal principal){String actor=principal.getName();if(!owner(trip).equals(actor))requireMember(trip,actor);return db.query("SELECT u.username,i.status FROM trip_invite i JOIN app_user u ON u.id=i.invitee_id WHERE i.trip_id=?",(rs,n)->Map.of("username",rs.getString(1),"status",rs.getString(2)),trip);}
    @GetMapping("/trips/{trip}/proposals") public List<Map<String,Object>> proposals(@PathVariable String trip,Principal principal){
        String actor=principal.getName(),creator=owner(trip);if(!creator.equals(actor))requireMember(trip,actor);
        proxy.synchronize(trip,creator);
        var rows=db.query("""
            SELECT p.id,u.username,p.note,p.patch_json,p.status,p.base_revision,p.result_json,p.execution_mode,p.stale_result_json,
                t.status,t.id
            FROM trip_proposal p JOIN app_user u ON u.id=p.author_id
                LEFT JOIN LATERAL (SELECT status,id FROM planning_task WHERE execution_scope=p.id ORDER BY created_at DESC,id DESC LIMIT 1) t ON TRUE
            WHERE p.trip_id=? ORDER BY p.created_at DESC,p.id
            """,(rs,n)->{
            Map<String,Object> row=new LinkedHashMap<>();row.put("id",rs.getString(1));row.put("author",rs.getString(2));row.put("note",rs.getString(3));row.put("requirements",rs.getString(4));row.put("status",rs.getString(5));row.put("baseRevision",rs.getString(6));row.put("result",rs.getString(7));
            row.put("isolated","isolated".equals(rs.getString(8)));row.put("previousResult",rs.getString(9));row.put("taskStatus",rs.getString(10));row.put("taskId",rs.getString(11));return row;
        },trip);
        for(var row:rows){
            JsonNode patch=parse((String)row.get("requirements"));row.put("kind",patch.path("kind").asText("budget"));row.put("request",patch);
            if(Boolean.TRUE.equals(row.get("isolated"))){
                if(row.get("previousResult") instanceof String previous)row.put("previousResult",parse(previous));
            }else if(patch.path("kind").asText().equals("itinerary")&&List.of("planning","reviewing","applying","failed").contains(row.get("status"))){
                try{var result=proxy.executePlanning("GET","/api/trips/"+trip+"/collaboration-revisions/"+row.get("id"),new byte[0],null,creator);
                    if(result.getStatusCode().is2xxSuccessful()){var state=parse(new String(result.getBody(),StandardCharsets.UTF_8));String previous=(String)row.get("status");row.put("status",state.path("status").asText());row.put("result",state);db.update("UPDATE trip_proposal SET status=?,result_json=? WHERE id=? AND status=?",row.get("status"),state.toString(),row.get("id"),previous);}
                }catch(RuntimeException e){row.put("syncError","暂未读取执行结果，请稍后刷新");}
            }
            if(row.get("result") instanceof String text)row.put("result",parse(text));
        }
        return rows;
    }
    private JsonNode parse(String text){try{return json.readTree(text);}catch(Exception e){throw new IllegalStateException(e);}}
    @PostMapping("/trips/{trip}/proposals") public Map<String,String> propose(@PathVariable String trip,@RequestBody Proposal input,Principal principal){
        requireMember(trip,principal.getName());
        String note=input.note()==null?"":input.note().trim();if(note.isEmpty()||note.length()>500)throw new ApiException(400,"invalid_note","请填写500字以内的修改说明");
        var current=view(trip,owner(trip));JsonNode patch;
        if("itinerary".equals(input.kind())){
            var base=current.path("accepted_version");
            if(base.isMissingNode()||base.isNull()||!base.path("id").asText().equals(input.baseVersionId()))throw new ApiException(409,"version_changed","请基于当前已保存版本提出修改");
            if(!proxy.queueEnabled()&&(current.path("execution").path("running").asBoolean()||!current.path("pending_action").isNull()||current.path("condition_updates").path("count").asInt()>0))throw new ApiException(409,"trip_busy","请等待创建者处理当前修改后再提议");
            var scope=input.scopeDayIndexes();int days=base.path("days").size();
            if(scope==null||scope.isEmpty()||scope.stream().anyMatch(i->i==null||i<0||i>=days))throw new ApiException(400,"scope_required","请明确选择要修改的日期");
            var p=json.createObjectNode();p.put("kind","itinerary");p.put("base_version_id",input.baseVersionId());p.set("scope_day_indexes",json.valueToTree(scope.stream().distinct().sorted().toList()));p.put("instruction",note);p.put("preserve_locked",true);p.put("base_version_number",base.path("version_number").asInt());patch=p;
        }else{
            if(input.kind()!=null&&!"budget".equals(input.kind()))throw new ApiException(400,"invalid_kind","不支持的提案类型");
            if(input.requirements()==null||!input.requirements().isObject())throw new ApiException(400,"empty_patch","请填写预算建议");
            var budget=input.requirements().path("budget");if(input.requirements().size()!=1||!budget.isNumber()||!Double.isFinite(budget.asDouble())||budget.asDouble()<=0)throw new ApiException(400,"invalid_patch","请填写大于0的预算");patch=input.requirements();
        }
        String revision=revision(current);String id="cp_"+UUID.randomUUID().toString().replace("-","");
        if(proxy.queueEnabled()&&"itinerary".equals(input.kind())){
            int inserted=db.update("""
                INSERT INTO trip_proposal(id,trip_id,author_id,base_revision,note,patch_json,execution_mode)
                SELECT ?,trip_id,?,?,?,?,'isolated' FROM shared_trip WHERE trip_id=? AND current_version_id=? FOR SHARE
                """,id,principal.getName(),revision,note,patch.toString(),trip,input.baseVersionId());
            if(inserted!=1)throw new ApiException(409,"version_changed","正式版本已更新，请刷新后再提交");
        }else db.update("INSERT INTO trip_proposal(id,trip_id,author_id,base_revision,note,patch_json) VALUES(?,?,?,?,?,?)",id,trip,principal.getName(),revision,note,patch.toString());
        return Map.of("id",id,"status","pending");
    }
    @PostMapping("/trips/{trip}/proposals/{id}/approve") public ResponseEntity<byte[]> approve(@PathVariable String trip,@PathVariable String id,Principal principal){
        requireOwner(trip,principal.getName());var rows=db.query("SELECT base_revision,patch_json FROM trip_proposal WHERE id=? AND trip_id=? AND status='pending'",(rs,n)->Map.of("revision",rs.getString(1),"patch",rs.getString(2)),id,trip);if(rows.isEmpty())throw new ApiException(404,"proposal_missing","提案不存在或已处理");
        var proposal=rows.get(0);
        JsonNode patch=parse(proposal.get("patch"));
        if(proxy.queueEnabled()&&"itinerary".equals(patch.path("kind").asText()))return proxy.queueIsolatedRevision(trip,id,principal.getName(),"pending",false);
        var current=view(trip,principal.getName());
        if(current.path("execution").path("running").asBoolean())throw new ApiException(409,"trip_running","正在规划，请完成后再采纳建议");
        if(!revision(current).equals(proposal.get("revision")))throw new ApiException(409,"proposal_stale","行程已变化，请让同行人重新提交提案");
        if(patch.path("kind").asText().equals("itinerary"))return startRevision(trip,id,principal.getName(),patch,"pending");
        int claimed=db.update("UPDATE trip_proposal SET status='applying' WHERE id=? AND status='pending'",id);if(claimed==0)throw new ApiException(409,"proposal_busy","提案已在处理");
        try {byte[] body=("{\"requirements\":"+proposal.get("patch")+",\"continue_run\":false}").getBytes(StandardCharsets.UTF_8);var result=proxy.executePlanning("PATCH","/api/trips/"+trip+"/requirements",body,"application/json",principal.getName());db.update("UPDATE trip_proposal SET status=? WHERE id=?",result.getStatusCode().is2xxSuccessful()?"approved":"pending",id);return result;}
        catch(RuntimeException e){db.update("UPDATE trip_proposal SET status='pending' WHERE id=?",id);throw e;}
    }
    private ResponseEntity<byte[]> startRevision(String trip,String id,String actor,JsonNode patch,String expectedStatus){
        var body=json.createObjectNode();body.put("request_id",id);body.put("base_version_id",patch.path("base_version_id").asText());body.set("scope_day_indexes",patch.path("scope_day_indexes"));body.put("instruction",patch.path("instruction").asText());
        if(proxy.queueEnabled())return proxy.queueRevision(trip,body.toString().getBytes(StandardCharsets.UTF_8),actor,expectedStatus);
        if(db.update("UPDATE trip_proposal SET status='applying' WHERE id=? AND status=?",id,expectedStatus)==0)throw new ApiException(409,"proposal_busy","提案已经在处理");
        try{
            var response=proxy.executePlanning("POST","/api/trips/"+trip+"/collaboration-revisions",body.toString().getBytes(StandardCharsets.UTF_8),"application/json",actor);
            if(response.getStatusCode().is2xxSuccessful()){var result=parse(new String(response.getBody(),StandardCharsets.UTF_8));db.update("UPDATE trip_proposal SET status=?,result_json=? WHERE id=?",result.path("status").asText("planning"),result.toString(),id);}
            else db.update("UPDATE trip_proposal SET status=? WHERE id=?",expectedStatus,id);
            return response;
        }catch(RuntimeException e){
            if(e instanceof ApiException api && Set.of("planning_rate_limited","rate_limit_unavailable").contains(api.code()))
                db.update("UPDATE trip_proposal SET status=? WHERE id=?",expectedStatus,id);
            else db.update("UPDATE trip_proposal SET status='failed',result_json=? WHERE id=?","{\"error\":\"执行请求未完成，请刷新状态后重试\"}",id);
            throw e;
        }
    }
    @PostMapping("/trips/{trip}/proposals/{id}/retry") public ResponseEntity<byte[]> retry(@PathVariable String trip,@PathVariable String id,Principal principal){
        requireOwner(trip,principal.getName());var rows=db.query("SELECT patch_json FROM trip_proposal WHERE id=? AND trip_id=? AND status='failed'",(rs,n)->rs.getString(1),id,trip);if(rows.isEmpty())throw new ApiException(409,"not_retryable","只有执行失败的提案可以重试");
        JsonNode patch=parse(rows.get(0));if(!patch.path("kind").asText().equals("itinerary"))throw new ApiException(400,"not_retryable","该提案不支持重新规划");
        if(proxy.queueEnabled())return proxy.queueIsolatedRevision(trip,id,principal.getName(),"failed",false);
        return startRevision(trip,id,principal.getName(),patch,"failed");
    }
    @PostMapping("/trips/{trip}/proposals/{id}/rebase") public ResponseEntity<byte[]> rebase(@PathVariable String trip,@PathVariable String id,Principal principal){
        requireOwner(trip,principal.getName());
        if(!proxy.queueEnabled())throw new ApiException(409,"queue_required","重新生成提案需要启用规划队列");
        return proxy.queueIsolatedRevision(trip,id,principal.getName(),"stale",true);
    }
    @PostMapping("/trips/{trip}/proposals/{id}/confirm") public ResponseEntity<byte[]> confirm(@PathVariable String trip,@PathVariable String id,@RequestBody Confirmation input,Principal principal){
        requireOwner(trip,principal.getName());
        if(input.targetId()==null||input.targetId().isBlank()||input.baseVersionId()==null||input.baseVersionId().isBlank())
            throw new ApiException(400,"confirmation_target_required","请选择当前提案候选与基准版本");
        return proxy.publishIsolatedRevision(trip,id,principal.getName(),input.targetId(),input.baseVersionId());
    }
    @PostMapping("/trips/{trip}/proposals/{id}/discard") public Map<String,String> discard(@PathVariable String trip,@PathVariable String id,@RequestBody Confirmation input,Principal principal){
        requireOwner(trip,principal.getName());
        if(input.targetId()==null||input.targetId().isBlank())throw new ApiException(400,"confirmation_target_required","请选择要放弃的候选方案");
        return proxy.discardIsolatedRevision(trip,id,principal.getName(),input.targetId());
    }
    @PostMapping("/trips/{trip}/proposals/{id}/cancel") public Map<String,String> cancel(@PathVariable String trip,@PathVariable String id,@RequestBody CancelTask input,Principal principal){
        requireOwner(trip,principal.getName());
        if(input.taskId()==null||input.taskId().isBlank())throw new ApiException(400,"task_required","请选择要取消的任务");
        return proxy.cancelIsolatedRevision(trip,id,input.taskId());
    }
    @PostMapping("/trips/{trip}/proposals/{id}/reject") public Map<String,String> reject(@PathVariable String trip,@PathVariable String id,Principal principal){requireOwner(trip,principal.getName());if(db.update("UPDATE trip_proposal SET status='rejected' WHERE id=? AND trip_id=? AND status='pending'",id,trip)==0)throw new ApiException(404,"proposal_missing","提案不存在或已处理");return Map.of("status","rejected");}
}
