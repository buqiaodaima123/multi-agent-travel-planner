package com.xingjian.travel.internal;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.util.Map;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.xingjian.travel.config.PythonAgentProperties;
import org.springframework.http.HttpStatusCode;
import org.springframework.http.MediaType;
import org.springframework.http.client.ClientHttpResponse;
import org.springframework.http.client.SimpleClientHttpRequestFactory;
import org.springframework.stereotype.Component;
import org.springframework.web.client.RestClient;

/**
 * 调用 Python Agent 服务的内部接口。
 *
 * <p>只有服务端代码能构造这里的请求：身份来自已校验的登录态，正文签名后才发出。
 * 浏览器永远拿不到 internal-secret，因此无法伪造身份直接调用 Python。
 */
@Component
public class PythonAgentClient {

    private static final String RUNS_PATH = "/internal/agent-runs";

    private final RestClient http;
    private final ObjectMapper mapper;
    private final PythonAgentProperties properties;

    public PythonAgentClient(PythonAgentProperties properties, ObjectMapper mapper, RestClient.Builder builder) {
        if (properties.internalSecret() == null || properties.internalSecret().isBlank()) {
            throw new IllegalStateException(
                    "agent.python.internal-secret 未配置：Java 无法与 Python 建立受信任调用（设置 TRAVEL_INTERNAL_SECRET）");
        }
        this.properties = properties;
        this.mapper = mapper;
        SimpleClientHttpRequestFactory factory = new SimpleClientHttpRequestFactory();
        factory.setConnectTimeout(Duration.ofSeconds(3));
        factory.setReadTimeout(properties.timeout());
        this.http = builder.baseUrl(properties.baseUrl()).requestFactory(factory).build();
    }

    public AgentRunView createRun(String actorId, CreateRunCommand command) {
        return post(RUNS_PATH, actorId, writeBody(command));
    }

    public AgentRunView getRun(String actorId, String runId) {
        String path = RUNS_PATH + "/" + runId;
        Map<String, String> headers = InternalSignature.headers(
                actorId, properties.internalSecret(), "GET", path, new byte[0]);
        return http.get().uri(path)
                .headers(target -> headers.forEach(target::set))
                .retrieve()
                .onStatus(HttpStatusCode::isError, (request, response) -> {
                    throw translate(response);
                })
                .body(AgentRunView.class);
    }

    public AgentRunView cancelRun(String actorId, String runId) {
        return post(RUNS_PATH + "/" + runId + "/cancel", actorId, new byte[0]);
    }

    private AgentRunView post(String path, String actorId, byte[] body) {
        Map<String, String> headers = InternalSignature.headers(
                actorId, properties.internalSecret(), "POST", path, body);
        return http.post().uri(path)
                .contentType(MediaType.APPLICATION_JSON)
                .headers(target -> headers.forEach(target::set))
                .body(body)
                .retrieve()
                .onStatus(HttpStatusCode::isError, (request, response) -> {
                    throw translate(response);
                })
                .body(AgentRunView.class);
    }

    private byte[] writeBody(Object value) {
        try {
            return mapper.writeValueAsBytes(value);
        } catch (IOException exception) {
            throw new IllegalStateException("无法序列化内部任务正文", exception);
        }
    }

    /** 把 Python 的 {error:{code,message}} 还原成带错误码的异常，避免上层只剩一句 500。 */
    private PythonCallException translate(ClientHttpResponse response) {
        int status;
        String raw = "";
        try {
            status = response.getStatusCode().value();
            raw = new String(response.getBody().readAllBytes(), StandardCharsets.UTF_8);
        } catch (IOException exception) {
            return new PythonCallException(502, "python_agent_unreachable", "无法读取 Python Agent 服务响应");
        }
        String code = "python_agent_error";
        String message = "Python Agent 服务返回 " + status;
        try {
            JsonNode error = mapper.readTree(raw).path("error");
            if (!error.isMissingNode()) {
                code = error.path("code").asText(code);
                message = error.path("message").asText(message);
            }
        } catch (Exception ignored) {
            // 非 JSON 正文：保留状态码与原文摘要，便于定位网关或配置问题。
            if (!raw.isBlank()) {
                message = message + "：" + raw.substring(0, Math.min(raw.length(), 200));
            }
        }
        return new PythonCallException(status, code, message);
    }
}
