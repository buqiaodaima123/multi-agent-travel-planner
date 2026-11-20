package com.xingjian.travel.account;

import java.security.Principal;
import java.util.*;
import java.nio.charset.StandardCharsets;
import jakarta.servlet.http.*;
import org.springframework.context.annotation.*;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.dao.DuplicateKeyException;
import org.springframework.security.config.annotation.web.builders.HttpSecurity;
import org.springframework.security.web.SecurityFilterChain;
import org.springframework.security.web.context.*;
import org.springframework.security.web.csrf.CsrfToken;
import org.springframework.security.core.context.*;
import org.springframework.security.core.userdetails.*;
import org.springframework.security.authentication.UsernamePasswordAuthenticationToken;
import org.springframework.security.crypto.bcrypt.BCryptPasswordEncoder;
import org.springframework.security.crypto.password.PasswordEncoder;
import org.springframework.web.bind.annotation.*;
import org.springframework.stereotype.Service;
import org.springframework.beans.factory.annotation.Value;
import com.xingjian.travel.internal.ApiException;

@Configuration
public class AccountModule {
    @Bean PasswordEncoder passwordEncoder() { return new BCryptPasswordEncoder(); }
    @Bean SecurityContextRepository contextRepository() { return new HttpSessionSecurityContextRepository(); }
    @Bean SecurityFilterChain security(HttpSecurity http, SecurityContextRepository repository,
                                      @Value("${management.server.port}") int managementPort,
                                      @Value("${server.port}") int appPort,
                                      @Value("${travel.metrics.internal-network:false}") boolean metricsNetwork) throws Exception {
        if(managementPort==appPort||managementPort==0)throw new IllegalStateException("Use a distinct management port or disable it with -1");
        return http.securityContext(c->c.securityContextRepository(repository))
            .authorizeHttpRequests(a->a.requestMatchers(request->request.getLocalPort()==managementPort
                && (metricsNetwork||"127.0.0.1".equals(request.getRemoteAddr())) && "/actuator/prometheus".equals(request.getServletPath())).permitAll()
                .requestMatchers("/actuator/**").denyAll()
                .requestMatchers("/","/static/**","/api/auth/**","/api/health","/api/ready","/error").permitAll().anyRequest().authenticated())
            .requestCache(c->c.disable())
            .exceptionHandling(e->e.authenticationEntryPoint((req,res,ex)->{res.setStatus(401);res.setContentType("application/json;charset=UTF-8");res.getWriter().write("{\"error\":{\"code\":\"unauthenticated\",\"message\":\"请先登录\"}}");})
                .accessDeniedHandler((req,res,ex)->{res.setStatus(403);res.setContentType("application/json;charset=UTF-8");res.getWriter().write("{\"error\":{\"code\":\"forbidden\",\"message\":\"请求已失效，请刷新页面后重试\"}}");}))
            .logout(l->l.logoutUrl("/api/auth/logout").invalidateHttpSession(true).deleteCookies("JSESSIONID").logoutSuccessHandler((req,res,auth)->res.setStatus(204)))
            .build();
    }

    @Service
    public static class Accounts implements UserDetailsService {
        private final JdbcTemplate db; private final PasswordEncoder passwords;
        public Accounts(JdbcTemplate db,PasswordEncoder passwords) { this.db=db;this.passwords=passwords; }
        public Map<String,String> register(String username,String password) {
            if(username==null||!username.matches("[a-z0-9_]{3,32}"))throw new ApiException(400,"invalid_username","用户名需为3–32位小写字母、数字或下划线");
            if(password==null||password.length()<8||password.getBytes(StandardCharsets.UTF_8).length>72)throw new ApiException(400,"invalid_password","密码至少8位，UTF-8长度不超过72字节");
            String id="u_"+UUID.randomUUID().toString().replace("-","");
            try { db.update("INSERT INTO app_user(id,username,password_hash) VALUES(?,?,?)",id,username,passwords.encode(password)); }
            catch(DuplicateKeyException e) { throw new ApiException(409,"username_taken","这个用户名已被使用"); }
            return Map.of("id",id,"username",username);
        }
        @Override public UserDetails loadUserByUsername(String username) {
            return db.query("SELECT id,password_hash FROM app_user WHERE username=?",(rs,n)->User.withUsername(rs.getString("id")).password(rs.getString("password_hash")).roles("USER").build(),username)
                .stream().findFirst().orElseThrow(()->new UsernameNotFoundException("账号或密码不正确"));
        }
        public Map<String,String> profile(String id) {
            return db.query("SELECT id,username FROM app_user WHERE id=?",(rs,n)->Map.of("id",rs.getString("id"),"username",rs.getString("username")),id).stream().findFirst().orElseThrow(()->new ApiException(401,"unauthenticated","请重新登录"));
        }
    }

    @RestController
    @RequestMapping("/api/auth")
    public static class Auth {
        public record Credentials(String username,String password) {}
        private final Accounts accounts; private final PasswordEncoder passwords; private final SecurityContextRepository repository;
        public Auth(Accounts accounts,PasswordEncoder passwords,SecurityContextRepository repository) { this.accounts=accounts;this.passwords=passwords;this.repository=repository; }
        @GetMapping("/session") public Map<String,Object> session(Principal principal,CsrfToken token) {
            Map<String,Object> result=new LinkedHashMap<>();result.put("user",principal==null?null:accounts.profile(principal.getName()));result.put("csrfToken",token.getToken());return result;
        }
        @PostMapping("/register") public Map<String,String> register(@RequestBody Credentials input) { return accounts.register(input.username(),input.password()); }
        @PostMapping("/login") public Map<String,String> login(@RequestBody Credentials input,HttpServletRequest request,HttpServletResponse response) {
            UserDetails user;
            try { user=accounts.loadUserByUsername(input.username()); }
            catch(UsernameNotFoundException e) { throw new ApiException(401,"bad_credentials","账号或密码不正确"); }
            if(input.password()==null||!passwords.matches(input.password(),user.getPassword()))throw new ApiException(401,"bad_credentials","账号或密码不正确");
            if(request.getSession(false)!=null)request.changeSessionId();
            var context=SecurityContextHolder.createEmptyContext();context.setAuthentication(UsernamePasswordAuthenticationToken.authenticated(user,null,user.getAuthorities()));
            SecurityContextHolder.setContext(context);repository.saveContext(context,request,response);return accounts.profile(user.getUsername());
        }
    }
}
