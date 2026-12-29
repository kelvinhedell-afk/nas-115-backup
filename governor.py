#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""上传节流器：时间窗 + 限速 + 占空比 + 每日配额，避免长期占用上行被误判 PCDN。

配置（config.env）：
  UPLOAD_WINDOW="01:00-06:00"   允许上传的时间窗，空串=全天
  UPLOAD_RATE="3M"              平均速率上限（支持 K/M/G）
  DUTY_ON=45 / DUTY_OFF=15      窗口内「传 45 分钟、歇 15 分钟」
  DAILY_MAX_GB=40               每日字节上限
"""
import fcntl, json, os, re, time, datetime, threading, contextlib


def _size(s):
    s = str(s or "").strip().upper()
    if not s:
        return 0
    mult = {"K": 1024, "M": 1024 ** 2, "G": 1024 ** 3}
    if s[-1] in mult:
        return int(float(s[:-1]) * mult[s[-1]])
    return int(float(s))



_RE_HM = re.compile(r"^(\d{1,2}):(\d{2})$")


def _hm(text):
    m = _RE_HM.match(str(text or "").strip())
    if not m:
        raise ValueError("bad HH:MM: %r" % text)
    h, mnt = int(m.group(1)), int(m.group(2))
    if not (0 <= h <= 23 and 0 <= mnt <= 59):
        raise ValueError("HH:MM out of range: %r" % text)
    return h, mnt


def _win_bounds(spec):
    a, b = str(spec or "").split("-", 1)
    h1, m1 = _hm(a)
    h2, m2 = _hm(b)
    return datetime.time(h1, m1), datetime.time(h2, m2)


def _in_span(now_t, t1, t2):
    return (t1 <= now_t < t2) if t1 <= t2 else (now_t >= t1 or now_t < t2)


@contextlib.contextmanager
def _flock_path(lock_path):
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except Exception:
            pass
        os.close(fd)


def _safe_int(v, default=0):
    try:
        return int(float(str(v).strip()))
    except Exception:
        return default


class Governor:
    def __init__(self, cfg, state_path):
        self.window = (cfg.get("UPLOAD_WINDOW") or "").strip()
        self.reboot = (cfg.get("REBOOT_WINDOW") or "").strip()
        try:
            self.rate = _size(cfg.get("UPLOAD_RATE"))
        except Exception:
            self.rate = 0
        self.on = max(0, _safe_int(cfg.get("DUTY_ON"), 0)) * 60
        self.off = max(0, _safe_int(cfg.get("DUTY_OFF"), 0)) * 60
        try:
            self.daily = max(0, int(float(cfg.get("DAILY_MAX_GB") or 0) * 1024 ** 3))
        except Exception:
            self.daily = 0
        self.path = state_path
        self.st = self._load()
        self.last_reason = ""
        # 手动触发（WebUI 点「立即同步」）：本次忽略时间窗/每日配额/占空比，
        # 只保留限速，避免用户点了没反应、还得等到凌晨。
        self.manual = str(os.environ.get("NAS2115_MANUAL", "")).strip() not in ("", "0", "false")
        self._manual_noted = False

    # ---------- 持久状态 ----------
    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                st = json.load(f)
        except Exception:
            st = {}
        today = datetime.date.today().isoformat()
        if st.get("day") != today:
            st = {"day": today, "bytes": 0, "phase_start": 0.0, "on": True}
        return st

    def save(self):
        try:
            tmp = "%s.tmp.%d.%d" % (self.path, os.getpid(), threading.get_ident())
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.st, f)
            os.replace(tmp, self.path)
        except Exception:
            pass

    # ---------- 判定 ----------
    def in_window(self, ts=None):
        if not self.window or "-" not in self.window:
            return True
        try:
            t1, t2 = _win_bounds(self.window)
        except Exception:
            return True  # 配置写错不卡死备份，由设置页校验拦截
        now = datetime.datetime.fromtimestamp(ts if ts is not None else time.time()).time()
        return _in_span(now, t1, t2)

    def in_reboot(self, ts=None):
        """路由器每日重启时段：期间主动停手，避免把断网误判成 115 故障"""
        if not self.reboot or "-" not in self.reboot:
            return False
        try:
            t1, t2 = _win_bounds(self.reboot)
        except Exception:
            return False
        now = datetime.datetime.fromtimestamp(ts if ts is not None else time.time()).time()
        return _in_span(now, t1, t2)

    def reboot_end(self):
        if not self.reboot or "-" not in self.reboot:
            return None
        try:
            t1, t2 = _win_bounds(self.reboot)
        except Exception:
            return None
        now_dt = datetime.datetime.now()
        today = now_dt.date()
        end = datetime.datetime.combine(today, t2)
        if now_dt.time() >= t1 and t1 > t2:
            end += datetime.timedelta(days=1)
        elif now_dt >= end:
            end += datetime.timedelta(days=1)
        return end.timestamp()

    def online(self, host="webapi.115.com", port=443, timeout=6):
        import socket
        try:
            socket.create_connection((host, port), timeout=timeout).close()
            return True
        except Exception:
            return False

    def wait_online(self, max_wait=900, log=print):
        if self.online():
            return True
        log("网络不通（可能在重启路由器/断网），等待恢复，最多 %d 分钟…" % (max_wait // 60))
        t0 = time.time()
        while time.time() - t0 < max_wait:
            time.sleep(10)
            if self.online():
                log("网络已恢复（等待 %d 秒）" % (time.time() - t0))
                return True
        log("等待超时，本轮停止")
        return False

    def window_end(self):
        """当前所处上传时间窗的结束时间戳（正确处理跨午夜窗口）。"""
        if not self.window or "-" not in self.window:
            return None
        try:
            t1, t2 = _win_bounds(self.window)
        except Exception:
            return None
        now_dt = datetime.datetime.now()
        today = now_dt.date()
        end = datetime.datetime.combine(today, t2)
        if t1 > t2 and now_dt.time() >= t1:
            end += datetime.timedelta(days=1)
        elif now_dt >= end:
            end += datetime.timedelta(days=1)
        return end.timestamp()

    def next_window_text(self):
        """给人看的「下一次什么时候能传」。"""
        if not self.window or "-" not in self.window:
            return "当前不限时间窗（全天可传）"
        try:
            t1, t2 = _win_bounds(self.window)
        except Exception:
            return "上传时间窗配置格式有误（应为 HH:MM-HH:MM）"
        a, b = self.window.split("-", 1)
        if self.in_window():
            return "当前在窗口内（%s 结束）" % b.strip()
        now = datetime.datetime.now()
        t = datetime.datetime.combine(now.date(), t1)
        if t <= now:
            t += datetime.timedelta(days=1)
        mins = int((t - now).total_seconds() // 60)
        return "下一个窗口 %s 开始（约 %d 小时 %d 分后）" % (a.strip(), mins // 60, mins % 60)

    def budget_left(self):
        return max(0, self.daily - self.st.get("bytes", 0)) if self.daily else 1 << 62

    def status(self):
        return {"window": self.window, "rate": self.rate, "bytes_today": self.st.get("bytes", 0),
                "daily_max": self.daily, "in_window": self.in_window(),
                "on_phase": bool(self.st.get("on", True)), "manual": self.manual,
                "next_window": self.next_window_text()}

    # ---------- 闸门 ----------
    def wait_or_stop(self, log=print):
        """True=可以继续上传；False=本轮应停止（窗口结束 / 配额用尽）"""
        if self.in_reboot():
            end = self.reboot_end() or (time.time() + 300)
            wait = max(0, end - time.time()) + 30
            log("路由器重启时段（%s），暂停上传 %d 秒" % (self.reboot, int(wait)))
            time.sleep(min(wait, 1800))
            self.wait_online(900, log)
        if self.manual:
            if not self._manual_noted:
                self._manual_noted = True
                log("手动同步：本次忽略上传时间窗、每日配额与占空比（限速 %s B/s 仍生效）"
                    % (self.rate or "不限"))
            return True
        if not self.in_window():
            self.last_reason = "window"
            log("不在上传时间窗（%s）内，本轮停止；%s" % (self.window or "全天", self.next_window_text()))
            return False
        if self.budget_left() <= 0:
            self.last_reason = "quota"
            log("已达每日上传配额 %.0f GB（今日已传 %.1f GB），本轮停止，明天 00:00 重新计算"
                % (self.daily / 1024 ** 3, self.st.get("bytes", 0) / 1024 ** 3))
            return False
        if self.on and self.off:
            now = time.time()
            ps = self.st.get("phase_start") or now
            if not self.st.get("phase_start"):
                self.st["phase_start"] = now
                self.st["on"] = True
                self.save()
            elapsed = now - ps
            if self.st.get("on") and elapsed >= self.on:
                self.st.update({"on": False, "phase_start": now})
                self.save()
                log("占空比：上传 %d 分钟后休息 %d 分钟" % (self.on // 60, self.off // 60))
            elif not self.st.get("on") and elapsed >= self.off:
                self.st.update({"on": True, "phase_start": now})
                self.save()
                log("占空比：休息结束，继续上传")
            if not self.st.get("on"):
                left = self.off - (time.time() - self.st.get("phase_start", now))
                we = self.window_end()
                if we and time.time() + left > we:
                    self.last_reason = "window"
                    log("休息会超出时间窗，本轮提前停止")
                    return False
                if left > 0:
                    time.sleep(min(left, 3600))
                return self.wait_or_stop(log)
        return True

    # ---------- 限速 ----------
    def pace(self, nbytes, elapsed):
        if not self.rate:
            return
        allowed = nbytes / float(self.rate)
        if allowed > elapsed:
            time.sleep(min(allowed - elapsed, 300))

    def add(self, nbytes):
        nbytes = int(nbytes)
        try:
            with _flock_path(self.path + ".lock"):
                disk = self._load()
                self.st["bytes"] = int(disk.get("bytes", 0)) + nbytes
                self.st["day"] = datetime.date.today().isoformat()
                self.save()
        except Exception:
            self.st["bytes"] = self.st.get("bytes", 0) + nbytes
            self.save()
