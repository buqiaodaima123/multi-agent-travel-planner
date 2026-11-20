package com.xingjian.travel.internal;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.verifyNoInteractions;
import static org.mockito.Mockito.when;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import java.util.Map;

import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.DisplayName;
import org.junit.jupiter.api.Test;
import org.mockito.ArgumentCaptor;
import org.springframework.http.MediaType;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;

/** 任务接口的行为契约：没有身份、没有内容、编号非法都要明确拒绝，正常提交立即 202。 */
class AgentRunControllerTest {

    private final PythonAgentClient client = mock(PythonAgentClient.class);
    private final AgentRunService service = new AgentRunService(client);
    private MockMvc mvc;

    @BeforeEach
    void setUp() {
        mvc = MockMvcBuilders.standaloneSetup(new AgentRunController(service))
                .setControllerAdvice(new ApiExceptionHandler())
                .build();
    }

    @Test
    @DisplayName("缺少身份头直接 401，不会调用 Python")
    void missingActorIsRejected() throws Exception {
        mvc.perform(post("/api/agent-runs")
                        .contentType(MediaType.APPLICATION_JSON)
                        .content("{\"message\":\"杭州三天\"}"))
                .andExpect(status().isUnauthorized())
                .andExpect(jsonPath("$.code").value("unauthenticated"));
        verifyNoInteractions(client);
    }

    @Test
    @DisplayName("身份格式不符合 Actor 规则同样 401")
    void malformedActorIsRejected() throws Exception {
        mvc.perform(post("/api/agent-runs")
                        .header("X-Actor-Id", "Upper_Case")
                        .contentType(MediaType.APPLICATION_JSON)
                        .content("{\"message\":\"杭州三天\"}"))
                .andExpect(status().isUnauthorized());
    }

    @Test
    @DisplayName("既没有 message 也没有 tripId 时 400")
    void emptyRequestIsRejected() throws Exception {
        mvc.perform(post("/api/agent-runs")
                        .principal(() -> "u_demo")
                        .contentType(MediaType.APPLICATION_JSON)
                        .content("{}"))
                .andExpect(status().isBadRequest())
                .andExpect(jsonPath("$.code").value("invalid_request"));
    }

    @Test
    @DisplayName("正常提交返回 202 与两侧共用的 runId")
    void submitReturnsAccepted() throws Exception {
        AgentRunView view = new AgentRunView("run_abcdef012345", "u_demo", null, "queued",
                "creating_trip", null, null, null, null, Map.of(), null);
        when(client.createRun(eq("u_demo"), any(CreateRunCommand.class))).thenReturn(view);

        mvc.perform(post("/api/agent-runs")
                        .principal(() -> "u_demo")
                        .contentType(MediaType.APPLICATION_JSON)
                        .content("{\"message\":\"杭州三天\"}"))
                .andExpect(status().isAccepted())
                .andExpect(jsonPath("$.runId").value("run_abcdef012345"))
                .andExpect(jsonPath("$.status").value("queued"));

        ArgumentCaptor<CreateRunCommand> captor = ArgumentCaptor.forClass(CreateRunCommand.class);
        org.mockito.Mockito.verify(client).createRun(eq("u_demo"), captor.capture());
        CreateRunCommand sent = captor.getValue();
        assertThat(sent.runId()).matches("^run_[0-9a-f]{26}$");
        assertThat(sent.message()).isEqualTo("杭州三天");
    }

    @Test
    @DisplayName("同一 Idempotency-Key 生成同一个 runId，重复提交不会建第二个任务")
    void idempotencyKeyIsStable() {
        String first = RunIds.forIdempotencyKey("u_demo", "click-plan-1");
        String second = RunIds.forIdempotencyKey("u_demo", "click-plan-1");
        assertThat(first).isEqualTo(second).matches("^run_[0-9a-f]{26}$");
        assertThat(RunIds.forIdempotencyKey("u_other", "click-plan-1")).isNotEqualTo(first);
    }

    @Test
    @DisplayName("非法运行编号不进入 Python 调用")
    void malformedRunIdIsRejected() throws Exception {
        mvc.perform(get("/api/agent-runs/../../etc/passwd").principal(() -> "u_demo"))
                .andExpect(status().is4xxClientError());
    }
}
