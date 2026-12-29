#!/bin/bash
# nas2-115 bootstrap —— 一条命令装好 / 体检 / 卸载
#
#   sudo bash bootstrap.sh                # 安装并启动（幂等，重复跑 = 升级）
#   sudo bash bootstrap.sh --check        # 只体检，不改任何东西
#   sudo bash bootstrap.sh --port 8900    # 换端口
#   sudo bash bootstrap.sh --dir /path     # 装到指定目录
#   sudo bash bootstrap.sh --uninstall    # 停服务、删单元（保留配置与状态）
#
# 设计给「人」也设计给 AI agent：非交互、幂等、每步有输出、失败退出码非 0。
set -uo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
DIR="$SRC"
PORT=""
NO_START=0
UNINSTALL=0
CHECK_ONLY=0
JSON=0
UNIT=/etc/systemd/system/nas2-115-web.service

# 精确匹配本目录 app.py 的 PID（绝不按命令行子串误杀编辑器或参数含路径的进程）
our_app_pids() {
  python3 - "$DIR/app.py" <<'PYEOF'
import os, sys
target = os.path.realpath(sys.argv[1])
me = os.getpid()
for d in os.listdir("/proc"):
    if not d.isdigit() or int(d) == me:
        continue
    try:
        raw = open("/proc/" + d + "/cmdline", "rb").read().split(b"\x00")
    except Exception:
        continue
    args = [x.decode("utf-8", "replace") for x in raw if x]
    if len(args) >= 2 and os.path.basename(args[0]).startswith("python") and os.path.basename(args[1]) == "app.py":
        try:
            if os.path.realpath(args[1]) == target:
                print(d)
        except Exception:
            pass
PYEOF
}

die()  { echo "X $*" >&2; exit 1; }
info() { echo "- $*"; }
ok()   { echo "OK $*"; }
warn() { echo "! $*"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --check) CHECK_ONLY=1 ;;
    --json) JSON=1; CHECK_ONLY=1 ;;
    --dir) shift; [ $# -ge 1 ] || die "--dir 需要一个路径"; DIR="$1" ;;
    --port) shift; [ $# -ge 1 ] || die "--port 需要数字"; PORT="$1"
            case "$PORT" in ''|*[!0-9]*) die "--port 需要数字" ;; esac ;;
    --no-start) NO_START=1 ;;
    --uninstall) UNINSTALL=1 ;;
    --yes|-y) : ;;
    -h|--help) awk 'NR>1 && /^#/ {sub(/^# ?/,""); print; next} NR>1 {exit}' "$0"; exit 0 ;;
    *) die "未知参数：$1（--help 看用法）" ;;
  esac
  shift
done

if [ "$CHECK_ONLY" = "1" ]; then
  if [ "$JSON" = "1" ]; then exec python3 "$SRC/doctor.py" --json; fi
  exec python3 "$SRC/doctor.py"
fi

[ "$(id -u)" = "0" ] || die "请用 root 运行：sudo bash $0"

if [ "$UNINSTALL" = "1" ]; then
  info "停止并移除 systemd 单元（配置、状态、日志都保留）"
  systemctl stop nas2-115-web 2>/dev/null
  systemctl disable nas2-115-web 2>/dev/null
  rm -f "$UNIT"
  systemctl daemon-reload 2>/dev/null
  for _p in $(our_app_pids); do kill "$_p" 2>/dev/null || true; done
  ok "已卸载服务。数据仍在：$DIR（config.env / state / logs）"
  echo "  彻底删除：rm -rf $DIR"
  echo "  重新安装：sudo bash $0"
  exit 0
fi

# 1. 安装目录
mkdir -p "$DIR" || die "无法创建 $DIR"
if [ "$DIR" != "$SRC" ]; then
  info "复制程序到 $DIR"
  tar -C "$SRC" --exclude=.git --exclude=.venv --exclude=state --exclude=logs \
      --exclude=build --exclude=data --exclude=__pycache__ --exclude='*.fpk' -cf - . | tar -C "$DIR" -xf - || die "复制失败"
fi
cd "$DIR" || die "进不去 $DIR"
[ -f app.py ] || die "$DIR 里没有 app.py，--dir 指向了错误目录"
mkdir -p state logs

# 2. Python 3.12+
PYBIN=""
for c in python3.13 python3.12 python3; do
  command -v "$c" >/dev/null 2>&1 || continue
  if "$c" -c 'import sys;raise SystemExit(0 if sys.version_info>=(3,12) else 1)' 2>/dev/null; then
    PYBIN="$c"; break
  fi
done
if [ -z "$PYBIN" ]; then
  echo "X 没找到 Python 3.12+（p115client 要求 3.12 语法）" >&2
  echo "  两个办法：" >&2
  echo "    a) 用飞牛安装包：Releases 下载 nas2-115-*.fpk，应用中心手动安装（自带运行时）" >&2
  echo "    b) 装 3.12：uv python install 3.12   或   pyenv install 3.12" >&2
  exit 1
fi
ok "Python：$("$PYBIN" -V 2>&1)"

# 3. venv 与依赖
VPY="$DIR/.venv/bin/python"
if [ -x "$VPY" ] && ! "$VPY" -c 'import sys;raise SystemExit(0 if sys.version_info>=(3,12) else 1)' 2>/dev/null; then
  warn "已有 .venv 版本过低，重建"
  rm -rf "$DIR/.venv"
fi
if [ ! -x "$VPY" ]; then
  info "创建虚拟环境 .venv"
  "$PYBIN" -m venv "$DIR/.venv" || die "venv 创建失败（需要 python3-venv）"
