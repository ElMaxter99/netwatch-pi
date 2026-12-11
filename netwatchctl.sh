#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'HELP'
Uso: netwatchctl.sh [comando]

  start       Arranca Netwatch y espera a que esté healthy
  stop        Para solo Netwatch, sin borrar datos
  restart     Reinicia el contenedor (alias: reboot); no reinicia la Pi
  apply       Recrea el contenedor para cargar cambios de .env
  rebuild     Reconstruye la imagen local y vuelve a arrancar
  update      Descarga cambios de GitHub con --ff-only y reconstruye
  status      Muestra el estado Docker, incluso si está parado (por defecto)
  check       Lee el último estado por Ethernet, IP y DNS
  logs        Muestra las últimas 80 líneas
  follow      Sigue los logs hasta Ctrl+C
  mail-test   Envía un correo real de prueba con el proveedor de .env
  help        Muestra esta ayuda
HELP
}

case "${1:-status}" in
  help|-h|--help) usage; exit 0 ;;
  start|stop|restart|reboot|apply|rebuild|update|status|check|logs|follow|mail-test) ;;
  *) usage >&2; exit 2 ;;
esac
if (( $# > 1 )); then
  usage >&2
  exit 2
fi

script=$(readlink -f -- "${BASH_SOURCE[0]}")
cd -- "$(dirname -- "$script")"
if [[ ! -f compose.yaml ]]; then
  echo 'No se encuentra compose.yaml junto al script.' >&2
  exit 1
fi
if ! docker compose version >/dev/null 2>&1; then
  echo 'Necesitas Docker y su complemento Compose.' >&2
  exit 1
fi

case "${1:-status}" in
  start) exec docker compose up -d --wait --wait-timeout 90 netwatch ;;
  stop) exec docker compose stop netwatch ;;
  restart|reboot) exec docker compose restart netwatch ;;
  apply) exec docker compose up -d --force-recreate --wait --wait-timeout 90 netwatch ;;
  rebuild) exec docker compose up -d --build --wait --wait-timeout 90 netwatch ;;
  update)
    git pull --ff-only
    exec docker compose up -d --build --wait --wait-timeout 90 netwatch ;;
  status) exec docker compose ps --all netwatch ;;
  check)
    exec docker compose exec -T netwatch python -c '
import json, os, urllib.request
url = "http://127.0.0.1:" + os.environ.get("PORT", "8788") + "/status"
local = urllib.request.build_opener(urllib.request.ProxyHandler({}))
with local.open(url, timeout=5) as reply:
    print(json.dumps(json.load(reply), ensure_ascii=False, indent=2))
'
    ;;
  logs) exec docker compose logs --tail=80 netwatch ;;
  follow) exec docker compose logs --tail=80 --follow netwatch ;;
  mail-test) exec docker compose exec -T netwatch python alerts.py --test ;;
esac
