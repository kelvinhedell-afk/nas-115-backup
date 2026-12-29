#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import json, os, sys
ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import doh
doh.install()
from p115client import P115Client
ck_path = os.environ.get("COOKIE_FILE") or os.path.join(ROOT, "state", "115_cookies.json")
try:
    with open(ck_path, encoding="utf-8") as f:
        ck = json.load(f)
except Exception:
    print(json.dumps({"ok": False, "msg": "还没有保存过 115 Cookie"})); raise SystemExit
try:
    c = P115Client(cookies=ck)
    if not c.login_status():
        print(json.dumps({"ok": False, "msg": "Cookie 无效或已过期，请重新复制"}, ensure_ascii=False)); raise SystemExit
    names = c.fs.listdir(0)
    if names and not isinstance(names[0], str):
        names = [x.get("name", "") for x in names]
    print(json.dumps({"ok": True, "msg": "连接正常，根目录 %d 项：%s" % (len(names), "、".join([str(x) for x in names[:5]]))}, ensure_ascii=False))
except Exception as e:
    print(json.dumps({"ok": False, "msg": "连接失败：" + str(e)[:200]}, ensure_ascii=False))
