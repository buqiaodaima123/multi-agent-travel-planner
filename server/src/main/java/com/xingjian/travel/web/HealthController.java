package com.xingjian.travel.web;

import java.util.Map;
import org.springframework.http.ResponseEntity;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.amqp.core.AmqpAdmin;
import org.springframework.beans.factory.annotation.Value;

import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

@RestController
@RequestMapping("/api")
public class HealthController {

    private final JdbcTemplate database;
    private final StringRedisTemplate redis;
    private final AmqpAdmin broker;
    private final boolean queued;

    public HealthController(JdbcTemplate database, StringRedisTemplate redis,
                            AmqpAdmin broker,@Value("${travel.planning-queue.enabled}") boolean queued) {
        this.database=database;
        this.redis=redis;
        this.broker=broker;
        this.queued=queued;
    }

    @GetMapping("/health")
    public Map<String, Object> health() {
        return Map.of(
                "status", "ok",
                "service", "travel-server",
                "authenticationRequired", true);
    }

    @GetMapping("/ready")
    public ResponseEntity<Map<String,String>> ready(){
        try{
            database.queryForObject("SELECT 1", Integer.class);
            if(!"PONG".equals(redis.execute((org.springframework.data.redis.core.RedisCallback<String>) connection->connection.ping())))
                return unavailable();
            if(queued && broker.getQueueProperties(PlanningPublisher.QUEUE)==null)return unavailable();
            return ResponseEntity.ok(Map.of("status","ready"));
        }catch(RuntimeException e){return unavailable();}
    }

    private ResponseEntity<Map<String,String>> unavailable(){
        return ResponseEntity.status(503).body(Map.of("status","not_ready"));
    }
}
