package com.xingjian.travel.internal;

/** Python Agent 服务返回的错误，保留上游状态码和错误码，便于区分"参数错"与"服务不可用"。 */
public class PythonCallException extends RuntimeException {

    private final int upstreamStatus;
    private final String code;

    public PythonCallException(int upstreamStatus, String code, String message) {
        super(message);
        this.upstreamStatus = upstreamStatus;
        this.code = code;
    }

    public int upstreamStatus() {
        return upstreamStatus;
    }

    public String code() {
        return code;
    }
}
