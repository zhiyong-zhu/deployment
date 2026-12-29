FROM eclipse-temurin:17-jre-jammy

LABEL maintainer="CICT Team"

WORKDIR /app

RUN groupadd --system --gid 10001 cict \
    && useradd --system --uid 10001 --gid 10001 --home-dir /app cict \
    && mkdir -p /data/logs \
    && chown -R cict:cict /app /data/logs

COPY --chown=cict:cict app.jar /app/app.jar

COPY application.properties /etc/cict/application.properties

EXPOSE 9090

USER cict

# 外部文件放在最后，覆盖 jar 内 application.properties 的 localhost:3306。
# Spring Boot 3.2 对不带 file: 的 additional-location 不会保证压过 jar 里的同名配置。
ENTRYPOINT ["java", "-jar", "/app/app.jar", "--spring.config.location=optional:classpath:/,optional:classpath:/config/,optional:file:/etc/cict/application.properties"]
