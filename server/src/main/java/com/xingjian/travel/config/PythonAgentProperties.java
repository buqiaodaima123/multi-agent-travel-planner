package com.xingjian.travel.config;

import java.time.Duration;

import org.springframework.boot.context.properties.ConfigurationProperties;

/**
 * Python Agent 服务的连接参数。
 *
 * <p>internalSecret 与 Python 侧 TRAVEL_INTERNAL_SECRET 必须一致；它是两端唯一的信任来源，
 * 不通过 HTTP 参数传递，也不进日志。
 */
@ConfigurationProperties(prefix = "agent.python")
public record PythonAgentProperties(String baseUrl, String internalSecret, Duration timeout) {

    public PythonAgentProperties {
        if (baseUrl == null || baseUrl.isBlank()) {
            baseUrl = "http://127.0.0.1:8010";
        }
        if (timeout == null) {
            timeout = Duration.ofSeconds(15);
        }
    }
}
