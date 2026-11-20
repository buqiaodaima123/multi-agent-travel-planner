package com.xingjian.travel.internal;

import java.util.Map;

import com.fasterxml.jackson.annotation.JsonIgnoreProperties;

/**
 * Python 侧返回的任务快照。
 *
 * <p>status 取值：queued / running / succeeded / needs_input / failed / cancelled。
 * needs_input 表示任务没有失败，但需要用户补充条件后重新提交，不能当作完成。
 */
@JsonIgnoreProperties(ignoreUnknown = true)
public record AgentRunView(
        String runId,
        String actorId,
        String tripId,
        String status,
        String phase,
        String error,
        String createdAt,
        String startedAt,
        String finishedAt,
        Map<String, Object> progress,
        Map<String, Object> result) {
}
