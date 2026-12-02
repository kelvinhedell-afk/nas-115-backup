#!/bin/bash
# 一键跑完：离线单元/集成 → 界面渲染 → 生产只读验收
# 用法：bash tests/run_all.sh          （离线部分不会打 115、不写真实 state/）
set -u
cd "$(dirname "$0")/.."
PY=./.venv/bin/python
rc=0

echo "== 1/3 同步/核对/接口 离线测试（不出网） =="
$PY -W ignore::ResourceWarning -m unittest discover -s tests -p 'test_*.py' || rc=1

echo
echo "== 2/3 界面「核对结果」渲染（Node） =="
node tests/test_ui_render.mjs || rc=1

echo
echo "== 3/3 生产验收（只读，不写任何文件） =="
$PY tests/accept_live.py || rc=1

exit $rc
