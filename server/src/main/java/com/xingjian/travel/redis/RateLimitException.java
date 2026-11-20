package com.xingjian.travel.redis;

import com.xingjian.travel.internal.ApiException;

public class RateLimitException extends ApiException {
    private final long retryAfter;
    public RateLimitException(long retryAfter) {
        super(429,"planning_rate_limited","规划请求过于频繁，请稍后重试");
        this.retryAfter=retryAfter;
    }
    public long retryAfter() { return retryAfter; }
}
