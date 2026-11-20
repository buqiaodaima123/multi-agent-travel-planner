package com.xingjian.travel.internal;

/** 业务错误：带 HTTP 状态与稳定错误码，由 ApiExceptionHandler 统一输出。 */
public class ApiException extends RuntimeException {

    private final int status;
    private final String code;

    public ApiException(int status, String code, String message) {
        super(message);
        this.status = status;
        this.code = code;
    }

    public int status() {
        return status;
    }

    public String code() {
        return code;
    }
}
