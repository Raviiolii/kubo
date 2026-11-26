#!/usr/bin/env bash
# Kubo — canal de Roku: empaqueta y (opcional) instala en la TV.
#   ./build.sh              -> solo empaqueta app/kubo.zip
#   ./build.sh install      -> empaqueta e instala por el dev installer de la Roku
# Requiere: developer mode en la TV + ROKU_DEV_PASS (la contraseña que pusiste).
set -euo pipefail
cd "$(dirname "$0")"
TV="${ROKU_IP:-X01200FCFL11.local}"
IP=$(getent hosts "$TV" | awk '{print $1; exit}'); IP="${IP:-$TV}"

rm -f kubo.zip
(cd app && zip -qr ../kubo.zip .)
echo "kubo.zip $(du -h kubo.zip | cut -f1)"

if [ "${1:-}" = "install" ]; then
  : "${ROKU_DEV_PASS:?exporta ROKU_DEV_PASS con la contraseña de developer mode}"
  # ojo: la Roku usa Digest, no Basic
  curl -s --digest -u "rokudev:$ROKU_DEV_PASS" \
    -F "mysubmit=Install" -F "archive=@kubo.zip;type=application/zip" \
    "http://$IP/plugin_install" | grep -oE "Install Success|Install Failure" | head -1
  curl -s -o /dev/null -d '' "http://$IP:8060/launch/dev"
  echo "lanzado en la TV ($IP)"
fi