fi
if ! "$VPY" -c 'import p115client' 2>/dev/null; then
  info "安装依赖（首次约 1-2 分钟）"
  "$VPY" -m pip install -q -U pip >/dev/null 2>&1
  if ! "$VPY" -m pip install -q -r requirements.txt; then
    warn "依赖安装失败：可能没网或 pip 源不通"
    echo "  离线替代：用飞牛安装包 .fpk（内置依赖，不联网）"
    exit 1
  fi
fi
ok "依赖就绪：p115client $("$VPY" -c 'import p115client;print(getattr(p115client,"__version__","?"))' 2>/dev/null)"

# 4. 配置
if [ ! -f config.env ] && [ -f config.example.env ]; then
  cp config.example.env config.env
  info "已从 config.example.env 生成 config.env"
fi
if [ ! -f web.conf ]; then
  PASS=$(head -c 32 /dev/urandom | base64 | tr -dc 'a-zA-Z0-9' | head -c 14)
  if [ -n "$PORT" ]; then P="$PORT"; else P=8899; fi
  printf '{"port":%s,"user":"admin","pass":"%s"}\n' "$P" "$PASS" > web.conf
  chmod 600 web.conf
  printf '%s\n' "$PASS" > initial-password.txt
  chmod 600 initial-password.txt
  ok "已生成登录密码（也写在 initial-password.txt）"
elif [ -n "$PORT" ]; then
  "$VPY" -c "import json,sys;p='web.conf';d=json.load(open(p));d['port']=int(sys.argv[1]);json.dump(d,open(p,'w'))" "$PORT"
  chmod 600 web.conf
fi
chmod 600 web.conf 2>/dev/null
PORT_NOW=$("$VPY" -c "import json;print(json.load(open('web.conf')).get('port',8899))")
WUSER=$("$VPY" -c "import json;print(json.load(open('web.conf')).get('user','admin'))")
WPASS=$("$VPY" -c "import json;print(json.load(open('web.conf')).get('pass',''))")

if [ "$NO_START" = "0" ]; then
  OCC=$(ss -ltn 2>/dev/null | awk -v p=":$PORT_NOW" '$4 ~ p"$" {print $4}' | head -1)
  if [ -n "$OCC" ] && [ -z "$(our_app_pids)" ]; then
    die "端口 $PORT_NOW 已被其它程序占用（$OCC）。换端口：sudo bash $0 --port 8900"
  fi
fi

# 5. 启动
HAVE_SYSTEMD=0
command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ] && HAVE_SYSTEMD=1

if [ "$NO_START" = "0" ]; then
  if [ "$HAVE_SYSTEMD" = "1" ]; then
    cat > "$UNIT" <<UNITEOF
[Unit]
Description=NAS to 115 Backup WebUI
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=$DIR
Environment=PYTHONUNBUFFERED=1
ExecStart=$VPY $DIR/app.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
UNITEOF
    systemctl daemon-reload
    systemctl enable nas2-115-web >/dev/null 2>&1
    systemctl restart nas2-115-web || die "服务启动失败：systemctl status nas2-115-web"
    ok "systemd 服务已启动：nas2-115-web"
  else
    warn "没有 systemd，用 nohup 后台启动（重启机器后需再跑一次本脚本）"
    for _p in $(our_app_pids); do kill "$_p" 2>/dev/null || true; done; sleep 1
    nohup "$VPY" "$DIR/app.py" >> "$DIR/logs/web.out" 2>&1 &
  fi

  GOOD=0
  i=0
  while [ "$i" -lt 40 ]; do
    i=$((i+1))
    if curl -s -m 2 -u "$WUSER:$WPASS" "http://127.0.0.1:$PORT_NOW/api/health" | grep -q '"items"'; then
      GOOD=1; break
    fi
    sleep 1
  done
  [ "$GOOD" = "1" ] || die "WebUI 起了但健康检查没通过：看 $DIR/logs/web.out 或 systemctl status nas2-115-web"
  ok "健康检查通过（第 $i 秒）"
fi

# 6. 定时任务
if [ "$NO_START" = "0" ]; then
  if [ ! -f state/cron_desired.json ]; then
    printf '{"enabled": true, "hour": 1, "minute": 10, "mode": "daily"}\n' > state/cron_desired.json
    info "默认定时：每天 01:10 主同步（可在网页「设置」改）"
  fi
  "$VPY" selfcheck.py >/dev/null 2>&1
  ME=$(grep -l "$DIR" /etc/cron.d/nas2-115* 2>/dev/null | wc -l)
  if [ "$ME" -ge 4 ]; then
    ok "定时任务已就绪：主同步 + 增量镜像 + 每 15 分钟自检 + 系统备份（$ME 条）"
  else
    warn "定时任务只认到 $ME 条指向本目录（可能当前身份写不了 /etc/cron.d）"
    echo "  稍后在网页「运行中心」点「立即自检」，或 sudo $VPY $DIR/selfcheck.py"
  fi
fi

# 7. 体检
echo
python3 "$DIR/doctor.py" --quiet 2>/dev/null | tail -n 20

# 8. 摘要
IP=$(hostname -I 2>/dev/null | awk '{print $1}')
if [ -z "$IP" ]; then IP="<NAS-IP>"; fi
cat <<SUMEOF

---------------------------------------------
 安装完成

   地址   http://$IP:$PORT_NOW
   账号   $WUSER
   密码   $WPASS
   （也保存在 $DIR/web.conf 与 initial-password.txt，权限 600）

 接下来只剩两件事（都在网页里点）：
   1. 「备份」页 -> 扫码登录 115（手机 115 App 扫）
   2. 「备份」页 -> 选要备份的目录 -> 保存
   然后「运行中心」点「立即同步」跑第一次。

 状态：sudo bash bootstrap.sh --check
 日志：$DIR/logs/    服务：systemctl status nas2-115-web
---------------------------------------------
SUMEOF
