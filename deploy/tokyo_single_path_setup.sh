#!/usr/bin/env bash
# ==============================================================================
# أمر إعداد خادم طوكيو الثابت (بدون SSH يدوي — يُلصق مرة واحدة في لوحة المزوّد)
# يولّد زوج مفاتيح Ed25519 على الخادم بصلاحيات 600 خارج git ويطبع المفتاح العام فقط.
# ==============================================================================
set -euo pipefail

KEY_DIR="/etc/trilunair/keys"
PRIV_KEY="${KEY_DIR}/binance_ed25519_private.pem"
PUB_KEY="${KEY_DIR}/binance_ed25519_public.pem"

sudo mkdir -p "${KEY_DIR}"
sudo chmod 700 "${KEY_DIR}"

if [ ! -f "${PRIV_KEY}" ]; then
  sudo openssl genpkey -algorithm Ed25519 -out "${PRIV_KEY}"
  sudo chmod 600 "${PRIV_KEY}"
  sudo openssl pkey -in "${PRIV_KEY}" -pubout -out "${PUB_KEY}"
  sudo chmod 644 "${PUB_KEY}"
fi

echo "=== PUBLIC KEY (COPY TO BINANCE SPOT API KEY ONLY) ==="
sudo cat "${PUB_KEY}"
echo "=== SERVER STATIC EGRESS IP ==="
curl -fsS https://api.ipify.org; echo ""
