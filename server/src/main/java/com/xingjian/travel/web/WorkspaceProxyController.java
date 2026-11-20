package com.xingjian.travel.web;

import java.security.Principal;
import jakarta.servlet.http.HttpServletRequest;
import org.springframework.web.bind.annotation.*;
import org.springframework.http.*;
import com.xingjian.travel.internal.ApiException;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.springframework.jdbc.core.JdbcTemplate;

/** Public identity boundary; Java services own business state. */
@RestController
public class WorkspaceProxyController {
    private final PythonWorkspaceClient python; private final TripBusinessService business;
    private final JdbcTemplate db; private final ObjectMapper json;
    private final PlanningTrace trace;
    private final com.xingjian.travel.redis.PlanningRateLimiter limiter;
    public WorkspaceProxyController(PythonWorkspaceClient python,TripBusinessService business,JdbcTemplate db,ObjectMapper json,com.xingjian.travel.redis.PlanningRateLimiter limiter,PlanningTrace trace){this.python=python;this.business=business;this.db=db;this.json=json;this.limiter=limiter;this.trace=trace;}
    @GetMapping("/api/trips/{trip}/tasks/{task}/trace")
    public ResponseEntity<java.util.Map<String,Object>> trace(@PathVariable String trip,@PathVariable String task,Principal principal){
        if(!Boolean.TRUE.equals(db.queryForObject("SELECT EXISTS(SELECT 1 FROM shared_trip WHERE trip_id=? AND owner_id=?)",
            Boolean.class,trip,principal.getName())))throw new ApiException(404,"task_missing","规划任务不存在");
        return ResponseEntity.ok().cacheControl(CacheControl.noStore()).body(trace.read(trip,task));
    }
    @RequestMapping(value={"/api/trips","/api/trips/**","/api/memory","/api/memory/**","/api/config","/api/agents","/api/demo/guide","/api/map/image"},method={RequestMethod.GET,RequestMethod.POST,RequestMethod.PUT,RequestMethod.PATCH,RequestMethod.DELETE})
    public ResponseEntity<byte[]> forward(HttpServletRequest request,Principal principal,@RequestBody(required=false) byte[] body){
        byte[] data=body==null?new byte[0]:body;
        String target=request.getRequestURI()+(request.getQueryString()==null?"":"?"+request.getQueryString());
        String actor=principal.getName();
        if(target.startsWith("/api/trips/")){
            String trip=target.substring(11).split("[/?]",2)[0];
            var rows=db.query("SELECT owner_id FROM shared_trip WHERE trip_id=?",(rs,n)->rs.getString(1),trip);
            if(rows.isEmpty())throw new ApiException(404,"trip_missing","旅行不存在");
            if(!rows.get(0).equals(actor)){
                boolean member=!db.query("SELECT 1 FROM trip_invite WHERE trip_id=? AND invitee_id=? AND status='accepted'",(rs,n)->rs.getInt(1),trip,actor).isEmpty();
                if(!member||!request.getMethod().equals("GET"))throw new ApiException(403,"trip_read_only","同行人只能查看行程并提交修改提案");
                actor=rows.get(0);
            }
        }
        if(request.getMethod().equals("POST")&&target.equals("/api/trips"))limiter.acquire(actor);
        var result=business.handle(request.getMethod(),target,data,request.getContentType(),actor,request.getHeader("Idempotency-Key"),null);
        if(request.getMethod().equals("POST")&&target.equals("/api/trips")&&result.getStatusCode().is2xxSuccessful()){
            try{var trip=json.readTree(result.getBody()).path("trip");db.update("INSERT INTO shared_trip(trip_id,owner_id,title) VALUES(?,?,?)",trip.path("id").asText(),actor,trip.path("title").asText("新的旅行"));}
            catch(Exception e){throw new IllegalStateException("行程已创建，但协作登记失败",e);}
        }
        return result;
    }
    public ResponseEntity<byte[]> forwardAs(String method,String target,byte[] data,String contentType,String actor){return python.call(method,target,data,contentType,actor);}
    boolean queueEnabled(){return business.queueEnabled();}
    ResponseEntity<byte[]> queueRevision(String trip,byte[] data,String actor,String previous){
        return business.handle("POST","/api/trips/"+trip+"/collaboration-revisions",data,"application/json",actor,null,previous);
    }
    ResponseEntity<byte[]> queueIsolatedRevision(String trip,String proposalId,String actor,String previous,boolean rebase){
        return business.queueIsolatedRevision(trip,proposalId,actor,previous,rebase);
    }
    ResponseEntity<byte[]> publishIsolatedRevision(String trip,String proposalId,String actor,String target,String base){
        return business.publishIsolatedRevision(trip,proposalId,actor,target,base);
    }
    java.util.Map<String,String> discardIsolatedRevision(String trip,String proposalId,String actor,String target){
        return business.discardIsolatedRevision(trip,proposalId,actor,target);
    }
    java.util.Map<String,String> cancelIsolatedRevision(String trip,String proposalId,String taskId){
        return business.cancelIsolatedRevision(trip,proposalId,taskId);
    }
    public ResponseEntity<byte[]> executePlanning(String method,String target,byte[] data,String contentType,String actor){return business.handle(method,target,data,contentType,actor);}
    public void synchronize(String trip,String actor){business.handle("GET","/api/trips/"+trip,new byte[0],null,actor);}
}
