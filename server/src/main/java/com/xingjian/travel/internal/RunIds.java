package com.xingjian.travel.internal;

import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.util.HexFormat;

/**
 * 运行编号：两侧共用的同一个标识。
 *
 * <p>编号由 Java 生成并写入 Python 的任务登记表，因此 Java 日志、Python 日志和最终方案
 * 可以按同一个 run_id 串起来。字符集与 Python Actor 的约束一致（小写字母、数字、下划线）。
 */
public final class RunIds {

    private static final SecureRandom RANDOM = new SecureRandom();
    private static final HexFormat HEX = HexFormat.of();

    private RunIds() {
    }

    public static String random() {
        byte[] bytes = new byte[13];
        RANDOM.nextBytes(bytes);
        return "run_" + HEX.formatHex(bytes);
    }

    /**
     * 幂等编号：同一个用户重复提交同一个 Idempotency-Key 时得到同一个运行编号，
     * 因此 Java 重启后重复请求也不会在 Python 侧创建第二个任务。
     */
    public static String forIdempotencyKey(String actorId, String key) {
        try {
            MessageDigest digest = MessageDigest.getInstance("SHA-256");
            byte[] hash = digest.digest((actorId + "\n" + key).getBytes(StandardCharsets.UTF_8));
            return "run_" + HEX.formatHex(hash).substring(0, 26);
        } catch (Exception exception) {
            throw new IllegalStateException("无法计算幂等运行编号", exception);
        }
    }
}
