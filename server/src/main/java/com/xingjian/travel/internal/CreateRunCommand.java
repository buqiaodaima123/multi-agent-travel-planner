package com.xingjian.travel.internal;

import java.util.Map;

/** Java 发给 Python 的任务正文。runId 由 Java 生成，两侧共用。 */
public record CreateRunCommand(
        String runId,
        String message,
        String tripId,
        String title,
        Map<String, Object> requirements) {
}
