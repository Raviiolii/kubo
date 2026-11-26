#!/usr/bin/env bash
# Kubo OS — aprovisiona CUALQUIER Kodi (CoreELEC/LibreELEC/Flatpak/Android) por JSON-RPC.
# Deja el aparato en español, con el hub Kubo instalado y el webserver abierto a la LAN,
# para que la TV solo tenga que mostrar HDMI.
#
#   ./provision.sh --host http://[::1]:8080
#   ./provision.sh --host http://192.168.68.50:8080 --addons ~/kubo/repo/addons --profile /storage/.kodi
set -uo pipefail

HOST="http://[::1]:8080"; ADDONS=""; PROFILE=""
while [ $# -gt 0 ]; do
  case "$1" in
    --host) HOST="$2"; shift 2;;
    --addons) ADDONS="$2"; shift 2;;
    --profile) PROFILE="$2"; shift 2;;   # ruta al userdata del Kodi destino (si es local)
    *) echo "uso: $0 [--host URL] [--addons DIR] [--profile USERDATA]"; exit 2;;
  esac
done
RPC="$HOST/jsonrpc"
say(){ printf '%s\n' "$*"; }
rpc(){ curl -s -m8 -X POST "$RPC" -H 'Content-Type: application/json' -d "$1"; }

ver=$(rpc '{"jsonrpc":"2.0","id":1,"method":"Application.GetProperties","params":{"properties":["version"]}}')
if ! grep -q '"result"' <<<"$ver"; then
  say "ERROR: no hay Kodi respondiendo en $HOST"; exit 1
fi
say "Kodi: $ver"

setv(){ # $1 setting, $2 value (JSON)
  r=$(rpc "{\"jsonrpc\":\"2.0\",\"id\":9,\"method\":\"Settings.SetSettingValue\",\"params\":{\"setting\":\"$1\",\"value\":$2}}")
  printf '  %-28s %s\n' "$1" "$(grep -oE '"result":[a-z]+|"message":"[^"]*"' <<<"$r" | head -1)"
}

say "-- idioma y red --"
setv locale.language '"resource.language.es_mx"'
setv locale.country '"Mexico"'
setv services.webserver 'true'
# NO tocar services.webserverport en caliente: Kodi renegocia el bind y se queda
# en un puerto raro (visto: 8095 y respuestas 204 vacías) hasta reiniciar.
setv services.webserverauthentication 'false'
setv services.webserverusername '"kodi"'

if [ -n "$ADDONS" ]; then
  if [ -z "$PROFILE" ]; then
    say "  (addons: dime --profile <userdata> para copiarlos)"
  else
    say "-- addons -> $PROFILE/addons --"
    for d in "$ADDONS"/*/; do
      n=$(basename "$d")
      if [ -d "$d" ]; then cp -r "$d" "$PROFILE/addons/"; say "  + $n"; fi
    done
    say "  reinicia Kodi para que los detecte"
  fi
fi

say "-- resumen --"
rpc '{"jsonrpc":"2.0","id":2,"method":"Settings.GetSettingValue","params":{"setting":"locale.language"}}'
rpc '{"jsonrpc":"2.0","id":3,"method":"Settings.GetSettingValue","params":{"setting":"services.webserver"}}'
say "listo"
