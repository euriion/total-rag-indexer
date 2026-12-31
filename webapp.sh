#!/bin/bash
# 이 Mac 에서 관리 화면, 스케줄러, DB 를 켜고 끈다.
#   ./webapp.sh start | stop | status | logs | admin 이름 | cmd <doc-indexer 명령>
# DB 는 유닉스 소켓으로만 열려 네트워크에서 접속할 수 없고, 화면은 127.0.0.1 에만 열린다.
set -euo pipefail
cd "$(dirname "$0")"

HOME_DIR="$HOME/Library/Application Support/total-rag-indexer"   # DB 와 키. 이 폴더는 동기화되므로 밖에 둔다
PG=/Applications/Postgres.app/Contents/Versions/19/bin
RUN="$HOME_DIR/run"; LOGS="$HOME_DIR/logs"; DATA="$HOME_DIR/pgdata"
PORT="${WEBAPP_PORT:-8080}"
mkdir -p "$RUN" "$LOGS"; chmod 700 "$HOME_DIR" "$RUN"

export DATABASE_URL="host='$RUN' dbname=doc_indexer"
export LAYOUT_CHUNKER_TOKENIZER="$PWD/.cache/gemma3.spiece.model"
export PADDLE_PDX_CACHE_HOME="$PWD/.cache/paddlex" HF_HOME="$PWD/.cache/hf"
export SSL_CERT_FILE=/etc/ssl/cert.pem PYTHONUNBUFFERED=1
KEY="$HOME_DIR/secret.key"
[ -f "$KEY" ] && DOC_INDEXER_SECRET_KEY="$(cat "$KEY")" && export DOC_INDEXER_SECRET_KEY

indexer() { .venv/bin/python -m doc_indexer -c doc-indexer.local.yaml "$@"; }

# pid 파일의 번호가 다른 프로그램에 다시 쓰였을 수 있어 이름까지 확인한다
alive() {
  local pid; pid="$(cat "$RUN/$1.pid" 2>/dev/null)" || return 1
  ps -o command= -p "$pid" 2>/dev/null | grep -q "doc_indexer .* $1"
}

launch() {
  if alive "$1"; then echo "$1: 이미 켜져 있습니다"; return; fi
  nohup .venv/bin/python -m doc_indexer -c doc-indexer.local.yaml "$@" >>"$LOGS/$1.log" 2>&1 </dev/null &
  echo $! >"$RUN/$1.pid"
}

halt() {
  if alive "$1"; then
    local pid; pid="$(cat "$RUN/$1.pid")"; kill "$pid"
    for _ in $(seq 20); do ps -p "$pid" >/dev/null || break; sleep 0.5; done
  fi
  : >"$RUN/$1.pid"
}

db_start() {
  if [ ! -d "$DATA" ]; then
    "$PG/initdb" -D "$DATA" -E UTF8 --locale=C --auth-local=peer --auth-host=reject >"$LOGS/initdb.log"
    printf "listen_addresses = ''\nunix_socket_directories = '%s'\nunix_socket_permissions = 0700\n" "$RUN" >>"$DATA/postgresql.conf"
  fi
  "$PG/pg_ctl" -D "$DATA" status >/dev/null || "$PG/pg_ctl" -D "$DATA" -w -l "$LOGS/postgres.log" start >/dev/null
  "$PG/psql" -h "$RUN" -d postgres -Atc "SELECT 1 FROM pg_database WHERE datname='doc_indexer'" | grep -q 1 \
    || "$PG/createdb" -h "$RUN" doc_indexer
}

case "${1:-}" in
  start)
    if [ ! -f "$KEY" ]; then
      (umask 077; .venv/bin/python -m doc_indexer -c doc-indexer.local.yaml gen-key >"$KEY")
      DOC_INDEXER_SECRET_KEY="$(cat "$KEY")"; export DOC_INDEXER_SECRET_KEY
    fi
    db_start
    indexer init
    launch web --port "$PORT"; launch scheduler
    for _ in $(seq 40); do curl -fs "http://127.0.0.1:$PORT/healthz" >/dev/null && break; sleep 0.5; done
    "$0" status
    [ -n "$(indexer user list)" ] || echo "아직 사용자가 없습니다. 먼저 ./webapp.sh admin 이름 을 실행하세요" ;;
  stop)
    halt scheduler; halt web
    [ ! -d "$DATA" ] || "$PG/pg_ctl" -D "$DATA" -m fast stop >/dev/null 2>&1 || true
    echo "모두 껐습니다. 색인한 내용은 남아 있습니다" ;;
  status)
    alive web && echo "관리 화면: 켜짐  http://127.0.0.1:$PORT" || echo "관리 화면: 꺼짐"
    alive scheduler && echo "스케줄러: 켜짐" || echo "스케줄러: 꺼짐"
    "$PG/pg_ctl" -D "$DATA" status >/dev/null 2>&1 && echo "DB: 켜짐" || echo "DB: 꺼짐" ;;
  logs) tail -n 40 "$LOGS/web.log" "$LOGS/scheduler.log" ;;
  admin)
    [ -n "${2:-}" ] || { echo "사용법: ./webapp.sh admin 이름"; exit 1; }
    db_start; indexer user add "$2" --role admin ;;
  cmd) shift; indexer "$@" ;;
  *) sed -n '2,4p' "$0"; exit 1 ;;
esac
