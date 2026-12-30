# What a database server of CloudX has, for tests/database/test_agent_replicas.py: docker build -t cloudx-test-db tests/database/server
FROM ubuntu:24.04
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y postgresql mariadb-server python3-minimal curl openssl procps && rm -rf /var/lib/apt/lists/*
COPY systemctl /usr/bin/systemctl
RUN chmod 755 /usr/bin/systemctl
CMD ["sleep", "900"]
