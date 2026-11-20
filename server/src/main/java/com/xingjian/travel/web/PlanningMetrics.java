package com.xingjian.travel.web;

import java.util.HashMap;
import java.util.List;
import java.util.Map;
import io.micrometer.core.instrument.Gauge;
import io.micrometer.core.instrument.MeterRegistry;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;

@Component
@ConditionalOnProperty(name="travel.planning-queue.enabled",havingValue="true")
class PlanningMetrics {
    private static final List<String> OUTCOMES=List.of("awaiting_confirmation","needs_input","failed","interrupted","timed_out","stale","cancelled");
    private static final List<String> SERVICES=List.of("llm","transport_mcp","amap","flyai","hotel_gateway","embedding","airport_catalog","rail_catalog");
    private final JdbcTemplate db;
    private volatile Map<String,Double> latest=Map.of();
    private volatile double refreshedAt=0;

    PlanningMetrics(JdbcTemplate db,MeterRegistry registry){
        this.db=db;
        for(String state:List.of("queued","running","cancelling")) gauge(registry,"travel.planning.active","status",state);
        for(String phase:List.of("claimed","taken_over")) gauge(registry,"travel.planning.delay.p95.seconds","phase",phase);
        for(String result:OUTCOMES) gauge(registry,"travel.planning.finished.last.hour","outcome",result);
        for(String service:SERVICES) {
            for(String value:List.of("calls","failed","unresolved","estimated.cny","priced"))
                gauge(registry,"travel.provider."+value+".last.hour","service",service);
        }
        for(String scalar:List.of("travel.planning.oldest.queued.seconds","travel.planning.expired",
            "travel.planning.takeovers.last.hour","travel.planning.publish.retries.last.hour",
            "travel.model.input.tokens.last.hour","travel.model.output.tokens.last.hour",
            "travel.model.usage.missing.last.hour","travel.transport.reserved.credits.last.hour")) {
            Gauge.builder(scalar,this,current->current.latest.getOrDefault(scalar,0d)).register(registry);
        }
        Gauge.builder("travel.monitor.snapshot.timestamp.seconds",this,current->current.refreshedAt).register(registry);
    }

    private void gauge(MeterRegistry registry,String metric,String tag,String value){
        Gauge.builder(metric,this,current->current.latest.getOrDefault(metric+":"+value,0d)).tag(tag,value).register(registry);
    }

    @Scheduled(fixedDelay=15000)
    void refresh(){
        Map<String,Double> next=new HashMap<>();
        db.query("""
            SELECT status,COUNT(*) AS tasks,
                   COALESCE(MAX(EXTRACT(EPOCH FROM clock_timestamp()-submitted.occurred_at)) FILTER (WHERE status='queued'),0) oldest,
                   COUNT(*) FILTER (WHERE status<>'queued' AND (lease_until IS NULL OR lease_until<=clock_timestamp())) expired
            FROM planning_task t JOIN planning_dispatch d ON d.task_id=t.id
            LEFT JOIN LATERAL (SELECT occurred_at FROM planning_trace_event
                WHERE task_id=t.id AND phase='submitted' ORDER BY id LIMIT 1) submitted ON TRUE
            WHERE status IN ('queued','running','cancelling') GROUP BY status
            """,row->{
            next.put("travel.planning.active:"+row.getString("status"),row.getDouble("tasks"));
            if("queued".equals(row.getString("status")))next.put("travel.planning.oldest.queued.seconds",row.getDouble("oldest"));
            next.merge("travel.planning.expired",row.getDouble("expired"),Double::sum);
        });
        db.query("""
            SELECT phase,COALESCE(outcome,'') AS outcome,COUNT(*) AS count,
                   percentile_cont(.95) WITHIN GROUP(ORDER BY duration_ms)/1000 AS p95
            FROM planning_trace_event WHERE occurred_at>=clock_timestamp()-interval '1 hour'
            AND phase IN ('claimed','taken_over','finished','publish') GROUP BY 1,2
            """,row->{
            String phase=row.getString("phase"),outcome=row.getString("outcome");
            if(List.of("claimed","taken_over").contains(phase))next.put("travel.planning.delay.p95.seconds:"+phase,row.getDouble("p95"));
            double count=row.getDouble("count");
            if("taken_over".equals(phase))next.put("travel.planning.takeovers.last.hour",count);
            if("publish".equals(phase)&&"retry".equals(outcome))next.put("travel.planning.publish.retries.last.hour",count);
            if("finished".equals(phase)&&OUTCOMES.contains(outcome))next.put("travel.planning.finished.last.hour:"+outcome,count);
        });
        db.query("""
            SELECT service,COUNT(*) AS count,COUNT(*) FILTER(WHERE outcome='failed') failed,
                   COUNT(*) FILTER(WHERE outcome IN ('started','unknown')) unresolved,
                   SUM(input_tokens) AS input,SUM(output_tokens) AS output,
                   COUNT(*) FILTER(WHERE input_tokens IS NULL) missing,
                   SUM(estimated_cny) AS estimate,COUNT(estimated_cny) priced,SUM(reserved_credits) AS credits
            FROM planning_service_call WHERE started_at>=clock_timestamp()-interval '1 hour' GROUP BY service
            """,row->{
            String service=row.getString("service");
            if(!SERVICES.contains(service))return;
            next.put("travel.provider.calls.last.hour:"+service,row.getDouble("count"));
            next.put("travel.provider.failed.last.hour:"+service,row.getDouble("failed"));
            next.put("travel.provider.unresolved.last.hour:"+service,row.getDouble("unresolved"));
            next.put("travel.provider.estimated.cny.last.hour:"+service,row.getDouble("estimate"));
            next.put("travel.provider.priced.last.hour:"+service,row.getDouble("priced"));
            if("llm".equals(service)){
                next.put("travel.model.input.tokens.last.hour",row.getDouble("input"));
                next.put("travel.model.output.tokens.last.hour",row.getDouble("output"));
                next.put("travel.model.usage.missing.last.hour",row.getDouble("missing"));
            }
            if("transport_mcp".equals(service))next.put("travel.transport.reserved.credits.last.hour",row.getDouble("credits"));
        });
        latest=Map.copyOf(next);
        refreshedAt=System.currentTimeMillis()/1000d;
    }
}
