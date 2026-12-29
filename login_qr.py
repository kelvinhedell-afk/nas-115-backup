# -*- coding: utf-8 -*-
"""115 扫码登录：二维码过期自动刷新，成功后保存 cookie"""
import json, os, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import doh
doh.install()
from p115client import P115Client

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(ROOT, "state", "115_cookies.json")
QR = os.path.join(ROOT, "state", "115_qr.png")

def save(cookies):
    from nasutil import atomic_write_json
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    atomic_write_json(OUT, cookies, mode=0o600, indent=1)
    atomic_write_json(os.path.join(os.path.dirname(OUT), "cookie_status.json"),
                      {"ok": True, "ts": time.time(), "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                       "source": "qr", "msg": "扫码登录成功，已保存 Cookie"}, indent=1)

def new_qr(app):
    tok = P115Client.login_qrcode_token(app=app)
    ok = tok.get("state")
    uid = ((tok.get("data") or {}).get("uid")) if ok else None
    if not uid:
        print("token failed:", str(tok)[:200], flush=True)
        return None, None
    img = P115Client.login_qrcode(tok, app=app)
    tmp = QR + ".tmp"
    with open(tmp, "wb") as f:
        f.write(img)
    os.replace(tmp, QR)
    print("QR %s uid=%s at %s" % (os.path.getsize(QR), uid[:8], time.strftime("%H:%M:%S")), flush=True)
    return tok, uid

def main(app):
    deadline = time.time() + 1200
    while time.time() < deadline:
        tok, uid = new_qr(app)
        if not tok:
            time.sleep(5)
            continue
        t0 = time.time()
        while time.time() - t0 < 110 and time.time() < deadline:
            time.sleep(3)
            try:
                st = P115Client.login_qrcode_scan_status(tok, app=app)
            except Exception as e:
                print("status err:", str(e)[:120], flush=True)
                continue
            d = (st or {}).get("data") or {}
            s = d.get("status")
            if s not in (0, None):
                print("scan status:", s, d.get("msg", ""), flush=True)
            if s == 1:
                # 已扫码但未在手机上确认：绝不能此时调 scan_result（必失败）
                continue
            if s == 2:
                try:
                    res = P115Client.login_qrcode_scan_result(uid, app=app)
                except Exception as e:
                    print("result err:", str(e)[:150], flush=True)
                    continue
                ck = ((res or {}).get("data") or {}).get("cookie")
                if ck:
                    save(ck)
                    print("LOGIN_OK", ",".join(sorted(ck.keys())), flush=True)
                    return
                print("result:", str(res)[:200], flush=True)
            elif s in (-1, 3, -2):
                print("qr invalid/expired status=%s" % s, flush=True)
                break
    print("timeout", flush=True)

if __name__ == "__main__":
    main(os.environ.get("APP", "web"))
