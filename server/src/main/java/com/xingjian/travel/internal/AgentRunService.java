package com.xingjian.travel.internal;

import java.util.regex.Pattern;

import org.springframework.stereotype.Service;

/** 任务受理的业务边界：校验身份与编号格式，生成两侧共用的运行编号。 */
@Service
public class AgentRunService {

    /** 与 Python Actor 约束一致：1–64 位小写字母、数字、下划线或连字符。 */
    private static final Pattern ACTOR_PATTERN = Pattern.compile("^[a-z0-9][a-z0-9_-]{0,63}$");
    private static final Pattern RUN_PATTERN = Pattern.compile("^[a-z0-9][a-z0-9_-]{7,63}$");

    private final PythonAgentClient client;
    private final AgentRunLedger ledger;
    private final com.xingjian.travel.redis.PlanningRateLimiter limiter;

    /** Standalone transport contract tests. Spring uses the durable constructor. */
    public AgentRunService(PythonAgentClient client) {
        this.client = client;this.ledger=null;this.limiter=null;
    }

    @org.springframework.beans.factory.annotation.Autowired
    public AgentRunService(PythonAgentClient client,AgentRunLedger ledger,com.xingjian.travel.redis.PlanningRateLimiter limiter){this.client=client;this.ledger=ledger;this.limiter=limiter;}

    public AgentRunView start(String actorId, StartRunRequest request, String idempotencyKey) {
        String actor = requireActor(actorId);
        String runId = (idempotencyKey == null || idempotencyKey.isBlank())
                ? RunIds.random()
                : RunIds.forIdempotencyKey(actor, idempotencyKey);
        if(ledger!=null){var previous=ledger.reserve(actor,runId,request,()->limiter.acquire(actor));if(previous!=null)return previous;}
        try{
            var view=client.createRun(actor, new CreateRunCommand(runId, request.message(), request.tripId(), request.title(), request.requirements()));
            return ledger==null?view:ledger.save(view);
        }catch(RuntimeException e){if(ledger!=null)ledger.uncertain(actor,runId);throw e;}
    }

    public AgentRunView find(String actorId, String runId) {
        String actor=requireActor(actorId),run=requireRunId(runId);
        if(ledger==null)return client.getRun(actor,run);
        var old=ledger.require(actor,run);if(ledger.terminal(old))return old;
        try{return ledger.save(client.getRun(actor,run));}
        catch(PythonCallException e){if(e.upstreamStatus()==404)return ledger.fail(actor,run,"执行进程已丢失该任务，历史记录保留；请重新提交新任务");return old;}
    }

    public AgentRunView cancel(String actorId, String runId) {
        String actor=requireActor(actorId),run=requireRunId(runId);
        if(ledger==null)return client.cancelRun(actor,run);
        var old=ledger.require(actor,run);if(ledger.terminal(old))return old;
        return ledger.save(client.cancelRun(actor,run));
    }

    public static String requireActor(String actorId) {
        if (actorId == null || !ACTOR_PATTERN.matcher(actorId).matches()) {
            throw new ApiException(401, "unauthenticated", "缺少可用的用户身份");
        }
        return actorId;
    }

    private static String requireRunId(String runId) {
        if (runId == null || !RUN_PATTERN.matcher(runId).matches()) {
            throw new ApiException(400, "invalid_request", "运行编号格式不正确");
        }
        return runId;
    }
}
