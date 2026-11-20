package com.xingjian.travel.internal;

import java.util.*;
import java.nio.charset.StandardCharsets;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.SerializationFeature;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Service;

/** Durable ownership and state for the compatibility task API. Python only executes. */
@Service
public class AgentRunLedger {
    private final JdbcTemplate db;private final ObjectMapper json;
    public AgentRunLedger(JdbcTemplate db,ObjectMapper json){this.db=db;this.json=json;}
    private String encode(Object value){try{return json.writeValueAsString(value);}catch(Exception e){throw new IllegalStateException(e);}}
    private AgentRunView decode(String value){try{return json.readValue(value,AgentRunView.class);}catch(Exception e){throw new IllegalStateException(e);}}
    public AgentRunView reserve(String actor,String run,StartRunRequest request){
        return reserve(actor,run,request,()->{});
    }
    public AgentRunView reserve(String actor,String run,StartRunRequest request,Runnable beforeInsert){
        String fingerprint;
        try{
            Object canonical=json.convertValue(request,Object.class);
            String body=json.writer().with(SerializationFeature.ORDER_MAP_ENTRIES_BY_KEYS).writeValueAsString(canonical);
            fingerprint=HexFormat.of().formatHex(java.security.MessageDigest.getInstance("SHA-256").digest(body.getBytes(StandardCharsets.UTF_8)));
        }catch(Exception e){throw new IllegalStateException(e);}
        var previous=db.queryForList("SELECT actor_id,request_fingerprint,snapshot_json FROM agent_run_ledger WHERE run_id=?",run);
        if(!previous.isEmpty()){
            var row=previous.get(0);
            if(!actor.equals(row.get("actor_id")))throw new ApiException(404,"run_missing","任务不存在");
            if(!fingerprint.equals(row.get("request_fingerprint")))throw new ApiException(409,"idempotency_conflict","同一幂等键不能提交不同的任务内容");
            return decode((String)row.get("snapshot_json"));
        }
        beforeInsert.run();
        var initial=new AgentRunView(run,actor,request.tripId(),"queued","dispatch",null,java.time.Instant.now().toString(),null,null,Map.of("running",false),null);
        int inserted=db.update("INSERT INTO agent_run_ledger(run_id,actor_id,request_fingerprint,snapshot_json) VALUES(?,?,?,?) ON CONFLICT(run_id) DO NOTHING",run,actor,fingerprint,encode(initial));
        if(inserted==1)return null;
        var row=db.queryForMap("SELECT actor_id,request_fingerprint,snapshot_json FROM agent_run_ledger WHERE run_id=?",run);
        if(!actor.equals(row.get("actor_id")))throw new ApiException(404,"run_missing","任务不存在");
        if(!fingerprint.equals(row.get("request_fingerprint")))throw new ApiException(409,"idempotency_conflict","同一幂等键不能提交不同的任务内容");
        return decode((String)row.get("snapshot_json"));
    }
    public AgentRunView require(String actor,String run){return db.query("SELECT snapshot_json FROM agent_run_ledger WHERE run_id=? AND actor_id=?",(rs,n)->decode(rs.getString(1)),run,actor).stream().findFirst().orElseThrow(()->new ApiException(404,"run_missing","任务不存在"));}
    public AgentRunView save(AgentRunView view){
        db.update("UPDATE agent_run_ledger SET snapshot_json=?,updated_at=CURRENT_TIMESTAMP WHERE run_id=? AND actor_id=?",encode(view),view.runId(),view.actorId());
        if(view.tripId()!=null)db.update("INSERT INTO shared_trip(trip_id,owner_id,title) VALUES(?,?,?) ON CONFLICT(trip_id) DO NOTHING",view.tripId(),view.actorId(),view.result()!=null?Objects.toString(view.result().get("title"),"新的旅行"):"新的旅行");
        return view;
    }
    public AgentRunView fail(String actor,String run,String message){
        var old=require(actor,run);return save(new AgentRunView(run,actor,old.tripId(),"failed",old.phase(),message,old.createdAt(),old.startedAt(),java.time.Instant.now().toString(),old.progress(),null));
    }
    public AgentRunView uncertain(String actor,String run){
        var old=require(actor,run);return save(new AgentRunView(run,actor,old.tripId(),"queued","dispatch","提交结果待核对，请查询状态，不自动重复创建",old.createdAt(),old.startedAt(),null,old.progress(),null));
    }
    public boolean terminal(AgentRunView view){return Set.of("succeeded","failed","cancelled","needs_input").contains(view.status());}
}
