FROM postgres:16-alpine

RUN apk add --no-cache bash curl openssl aws-cli tzdata \
    && cp /usr/share/zoneinfo/Asia/Kolkata /etc/localtime \
    && echo "Asia/Kolkata" > /etc/timezone

COPY backup.sh /usr/local/bin/backup.sh
RUN chmod +x /usr/local/bin/backup.sh

# Runs once per container start; Compose restart policy + cron-like sleep loop.
ENTRYPOINT ["/usr/local/bin/backup.sh"]
