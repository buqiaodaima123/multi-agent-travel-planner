package com.xingjian.travel.internal;

import java.util.Map;

/**
 * 客户端提交一次规划的请求体。
 *
 * <p>tripId 为空表示新建旅行；requirements 可以省略，由协调 Agent 从 message 里提取。
 */
public record StartRunRequest(
        String message,
        String tripId,
        String title,
        Map<String, Object> requirements) {
}
