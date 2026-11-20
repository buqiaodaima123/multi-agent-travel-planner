package com.xingjian.travel.internal;

import org.springframework.http.HttpStatus;
import org.springframework.http.ProblemDetail;
import org.springframework.web.bind.annotation.ExceptionHandler;
import org.springframework.web.bind.annotation.RestControllerAdvice;

/** 统一错误形状：{type,title,status,detail,code}，前端只需读 status 与 code。 */
@RestControllerAdvice
public class ApiExceptionHandler {
    @ExceptionHandler(com.xingjian.travel.redis.RateLimitException.class)
    public org.springframework.http.ResponseEntity<ProblemDetail> limited(com.xingjian.travel.redis.RateLimitException exception) {
        return org.springframework.http.ResponseEntity.status(429).header("Retry-After",Long.toString(exception.retryAfter()))
            .body(problem(429,exception.code(),exception.getMessage()));
    }

    @ExceptionHandler(ApiException.class)
    public ProblemDetail handle(ApiException exception) {
        return problem(exception.status(), exception.code(), exception.getMessage());
    }

    @ExceptionHandler(PythonCallException.class)
    public ProblemDetail handle(PythonCallException exception) {
        // Python 的 4xx（参数、权限）原样透出；5xx 与网络问题归为上游不可用。
        int status = exception.upstreamStatus() >= 500 ? 502 : exception.upstreamStatus();
        return problem(status, exception.code(), exception.getMessage());
    }

    private ProblemDetail problem(int status, String code, String message) {
        ProblemDetail detail = ProblemDetail.forStatusAndDetail(HttpStatus.valueOf(status), message);
        detail.setProperty("code", code);
        return detail;
    }
}
