#!/usr/bin/env bash
# Native PostgreSQL, Redis and Kafka for development on a machine where Docker is not available.
# The supported path is `docker compose up`; this script exists because the author's laptop could not run it.
# Usage: scripts/dev-infra.sh start|stop|status   (env: FC_INFRA_DIR, PG_BIN, KAFKA_HOME, REDIS_HOME)
set -euo pipefail

ROOT="${FC_INFRA_DIR:-$LOCALAPPDATA/freshcast}"
PG_BIN="${PG_BIN:-/c/Program Files/PostgreSQL/18/bin}"
KAFKA_HOME="${KAFKA_HOME:-$LOCALAPPDATA/ghost-fleet/kafka}"
REDIS_HOME="${REDIS_HOME:-$ROOT/dl/redis/Redis-8.10.2-Windows-x64-msys2}"
PG_PORT=54350 REDIS_PORT=63850 KAFKA_PORT=19350 CTRL_PORT=19351

start() {
  mkdir -p "$ROOT"
  if [ ! -d "$ROOT/pg" ]; then
    "$PG_BIN/initdb" -D "$ROOT/pg" -U postgres -A trust -E UTF8 > "$ROOT/initdb.log"
    printf "port = %s\nlisten_addresses = '127.0.0.1'\nshared_buffers = 256MB\nmax_connections = 60\n" "$PG_PORT" >> "$ROOT/pg/postgresql.conf"
  fi
  "$PG_BIN/pg_ctl" -D "$ROOT/pg" -l "$ROOT/pg.log" status > /dev/null 2>&1 || ("$PG_BIN/pg_ctl" -D "$ROOT/pg" -l "$ROOT/pg.log" start > /dev/null &)

  if ! "$REDIS_HOME/redis-cli.exe" -p $REDIS_PORT ping > /dev/null 2>&1; then
    # maxmemory + allkeys-lru: Redis is a cache here, so under pressure it evicts rather than refusing writes.
    (cd "$REDIS_HOME" && ./redis-server.exe --port $REDIS_PORT --bind 127.0.0.1 --save "" --appendonly no \
      --maxmemory 256mb --maxmemory-policy allkeys-lru > "$ROOT/redis.log" 2>&1 &)
  fi

  if [ ! -f "$ROOT/kafka.properties" ]; then
    local data; data="$(cygpath -m "$ROOT/kafka-data")"
    cat > "$ROOT/kafka.properties" <<EOF
process.roles=broker,controller
node.id=1
controller.quorum.bootstrap.servers=localhost:$CTRL_PORT
listeners=PLAINTEXT://127.0.0.1:$KAFKA_PORT,CONTROLLER://127.0.0.1:$CTRL_PORT
advertised.listeners=PLAINTEXT://127.0.0.1:$KAFKA_PORT,CONTROLLER://127.0.0.1:$CTRL_PORT
inter.broker.listener.name=PLAINTEXT
controller.listener.names=CONTROLLER
listener.security.protocol.map=CONTROLLER:PLAINTEXT,PLAINTEXT:PLAINTEXT
log.dirs=$data
num.partitions=1
offsets.topic.replication.factor=1
share.coordinator.state.topic.replication.factor=1
share.coordinator.state.topic.min.isr=1
transaction.state.log.replication.factor=1
transaction.state.log.min.isr=1
auto.create.topics.enable=false
group.initial.rebalance.delay.ms=0
EOF
    (cd "$KAFKA_HOME" && java -cp "libs/*" kafka.tools.StorageTool format --standalone -t "$(java -cp "libs/*" kafka.tools.StorageTool random-uuid)" -c "$(cygpath -m "$ROOT/kafka.properties")")
  fi
  if ! (echo > /dev/tcp/127.0.0.1/$KAFKA_PORT) 2> /dev/null; then
    (cd "$KAFKA_HOME" && java -Xmx512m -Dlog4j2.configurationFile=config/log4j2.yaml -cp "libs/*" kafka.Kafka "$(cygpath -m "$ROOT/kafka.properties")" > "$ROOT/kafka.log" 2>&1 &)
  fi
  status
}

stop() {
  "$PG_BIN/pg_ctl" -D "$ROOT/pg" stop -m fast || true
  "$REDIS_HOME/redis-cli.exe" -p $REDIS_PORT shutdown nosave || true
  # Kafka has no stop script that works here; find the JVM listening on our port.
  local pid; pid=$(netstat -ano | awk -v p=":$KAFKA_PORT" '$2 ~ p"$" && $4 == "LISTENING" {print $5; exit}')
  [ -n "${pid:-}" ] && taskkill //PID "$pid" //F || true
}

status() {
  for _ in $(seq 1 30); do
    if "$PG_BIN/pg_isready" -h 127.0.0.1 -p $PG_PORT -q && "$REDIS_HOME/redis-cli.exe" -p $REDIS_PORT ping > /dev/null 2>&1 \
      && (echo > /dev/tcp/127.0.0.1/$KAFKA_PORT) 2> /dev/null; then
      echo "postgres 127.0.0.1:$PG_PORT  redis 127.0.0.1:$REDIS_PORT  kafka 127.0.0.1:$KAFKA_PORT"
      return 0
    fi
    sleep 1
  done
  echo "not all dependencies are up; logs in $ROOT" >&2
  return 1
}

"${1:-status}"
