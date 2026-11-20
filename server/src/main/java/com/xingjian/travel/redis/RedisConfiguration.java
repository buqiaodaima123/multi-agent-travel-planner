package com.xingjian.travel.redis;

import java.io.IOException;
import jakarta.servlet.FilterChain;
import jakarta.servlet.ServletException;
import jakarta.servlet.http.*;
import io.lettuce.core.resource.ClientResources;
import io.lettuce.core.resource.DefaultClientResources;
import org.springframework.boot.web.servlet.FilterRegistrationBean;
import org.springframework.context.annotation.*;
import org.springframework.data.redis.RedisConnectionFailureException;
import org.springframework.data.redis.RedisSystemException;
import org.springframework.session.web.http.SessionRepositoryFilter;
import org.springframework.web.filter.OncePerRequestFilter;

@Configuration
public class RedisConfiguration {
    @Bean(destroyMethod="shutdown")
    ClientResources redisClientResources() {
        return DefaultClientResources.builder().ioThreadPoolSize(2).computationThreadPoolSize(2).build();
    }
    @Bean
    FilterRegistrationBean<OncePerRequestFilter> redisFailureBoundary() {
        var filter=new OncePerRequestFilter() {
            @Override protected void doFilterInternal(HttpServletRequest req,HttpServletResponse res,FilterChain chain)
                    throws ServletException,IOException {
                try { chain.doFilter(req,res); }
                catch (ServletException | RuntimeException ex) {
                    boolean unavailable=false;
                    for(Throwable cause=ex;cause!=null;cause=cause.getCause()) {
                        if(cause instanceof RedisConnectionFailureException || cause instanceof RedisSystemException
                                || cause instanceof io.lettuce.core.RedisException){unavailable=true;break;}
                    }
                    if(!unavailable || res.isCommitted())throw ex;
                    res.reset();res.setStatus(503);res.setContentType("application/problem+json;charset=UTF-8");
                    res.getOutputStream().write("{\"status\":503,\"code\":\"session_store_unavailable\",\"detail\":\"登录状态服务暂不可用，请稍后重试\"}".getBytes(java.nio.charset.StandardCharsets.UTF_8));
                }
            }
        };
        var registration=new FilterRegistrationBean<OncePerRequestFilter>(filter);
        registration.setOrder(SessionRepositoryFilter.DEFAULT_ORDER-1);
        return registration;
    }
}
