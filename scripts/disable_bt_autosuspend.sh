#!/usr/bin/env bash
# Bluetooth USB アダプタ（デフォルト: Realtek 0bda:b85b）の USB 自動サスペンドを無効化するスクリプト

set -euo pipefail

VENDOR_ID=$(printf '%s' "${1:-0bda}" | tr '[:upper:]' '[:lower:]')
PRODUCT_ID=$(printf '%s' "${2:-b85b}" | tr '[:upper:]' '[:lower:]')

if ! [[ "$VENDOR_ID" =~ ^[0-9a-f]{4}$ ]] || ! [[ "$PRODUCT_ID" =~ ^[0-9a-f]{4}$ ]]; then
  echo "Error: VENDOR_ID と PRODUCT_ID は 4 桁の 16 進数 (例: 0bda b85b) で指定してください。" >&2
  echo "Usage: sudo bash $0 [VENDOR_ID PRODUCT_ID]" >&2
  exit 1
fi

if [ "$EUID" -ne 0 ]; then
  echo "Error: このスクリプトは sudo で実行してください。" >&2
  echo "Usage: sudo bash $0 [VENDOR_ID PRODUCT_ID]" >&2
  exit 1
fi

echo "==> 恒久的な udev ルールを作成中 (/etc/udev/rules.d/50-bt-no-autosuspend.rules, ${VENDOR_ID}:${PRODUCT_ID})..."
cat << EOF > /etc/udev/rules.d/50-bt-no-autosuspend.rules
# Disable USB autosuspend for Bluetooth adapter to prevent dropouts
ACTION=="add|change", SUBSYSTEM=="usb", ATTR{idVendor}=="${VENDOR_ID}", ATTR{idProduct}=="${PRODUCT_ID}", TEST=="power/control", ATTR{power/control}="on"
EOF

echo "==> udev ルールを再読み込み中..."
udevadm control --reload
udevadm trigger --subsystem-match=usb

echo "==> 現在接続されている対象デバイスの power/control を確認・設定中..."
FOUND=0
for d in /sys/bus/usb/devices/*; do
  if [ -f "$d/idVendor" ] && [ -f "$d/idProduct" ]; then
    v=$(cat "$d/idVendor")
    p=$(cat "$d/idProduct")
    if [ "$v" = "$VENDOR_ID" ] && [ "$p" = "$PRODUCT_ID" ]; then
      FOUND=1
      if [ -w "$d/power/control" ]; then
        echo "on" > "$d/power/control"
        echo "  - $d: power/control = $(cat "$d/power/control")"
      else
        echo "  - $d: power/control に書き込めません（スキップ）" >&2
      fi
    fi
  fi
done

if [ "$FOUND" -eq 1 ]; then
  echo "==> 完了: Bluetooth アダプタの USB サスペンドが無効化されました (再起動後も維持されます)。"
else
  echo "==> 完了: udev ルールを配置しました (対象デバイスは次回接続時/起動時に適用されます)。"
fi
