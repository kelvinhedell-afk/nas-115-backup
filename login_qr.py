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
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(cookies, f, ensure_ascii=False, indent=1)
    os.chmod(OUT, 0o600)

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
            if s in (1, 2):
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
    print("timeout", flush=True)

if __name__ == "__main__":
    main(os.environ.get("APP", "web"))
