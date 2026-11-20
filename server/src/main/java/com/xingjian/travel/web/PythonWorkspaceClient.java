package com.xingjian.travel.web;

import java.time.Duration;
import org.springframework.stereotype.Component;
import org.springframework.http.*;
import org.springframework.http.client.JdkClientHttpRequestFactory;
import org.springframework.web.client.RestClient;
import com.xingjian.travel.config.PythonAgentProperties;
import com.xingjian.travel.internal.InternalSignature;

/** Signed transport only; business decisions live in Java services. */
@Component
public class PythonWorkspaceClient {
    private final RestClient http; private final PythonAgentProperties properties;
    public PythonWorkspaceClient(PythonAgentProperties properties,RestClient.Builder builder){
        this.properties=properties;
        var factory=new JdkClientHttpRequestFactory(java.net.http.HttpClient.newBuilder().version(java.net.http.HttpClient.Version.HTTP_1_1).connectTimeout(Duration.ofSeconds(3)).build());
        factory.setReadTimeout(Duration.ofSeconds(180));http=builder.requestFactory(factory).build();
    }
    public ResponseEntity<byte[]> call(String method,String target,byte[] data,String contentType,String actor){
        var signed=InternalSignature.headers(actor,properties.internalSecret(),method,target,data);
        return http.method(HttpMethod.valueOf(method)).uri(java.net.URI.create(properties.baseUrl()+target))
            .headers(h->{signed.forEach(h::set);if(contentType!=null)h.set(HttpHeaders.CONTENT_TYPE,contentType);}).body(data)
            .exchange((request,response)->{
                var headers=new HttpHeaders();for(String name:new String[]{HttpHeaders.CONTENT_TYPE,HttpHeaders.CONTENT_DISPOSITION,HttpHeaders.CACHE_CONTROL})if(response.getHeaders().containsKey(name))headers.put(name,response.getHeaders().get(name));
                return new ResponseEntity<>(response.getBody().readAllBytes(),headers,response.getStatusCode());
            });
    }
}
