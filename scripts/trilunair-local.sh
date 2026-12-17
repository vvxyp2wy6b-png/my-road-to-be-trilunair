#!/bin/zsh
# تشغيل المنصة على هذا الجهاز فقط. لا يفتح المنفذ للشبكة.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
HOST="127.0.0.1"
PORT="8765"
PIDFILE="$ROOT/backend/data/trilunair-local.pid"

listening() {
  lsof -nP -iTCP:"$PORT" -sTCP:LISTEN 2>/dev/null | awk 'NR>1 {print $2}' | head -n 1
}

status() {
  local pid
  pid="$(listening || true)"
  if [[ -n "$pid" ]]; then
    echo "الخادم يعمل على http://${HOST}:${PORT}/ (pid ${pid})"
    curl -fsS "http://${HOST}:${PORT}/api/health" >/dev/null && echo "قاعدة البيانات والخادم يستجيبان." || echo "الخادم يستمع لكن فحص الصحة لم ينجح."
  else
    echo "الخادم متوقف. افتحه بالأمر: scripts/trilunair-local.sh start"
    return 1
  fi
}

stop() {
  local pid
  pid="$(listening || true)"
  if [[ -n "$pid" ]]; then
    kill "$pid"
    echo "تم إيقاف الخادم ${pid}."
  else
    echo "لا توجد نسخة تعمل على المنفذ ${PORT}."
  fi
  rm -f "$PIDFILE"
}

start() {
  local pid
  pid="$(listening || true)"
  if [[ -n "$pid" ]]; then
    echo "نسخة تعمل بالفعل على المنفذ ${PORT} (pid ${pid}). لن تُشغَّل نسخة ثانية."
    return 0
  fi
  cd "$ROOT/backend"
  nohup .venv/bin/python -m uvicorn app.main:app --host "$HOST" --port "$PORT" >"$ROOT/backend/data/trilunair-local.log" 2>&1 &
  echo $! >"$PIDFILE"
  sleep 1
  status
}

case "${1:-status}" in
  start) start ;;
  stop) stop ;;
  restart) stop; start ;;
  status) status ;;
  *) echo "الاستخدام: scripts/trilunair-local.sh start|stop|restart|status"; exit 2 ;;
esac
