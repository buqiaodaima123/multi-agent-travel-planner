package com.xingjian.travel.redis;

import static org.assertj.core.api.Assertions.*;
import org.junit.jupiter.api.Test;
import org.springframework.mock.web.MockHttpServletRequest;
import org.springframework.mock.web.MockHttpServletResponse;
import org.springframework.data.redis.RedisConnectionFailureException;
import jakarta.servlet.ServletException;

class RedisFailureBoundaryTest {
    @Test void lateSessionSaveFailureClearsAnAlreadySelectedOutputStream() throws Exception {
        var filter=new RedisConfiguration().redisFailureBoundary().getFilter();
        var response=new MockHttpServletResponse();
        filter.doFilter(new MockHttpServletRequest(),response,(req,res)->{
            res.getOutputStream().write("partial-sensitive-body".getBytes());
            throw new RedisConnectionFailureException("private-password");
        });
        assertThat(response.getStatus()).isEqualTo(503);
        assertThat(response.getContentAsString()).contains("session_store_unavailable").doesNotContain("private-password","partial-sensitive-body");
    }
    @Test void servletWrappedSessionFailureHasTheSameSafeResponse() throws Exception {
        var filter=new RedisConfiguration().redisFailureBoundary().getFilter();
        var response=new MockHttpServletResponse();
        filter.doFilter(new MockHttpServletRequest(),response,(req,res)->{
            throw new ServletException(new RedisConnectionFailureException("private-password"));
        });
        assertThat(response.getStatus()).isEqualTo(503);
        assertThat(response.getContentAsString()).contains("session_store_unavailable").doesNotContain("private-password");
    }
}
