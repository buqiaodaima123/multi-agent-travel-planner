package com.xingjian.travel.account;

import org.springframework.beans.factory.annotation.Value;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.session.web.http.CookieSerializer;
import org.springframework.session.web.http.DefaultCookieSerializer;

/** Shared Redis sessions retain the existing browser cookie contract. */
@Configuration
public class SessionConfiguration {
    @Bean
    CookieSerializer cookieSerializer(@Value("${TRAVEL_COOKIE_SECURE:false}") boolean secure) {
        var cookie = new DefaultCookieSerializer();
        cookie.setCookieName("JSESSIONID");
        cookie.setCookiePath("/");
        cookie.setUseHttpOnlyCookie(true);
        cookie.setUseSecureCookie(secure);
        cookie.setSameSite("Lax");
        return cookie;
    }
}
