package com.xingjian.travel.redis;

import static org.assertj.core.api.Assertions.*;
import static org.mockito.Mockito.*;
import java.time.Duration;
import java.util.*;
import java.util.concurrent.*;
import org.junit.jupiter.api.*;
import org.junit.jupiter.api.condition.EnabledIfEnvironmentVariable;
import org.springframework.data.redis.connection.RedisStandaloneConfiguration;
import org.springframework.data.redis.connection.lettuce.*;
import org.springframework.data.redis.core.StringRedisTemplate;
import io.lettuce.core.resource.DefaultClientResources;
import com.xingjian.travel.internal.ApiException;

/** Real Lua atomicity across independent clients; never flushes shared data. */
@EnabledIfEnvironmentVariable(named="TRAVEL_TEST_REDIS_PASSWORD",matches=".+")
class PlanningRateLimiterTest {
    String namespace;
    DefaultClientResources resources;
    List<LettuceConnectionFactory> factories;
    StringRedisTemplate a,b;
    @BeforeEach void connect() {
        namespace="test_"+UUID.randomUUID().toString().replace("-","");
        resources=DefaultClientResources.builder().ioThreadPoolSize(2).computationThreadPoolSize(2).build();
        factories=new ArrayList<>();a=client();b=client();
    }
    StringRedisTemplate client() {
        var config=new RedisStandaloneConfiguration("127.0.0.1",Integer.parseInt(System.getenv().getOrDefault("TRAVEL_REDIS_PORT","56379")));
        config.setPassword(System.getenv("TRAVEL_TEST_REDIS_PASSWORD"));config.setDatabase(15);
        var options=LettuceClientConfiguration.builder().clientResources(resources).commandTimeout(Duration.ofSeconds(2)).build();
        var factory=new LettuceConnectionFactory(config,options);factory.afterPropertiesSet();factory.start();factories.add(factory);
        return new StringRedisTemplate(factory);
    }
    @AfterEach void cleanup() {
        try { var keys=a.keys(namespace+":*");if(keys!=null&&!keys.isEmpty())a.delete(keys); }
        finally { for(var f:factories)f.destroy();resources.shutdown(); }
    }
    @Test void userLimitIsAtomicAcrossClientsAndConcurrentRequests() throws Exception {
        var one=new PlanningRateLimiter(a,namespace,3,30000,100,30000);
        var two=new PlanningRateLimiter(b,namespace,3,30000,100,30000);
        var pool=Executors.newFixedThreadPool(8);
        try {
            var jobs=new ArrayList<Callable<Boolean>>();
            for(int i=0;i<16;i++){var limiter=i%2==0?one:two;jobs.add(()->{try{limiter.acquire("alice");return true;}catch(RateLimitException e){assertThat(e.retryAfter()).isPositive();return false;}});}
            int accepted=0;for(var f:pool.invokeAll(jobs))if(f.get())accepted++;
            assertThat(accepted).isEqualTo(3);
            two.acquire("bob"); // per-user identity is independent
        } finally {pool.shutdownNow();}
    }
    @Test void globalLimitIsSharedAndRejectedCallsDoNotConsumeUserQuota() {
        var one=new PlanningRateLimiter(a,namespace,5,30000,2,30000);
        var two=new PlanningRateLimiter(b,namespace,5,30000,2,30000);
        one.acquire("alice");two.acquire("bob");
        assertThatThrownBy(()->one.acquire("carol")).isInstanceOf(RateLimitException.class);
        assertThat(a.keys(namespace+":*user:*")).hasSize(2);
    }
    @Test void expiredWindowsPermitRequestsAgain() throws Exception {
        var limiter=new PlanningRateLimiter(a,namespace,1,500,100,500);
        limiter.acquire("alice");assertThatThrownBy(()->limiter.acquire("alice")).isInstanceOf(RateLimitException.class);
        Thread.sleep(600);
        limiter.acquire("alice");
    }
    @Test void redisFailureDoesNotFallBackToAnUnprotectedRequest() {
        var broken=mock(StringRedisTemplate.class);
        when(broken.execute(any(org.springframework.data.redis.core.script.RedisScript.class),anyList(),any(Object[].class)))
            .thenThrow(new org.springframework.data.redis.RedisConnectionFailureException("private-password"));
        var limiter=new PlanningRateLimiter(broken,namespace,1,1000,1,1000);
        assertThatThrownBy(()->limiter.acquire("alice")).isInstanceOfSatisfying(ApiException.class,e->{
            assertThat(e.status()).isEqualTo(503);assertThat(e.code()).isEqualTo("rate_limit_unavailable");
            assertThat(e.getMessage()).doesNotContain("private-password");
        });
    }
}
