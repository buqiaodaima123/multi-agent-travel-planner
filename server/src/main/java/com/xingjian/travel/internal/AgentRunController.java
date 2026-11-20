package com.xingjian.travel.internal;

import org.springframework.http.ResponseEntity;
import java.security.Principal;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestHeader;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

/**
 * 浏览器访问的规划任务入口。
 *
 * <p>身份来自 Spring Security，归属、幂等与任务快照持久化在 Java；Python 返回执行观察。
 */
@RestController
@RequestMapping("/api")
public class AgentRunController {

    private final AgentRunService service;

    public AgentRunController(AgentRunService service) {
        this.service = service;
    }

    private String actor(Principal principal) { if(principal==null)throw new ApiException(401,"unauthenticated","请先登录");return principal.getName(); }

    @PostMapping("/agent-runs")
    public ResponseEntity<AgentRunView> start(
            Principal principal,
            @RequestHeader(name = "Idempotency-Key", required = false) String idempotencyKey,
            @RequestBody(required = false) StartRunRequest request) {
        if (request == null) {
            throw new ApiException(400, "invalid_request", "请求正文不能为空");
        }
        boolean hasMessage = request.message() != null && !request.message().isBlank();
        boolean hasTrip = request.tripId() != null && !request.tripId().isBlank();
        if (!hasMessage && !hasTrip) {
            throw new ApiException(400, "invalid_request", "message 与 tripId 至少提供一个");
        }
        return ResponseEntity.accepted().body(service.start(actor(principal), request, idempotencyKey));
    }

    @GetMapping("/agent-runs/{runId}")
    public AgentRunView find(
            Principal principal,
            @PathVariable String runId) {
        return service.find(actor(principal), runId);
    }

    @PostMapping("/agent-runs/{runId}/cancel")
    public AgentRunView cancel(
            Principal principal,
            @PathVariable String runId) {
        return service.cancel(actor(principal), runId);
    }
}
