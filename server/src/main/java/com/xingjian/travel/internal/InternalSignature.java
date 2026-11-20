package com.xingjian.travel.internal;

import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.time.Instant;
import java.util.HexFormat;
import java.util.LinkedHashMap;
import java.util.Map;

import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;

/**
 * Java → Python 内部调用的签名实现，与 Python 侧 app/internal_auth.py 逐字节对应。
 *
 * <pre>
 * canonical = "v1" + "\n" + METHOD + "\n" + path?query + "\n" + timestamp + "\n" + sha256hex(body)
 * signature = hex(HMAC-SHA256(secret, canonical))
 * </pre>
 *
 * <p>签名覆盖方法、路径和正文摘要，所以任何一处被改动（包括把请求转投到别的接口）都会验签失败。
 */
public final class InternalSignature {

    public static final String ACTOR_HEADER = "X-Internal-Actor";
    public static final String TIMESTAMP_HEADER = "X-Internal-Timestamp";
    public static final String SIGNATURE_HEADER = "X-Internal-Signature";

    private static final String VERSION = "v1";
    private static final String HMAC_ALGORITHM = "HmacSHA256";

    private InternalSignature() {
    }

    public static String canonical(String method, String target, String timestamp, byte[] body) {
        return String.join("\n", VERSION, method.toUpperCase(), target, timestamp, sha256Hex(body));
    }

    public static String sign(String secret, String method, String target, String timestamp, byte[] body) {
        try {
            Mac mac = Mac.getInstance(HMAC_ALGORITHM);
            mac.init(new SecretKeySpec(secret.getBytes(StandardCharsets.UTF_8), HMAC_ALGORITHM));
            byte[] digest = mac.doFinal(canonical(method, target, timestamp, body).getBytes(StandardCharsets.UTF_8));
            return HexFormat.of().formatHex(digest);
        } catch (NoSuchAlgorithmException | java.security.InvalidKeyException exception) {
            throw new IllegalStateException("无法计算内部调用签名", exception);
        }
    }

    public static String sha256Hex(byte[] body) {
        try {
            MessageDigest digest = MessageDigest.getInstance("SHA-256");
            return HexFormat.of().formatHex(digest.digest(body == null ? new byte[0] : body));
        } catch (NoSuchAlgorithmException exception) {
            throw new IllegalStateException("缺少 SHA-256 实现", exception);
        }
    }

    /** 生成一次内部调用需要的三个请求头；每次调用单独取时间戳，避免长期有效。 */
    public static Map<String, String> headers(String actorId, String secret, String method, String target, byte[] body) {
        String timestamp = Long.toString(Instant.now().getEpochSecond());
        Map<String, String> headers = new LinkedHashMap<>();
        headers.put(ACTOR_HEADER, actorId);
        headers.put(TIMESTAMP_HEADER, timestamp);
        headers.put(SIGNATURE_HEADER, sign(secret, method, target, timestamp, body));
        return headers;
    }
}
