ARG MAVEN_IMAGE=maven:3.9-eclipse-temurin-17
ARG JRE_IMAGE=eclipse-temurin:17-jre-jammy
FROM $MAVEN_IMAGE AS build
WORKDIR /src
COPY server/pom.xml .
COPY server/src ./src
RUN --mount=type=cache,target=/root/.m2 mvn -B -q -Dmaven.wagon.http.retryHandler.count=3 -DskipTests package

FROM $JRE_IMAGE
WORKDIR /opt/travel
COPY --from=build /src/target/travel-server-0.1.0.jar /opt/travel/server.jar
COPY frontend/ /opt/travel/frontend/
USER 10001:10001
ENTRYPOINT ["java","-XX:MaxRAMPercentage=70","-jar","/opt/travel/server.jar"]
