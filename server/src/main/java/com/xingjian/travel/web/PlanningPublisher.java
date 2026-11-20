package com.xingjian.travel.web;

import java.nio.charset.StandardCharsets;
import java.util.concurrent.TimeUnit;
import org.springframework.amqp.core.*;
import org.springframework.amqp.rabbit.connection.CorrelationData;
import org.springframework.amqp.rabbit.core.RabbitTemplate;
import org.springframework.amqp.rabbit.core.RabbitAdmin;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.scheduling.annotation.EnableScheduling;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.support.TransactionTemplate;

@Configuration(proxyBeanMethods = false)
@EnableScheduling
@ConditionalOnProperty(name = "travel.planning-queue.enabled", havingValue = "true")
class PlanningPublisher {
    static final String QUEUE = "xingjian.planning.v1";
    static final String DEAD = QUEUE + ".dead";

    private final JdbcTemplate db;
    private final TransactionTemplate transaction;
    private final RabbitTemplate rabbit;
    private final RabbitAdmin admin;
    private long nextDeclaration;
    private long nextRecoveryScan;
    private boolean declared;

    PlanningPublisher(JdbcTemplate db, PlatformTransactionManager manager, RabbitTemplate rabbit, AmqpAdmin admin) {
        this.db = db;
        this.transaction = new TransactionTemplate(manager);
        this.rabbit = rabbit;
        this.admin = (RabbitAdmin) admin;
    }

    @Bean
    Declarables planningQueues() {
        return new Declarables(
            QueueBuilder.durable(QUEUE).quorum().maxLength(200).overflow(QueueBuilder.Overflow.rejectPublish)
                .withArgument("x-delivery-limit", -1).deadLetterExchange("").deadLetterRoutingKey(DEAD).build(),
            QueueBuilder.durable(DEAD).quorum().maxLength(1000).build());
    }

    @Scheduled(fixedDelay = 300)
    void publishPending() {
        if (!declared) {
            if (System.nanoTime()<nextDeclaration) return;
            try {
                admin.initialize();
                declared = true;
            } catch (org.springframework.amqp.AmqpException e) {
                nextDeclaration = System.nanoTime()+TimeUnit.SECONDS.toNanos(3);
                return;
            }
        }
        if(System.nanoTime()>=nextRecoveryScan){
            nextRecoveryScan=System.nanoTime()+TimeUnit.SECONDS.toNanos(3);
            db.update("""
                UPDATE planning_dispatch d SET published_at=NULL,next_publish_at=clock_timestamp()
                FROM planning_task t WHERE t.id=d.task_id AND t.status IN ('running','cancelling')
                AND (t.lease_until IS NULL OR t.lease_until<=clock_timestamp())
                AND d.published_at<clock_timestamp()-interval '10 seconds'
                """);
        }
        for (int batch = 0; batch < 8 && Boolean.TRUE.equals(transaction.execute(status -> publishOne())); batch++) {
        }
    }

    private boolean publishOne() {
        var rows = db.queryForList("""
            SELECT d.task_id,d.publish_attempts FROM planning_dispatch d JOIN planning_task t ON t.id=d.task_id
            WHERE d.published_at IS NULL AND d.next_publish_at<=CURRENT_TIMESTAMP
            AND (t.status='queued' OR (t.status IN ('running','cancelling') AND (t.lease_until IS NULL OR t.lease_until<=clock_timestamp())))
            ORDER BY d.next_publish_at,d.task_id LIMIT 1 FOR UPDATE OF d SKIP LOCKED
            """);
        if (rows.isEmpty()) return false;
        var row = rows.get(0);
        String id = (String) row.get("task_id");
        var correlation = new CorrelationData();
        var message = MessageBuilder.withBody(id.getBytes(StandardCharsets.US_ASCII)).setMessageId(id)
            .setContentType(MessageProperties.CONTENT_TYPE_TEXT_PLAIN).setDeliveryMode(MessageDeliveryMode.PERSISTENT).build();
        boolean accepted = false;
        long started=System.nanoTime();
        try {
            rabbit.send("", QUEUE, message, correlation);
            accepted = correlation.getFuture().get(3, TimeUnit.SECONDS).isAck() && correlation.getReturned() == null;
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        } catch (Exception ignored) {
        }
        if (accepted) {
            db.update("UPDATE planning_dispatch SET published_at=CURRENT_TIMESTAMP,publish_attempts=publish_attempts+1 WHERE task_id=?", id);
        } else {
            int delay = 1 << Math.min(5, (Integer) row.get("publish_attempts"));
            db.update("UPDATE planning_dispatch SET publish_attempts=publish_attempts+1,next_publish_at=CURRENT_TIMESTAMP + (? * INTERVAL '1 second') WHERE task_id=?", delay, id);
        }
        PlanningTrace.record(db,id,0,"rabbitmq","publish",accepted?"confirmed":"retry",
            TimeUnit.NANOSECONDS.toMillis(System.nanoTime()-started));
        return accepted;
    }
}
