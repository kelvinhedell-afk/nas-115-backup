#!/bin/bash
# 构建自包含的飞牛（fnOS）安装包：nas2-115-<version>.fpk
#   依赖（构建机）：fnpack；一份 Python 3.12 运行环境（默认取 fnOS 应用中心的 python312）；
#                   一份装好 p115client 的 site-packages。
# 用法：bash packaging/build-fpk.sh
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
PYRT="${PYRT:-/vol1/@appcenter/python312}"
PYSP="${PYSP:-}"
if [ -z "$PYSP" ]; then
  for c in "$REPO/.venv/lib/python3.12/site-packages" "/vol1/@appshare/fn-deepseek-harness/自动备份网盘/.venv/lib/python3.12/site-packages"; do
    [ -d "$c" ] && PYSP="$c" && break
  done
fi
[ -x "$PYRT/bin/python3.12" ] || { echo "找不到 Python 3.12 运行环境：$PYRT"; exit 1; }
[ -d "$PYSP" ] || { echo "找不到 site-packages：$PYSP"; exit 1; }

VERSION=$(sed -n 's/^version *= *//p' "$REPO/fnos-app/manifest" | head -1)
OUT="$REPO/build/fpk"
echo "== 版本 $VERSION，输出 $OUT"
rm -rf "$OUT"
mkdir -p "$OUT/app/app" "$OUT/app/runtime/bin" "$OUT/app/runtime/lib/python3.12" "$OUT/app/pylib"

# 1) 程序代码（仓库根目录的 .py + WebUI + 配置样例 + 协议）
for f in "$REPO"/*.py "$REPO/ui.html" "$REPO/sync-to-115.sh" "$REPO/config.example.env" "$REPO/LICENSE" "$REPO/README.md" "$REPO/requirements.txt"; do
  [ -e "$f" ] && cp -a "$f" "$OUT/app/app/"
done

# 2) 桌面入口（fnOS 应用中心图标 + 网关 iframe）
cp -a "$REPO/fnos-app/app/." "$OUT/app/"
rm -f "$OUT/app/project.path"

# 3) 内置 Python 3.12（去掉 test/idlelib/tkinter/ensurepip/lib2to3/config 头文件，省 100MB+）
cp -a "$PYRT/bin/python3.12" "$OUT/app/runtime/bin/"
cp -a "$PYRT/lib/libpython3.12.so.1.0" "$OUT/app/runtime/lib/" 2>/dev/null || true
cp -a "$PYRT/lib/python3.12/lib-dynload" "$OUT/app/runtime/lib/python3.12/"
tar -C "$PYRT/lib/python3.12" -cf - \
    --exclude=./test --exclude=./idlelib --exclude=./tkinter --exclude=./ensurepip \
    --exclude=./lib2to3 --exclude=./site-packages --exclude=./pydoc_data \
    --exclude='./config-3.12-*' --exclude=./__pycache__ --exclude=./turtledemo \
    --exclude=./lib-dynload . | tar -C "$OUT/app/runtime/lib/python3.12" -xf -

# 4) 第三方依赖（p115client / pycryptodome / pillow / zstandard ...）
tar -C "$PYSP" -cf - --exclude=./pip --exclude='./pip-*.dist-info' --exclude=./__pycache__ . \
  | tar -C "$OUT/app/pylib" -xf -

# 5) 应用骨架
cp -a "$REPO/fnos-app/cmd" "$REPO/fnos-app/config" "$REPO/fnos-app/manifest" "$OUT/"
cp -a "$REPO/fnos-app/ICON.PNG" "$REPO/fnos-app/ICON_256.PNG" "$OUT/"
mkdir -p "$OUT/wizard"; : > "$OUT/wizard/.keep"
chmod 755 "$OUT/cmd/"* 2>/dev/null || true

echo "== 内容体积：$(du -sh "$OUT" | cut -f1)"
echo "== 打包"
cd "$OUT"
rm -f ./*.fpk
if fnpack build >/tmp/fnpack.log 2>&1 && ls ./*.fpk >/dev/null 2>&1; then
  :
else
  tail -3 /tmp/fnpack.log
  echo "== 开发证书不可用，改用 --nosign（未签名安装包，供手动安装）"
  rm -f ./*.fpk
  fnpack build --nosign >/tmp/fnpack.log 2>&1 || { tail -20 /tmp/fnpack.log; exit 1; }
fi
PKG="$(ls ./*.fpk 2>/dev/null | head -1)"
[ -n "$PKG" ] || { echo "打包失败，未生成 fpk"; exit 1; }
FINAL="$OUT/nas2-115-${VERSION}.fpk"
mv -f "$PKG" "$FINAL"
echo "== 成品：$FINAL（$(du -h "$FINAL" | cut -f1)）"
cd "$(dirname "$FINAL")" && sha256sum "$(basename "$FINAL")" > "$(basename "$FINAL").sha256"
cat "$FINAL.sha256"
echo "== 完成"
