package com.xingjian.travel.redis;

import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.HexFormat;
import java.util.List;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.data.redis.core.script.DefaultRedisScript;
import org.springframework.stereotype.Component;
import com.xingjian.travel.internal.ApiException;

/** Shared request admission; PostgreSQL still owns task idempotency and costs. */
@Component
public class PlanningRateLimiter {
    private static final DefaultRedisScript<List> SCRIPT = new DefaultRedisScript<>("""
        local retry = 0
        for i=1,2 do
            local count = tonumber(redis.call('GET',KEYS[i]) or '0')
            local ttl = redis.call('PTTL',KEYS[i])
            local window = tonumber(ARGV[i*2])
            if count > 0 and ttl < 0 then
                redis.call('PEXPIRE',KEYS[i],window)
                ttl = window
            end
            if count >= tonumber(ARGV[i*2-1]) then retry = math.max(retry,ttl,1) end
        end
        if retry > 0 then return {0,retry} end
        for i=1,2 do
            if redis.call('INCR',KEYS[i]) == 1 then redis.call('PEXPIRE',KEYS[i],ARGV[i*2]) end
        end
        return {1,0}
        """, List.class);
    private final StringRedisTemplate redis;
    private final String prefix;
    private final int userLimit, globalLimit;
    private final long userWindow, globalWindow;

    public PlanningRateLimiter(StringRedisTemplate redis,
            @Value("${travel.rate-limit.namespace:xingjian}") String namespace,
            @Value("${travel.rate-limit.user-limit:12}") int userLimit,
            @Value("${travel.rate-limit.user-window-ms:60000}") long userWindow,
            @Value("${travel.rate-limit.global-limit:10}") int globalLimit,
            @Value("${travel.rate-limit.global-window-ms:1000}") long globalWindow) {
        if (!namespace.matches("[a-zA-Z0-9_-]{1,64}") || userLimit<1 || globalLimit<1 || userWindow<1 || globalWindow<1)
            throw new IllegalArgumentException("Invalid planning rate limit configuration");
        this.redis=redis;this.prefix=namespace+":limit:{planning}:";
        this.userLimit=userLimit;this.globalLimit=globalLimit;this.userWindow=userWindow;this.globalWindow=globalWindow;
    }

    public void acquire(String actor) {
        String identity;
        try { identity=HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(actor.getBytes(StandardCharsets.UTF_8))); }
        catch (Exception e) { throw new IllegalStateException(e); }
        List<?> result;
        try {
            result=redis.execute(SCRIPT, List.of(prefix+"user:"+identity,prefix+"global"),
                Integer.toString(userLimit),Long.toString(userWindow),Integer.toString(globalLimit),Long.toString(globalWindow));
        } catch (RuntimeException e) {
            throw new ApiException(503,"rate_limit_unavailable","规划请求保护服务暂不可用，请稍后重试");
        }
        if (result==null || result.size()!=2)throw new ApiException(503,"rate_limit_unavailable","规划请求保护服务暂不可用，请稍后重试");
        if (((Number)result.get(0)).longValue()==0)
            throw new RateLimitException(Math.max(1,(((Number)result.get(1)).longValue()+999)/1000));
    }
}
