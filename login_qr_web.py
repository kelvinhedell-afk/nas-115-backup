#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WebUI 用：115 扫码登录，二维码过期自动刷新，成功（status==2）后写 cookie 和登录态。"""
import json, os, sys, time
ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import doh
doh.install()
from p115client import P115Client
import nasutil

QR = os.path.join(ROOT, "state", "115_qr.png")
ST = os.path.join(ROOT, "state", "qr_status.json")
CK = os.path.join(ROOT, "state", "115_cookies.json")
APP = os.environ.get("APP", "web")


def status(**kw):
    kw["ts"] = time.time()
    kw.setdefault("app", APP)
    try:
        nasutil.atomic_write_json(ST, kw)
    except Exception:
        pass


def _write_cookie(ck):
    nasutil.atomic_write_json(CK, ck, mode=0o600)
    ckst = os.path.join(os.path.dirname(os.path.abspath(CK)), "cookie_status.json")
    try:
        nasutil.atomic_write_json(ckst, {
            "ok": True, "ts": time.time(),
            "time": time.strftime("%F %T"), "source": "qr",
            "msg": "扫码登录成功，Cookie 已更新"
        })
    except Exception:
        pass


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
        tmp_qr = QR + ".part.%d" % os.getpid()
        try:
            with open(tmp_qr, "wb") as f:
                f.write(img)
            os.replace(tmp_qr, QR)
        finally:
            try:
                if os.path.exists(tmp_qr):
                    os.unlink(tmp_qr)
            except OSError:
                pass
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
                # status=1 只是手机扫了码，用户尚未在手机上点「确认登录」，绝不能调 scan_result！
                status(state="scanned", msg="已扫码，请在手机上点确认登录", gen=gen)
                continue
            if s == 2:
                try:
                    res = P115Client.login_qrcode_scan_result(uid, app=APP)
                except Exception as e:
                    status(state="scanned", msg="正在换取登录凭证：" + str(e)[:80], gen=gen)
                    continue
                ck = ((res or {}).get("data") or {}).get("cookie")
                if isinstance(ck, dict) and ck:
                    try:
                        _write_cookie(ck)
                        status(state="ok", msg="登录成功，Cookie 已更新", gen=gen)
                        return
                    except Exception as e:
                        status(state="error", msg="保存 Cookie 失败：" + str(e)[:100], gen=gen)
                        break
                status(state="scanned", msg="确认响应中未包含 Cookie，继续等待…", gen=gen)
                continue
            if s in (-1, -2):
                break
        status(state="expired", msg="二维码已过期或取消，正在刷新", gen=gen)
    status(state="timeout", msg="等待超时，请重新点扫码登录", gen=gen)


if __name__ == "__main__":
    main()