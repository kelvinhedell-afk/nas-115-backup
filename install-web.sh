#!/bin/bash
# 安装并启动 WebUI（需要 root）
set -e
ROOT="$(cd "$(dirname "$0")" && pwd)"
PORT=8899
UNIT=/etc/systemd/system/nas2-115-web.service

if [ "$(id -u)" != "0" ]; then
  echo "请用 sudo 运行：sudo /bin/bash $0"
  exit 1
fi

if [ ! -f "$ROOT/web.conf" ]; then
  PASS=$(head -c 32 /dev/urandom | base64 | tr -dc 'a-zA-Z0-9' | head -c 12)
  printf '{"port":%s,"user":"admin","pass":"%s"}\n' "$PORT" "$PASS" > "$ROOT/web.conf"
fi
chmod 600 "$ROOT/web.conf"
chown root:root "$ROOT/web.conf"

PY="$ROOT/.venv/bin/python"
[ -x "$PY" ] || PY=/usr/bin/python3

cat > "$UNIT" <<EOF
[Unit]
Description=NAS to 115 Backup WebUI
After=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=$ROOT
ExecStart=$PY $ROOT/app.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

# 清掉端口上可能残留的非 systemd 实例
OLD=$(ss -ltnp 2>/dev/null | grep ':8899 ' | grep -o 'pid=[0-9]*' | head -1 | cut -d= -f2)
if [ -n "$OLD" ]; then kill "$OLD" 2>/dev/null || true; sleep 1; fi

systemctl daemon-reload
systemctl enable nas2-115-web >/dev/null 2>&1 || true
systemctl restart nas2-115-web
sleep 2

IP=$(hostname -I 2>/dev/null | awk '{print $1}')
PASS=$(python3 -c "import json;print(json.load(open('$ROOT/web.conf'))['pass'])" 2>/dev/null)
echo ""
echo "WebUI 已启动：http://$IP:8899"
echo "账号：admin    密码：$PASS"
echo "查看状态：systemctl status nas2-115-web"
