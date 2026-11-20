package com.xingjian.travel.internal;

import static org.assertj.core.api.Assertions.assertThat;

import java.nio.charset.StandardCharsets;

import org.junit.jupiter.api.DisplayName;
import org.junit.jupiter.api.Test;

/**
 * 跨语言签名契约。
 *
 * <p>期望值由 Python 侧 app/internal_auth.sign_request("s3cret", "POST", "/internal/agent-runs",
 * "1700000000", b'{"a":1}') 实际计算得出。任何一侧改动 canonical 格式，这个用例都会失败——
 * 这正是我们想要的效果：签名规则不允许"各自演化"。
 */
class InternalSignatureTest {

    private static final String SECRET = "s3cret";
    private static final String TARGET = "/internal/agent-runs";
    private static final String TIMESTAMP = "1700000000";
    private static final byte[] BODY = "{\"a\":1}".getBytes(StandardCharsets.UTF_8);

    @Test
    @DisplayName("canonical 结构与 Python 实现一致")
    void canonicalMatchesPython() {
        assertThat(InternalSignature.canonical("POST", TARGET, TIMESTAMP, BODY))
                .isEqualTo("v1\nPOST\n/internal/agent-runs\n1700000000\n"
                        + "015abd7f5cc57a2dd94b7590f04ad8084273905ee33ec5cebeae62276a97f862");
    }

    @Test
    @DisplayName("HMAC 结果与 Python 逐字节一致")
    void signatureMatchesPython() {
        assertThat(InternalSignature.sign(SECRET, "POST", TARGET, TIMESTAMP, BODY))
                .isEqualTo("01e4d94086315edd2df158adcede366e36c306826332f50d0f01bfb5699228ec");
    }

    @Test
    @DisplayName("方法、路径或正文任一改动都会改变签名")
    void signatureCoversMethodPathAndBody() {
        String base = InternalSignature.sign(SECRET, "POST", TARGET, TIMESTAMP, BODY);
        assertThat(InternalSignature.sign(SECRET, "GET", TARGET, TIMESTAMP, BODY)).isNotEqualTo(base);
        assertThat(InternalSignature.sign(SECRET, "POST", TARGET + "/x", TIMESTAMP, BODY)).isNotEqualTo(base);
        assertThat(InternalSignature.sign(SECRET, "POST", TARGET, TIMESTAMP, "{\"a\":2}".getBytes()))
                .isNotEqualTo(base);
    }
}
