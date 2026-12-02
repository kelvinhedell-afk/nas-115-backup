#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WebUI 用：115 扫码登录，二维码过期自动刷新，成功后写 cookie 和状态文件"""
import json, os, sys, time
ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import doh
doh.install()
from p115client import P115Client

QR = os.path.join(ROOT, "state", "115_qr.png")
ST = os.path.join(ROOT, "state", "qr_status.json")
CK = os.path.join(ROOT, "state", "115_cookies.json")
APP = os.environ.get("APP", "web")


def status(**kw):
    kw["ts"] = time.time()
    kw.setdefault("app", APP)
    tmp = ST + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(kw, f, ensure_ascii=False)
    os.replace(tmp, ST)


def main():
    deadline = time.time() + 600
    gen = 0
    while time.time() < deadline:
        try:
            tok = P115Client.login_qrcode_token(app=APP)
        except Exception as e:
            status(state="error", msg="获取二维码失败：" + str(e)[:120], gen=gen)
            time.sleep(5)
            continue
        uid = ((tok.get("data") or {}).get("uid")) if tok.get("state") else None
        if not uid:
            status(state="error", msg="获取二维码失败：" + str(tok)[:120], gen=gen)
            time.sleep(5)
            continue
        try:
            img = P115Client.login_qrcode(tok, app=APP)
        except Exception as e:
            status(state="error", msg="下载二维码失败：" + str(e)[:120], gen=gen)
            time.sleep(5)
            continue
        gen += 1
        with open(QR, "wb") as f:
            f.write(img)
        status(state="waiting", msg="等待扫码", gen=gen, since=time.time())
        t0 = time.time()
        while time.time() - t0 < 130 and time.time() < deadline:
            time.sleep(3)
            try:
                st = P115Client.login_qrcode_scan_status(tok, app=APP)
            except Exception:
                continue
            d = (st or {}).get("data") or {}
            s = d.get("status")
            if s == 1:
                status(state="scanned", msg="已扫码，请在手机上确认", gen=gen)
            if s in (1, 2):
                try:
                    res = P115Client.login_qrcode_scan_result(uid, app=APP)
                except Exception as e:
                    status(state="error", msg="换取登录失败：" + str(e)[:120], gen=gen)
                    continue
                ck = ((res or {}).get("data") or {}).get("cookie")
                if ck:
                    os.makedirs(os.path.dirname(CK), exist_ok=True)
                    with open(CK, "w", encoding="utf-8") as f:
                        json.dump(ck, f, ensure_ascii=False, indent=1)
                    os.chmod(CK, 0o600)
                    status(state="ok", msg="登录成功，Cookie 已更新", gen=gen)
                    return
            if s == 3:
                break
        status(state="expired", msg="二维码已过期，正在刷新", gen=gen)
    status(state="timeout", msg="等待超时，请重新点扫码登录", gen=gen)


if __name__ == "__main__":
    main()
