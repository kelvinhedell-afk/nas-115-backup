# -*- coding: utf-8 -*-
"""单张二维码登录（不自动刷新，避免聊天里显示的二维码被换掉）"""
import json, os, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import doh
doh.install()
from p115client import P115Client

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(ROOT, "state", "115_cookies.json")
QR = os.path.join(ROOT, "state", "115_qr.png")

def main(app="web"):
    tok = P115Client.login_qrcode_token(app=app)
    uid = ((tok.get("data") or {}).get("uid")) if tok.get("state") else None
    if not uid:
        print("token failed:", str(tok)[:200], flush=True); return
    os.makedirs(os.path.dirname(QR), exist_ok=True)
    img = P115Client.login_qrcode(tok, app=app)
    qtmp = QR + ".tmp." + str(os.getpid())
    with open(qtmp, "wb") as f:
        f.write(img)
    os.replace(qtmp, QR)
    print("QR_READY %s bytes=%d at %s" % (uid, len(img), time.strftime("%H:%M:%S")), flush=True)
    t0 = time.time()
    while time.time() - t0 < 280:
        time.sleep(3)
        try:
            st = P115Client.login_qrcode_scan_status(tok, app=app)
        except Exception as e:
            print("status err:", str(e)[:100], flush=True); continue
        d = (st or {}).get("data") or {}
        s = d.get("status")
        if s not in (0, None):
            print("status:", s, d.get("msg", ""), flush=True)
        if s == 1:
            continue
        if s == 2:
            try:
                res = P115Client.login_qrcode_scan_result(uid, app=app)
            except Exception as e:
                print("result err:", str(e)[:150], flush=True); continue
            ck = ((res or {}).get("data") or {}).get("cookie")
            if ck:
                from nasutil import atomic_write_json
                os.makedirs(os.path.dirname(OUT), exist_ok=True)
                atomic_write_json(OUT, ck, mode=0o600, indent=1)
                atomic_write_json(os.path.join(os.path.dirname(OUT), "cookie_status.json"),
                                  {"ok": True, "ts": time.time(),
                                   "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                                   "source": "qr", "msg": "扫码登录成功，已保存 Cookie"}, indent=1)
                print("LOGIN_OK", ",".join(sorted(ck.keys())), flush=True)
                return
            print("result:", str(res)[:200], flush=True)
        elif s == 3:
            print("expired", flush=True); return
    print("timeout", flush=True)

if __name__ == "__main__":
    main(os.environ.get("APP", "web"))
