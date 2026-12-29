# -*- coding: utf-8 -*-
"""让 115 相关域名绕过被劫持的 DNS：通过 AliDNS 的 DoH 解析并缓存。

要求：DoH 失败绝不能把异常抛给业务请求（宁可回退系统解析/旧缓存），
解析结果要返回多个 IP 以保留连接层故障转移能力。
"""
import ipaddress, json, os, socket, ssl, time, threading, urllib.request

CACHE = {}
LOCK = threading.Lock()
_orig = socket.getaddrinfo
CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state", "dns_cache.json")


def _valid_ipv4(s):
    try:
        return ipaddress.ip_address(s).version == 4
    except Exception:
        return False


def _load():
    try:
        with open(CACHE_FILE, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            CACHE.update(d)
    except Exception:
        pass


def _save():
    tmp = "%s.tmp.%d.%d" % (CACHE_FILE, os.getpid(), threading.get_ident())
    try:
        os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(CACHE, f)
        os.replace(tmp, CACHE_FILE)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except Exception:
            pass


def _sys_resolve_v4(host):
    ips = []
    try:
        for info in _orig(host, None, socket.AF_INET, socket.SOCK_STREAM):
            ip = info[4][0]
            if ip not in ips and not ip.startswith("198.18.") and not ip.startswith("198.19."):
                ips.append(ip)
        if not ips:
            for info in _orig(host, None, socket.AF_INET, socket.SOCK_STREAM):
                ip = info[4][0]
                if ip not in ips:
                    ips.append(ip)
    except Exception:
        pass
    return ips


def resolve(host):
    """返回 IPv4 字符串列表；永不抛异常（DoH 失败回退旧缓存或系统 DNS）。"""
    now = time.time()
    with LOCK:
        item = CACHE.get(host)
        if item and item.get("exp", 0) > now and item.get("ips"):
            return list(item["ips"])
        stale = list(item["ips"]) if item and item.get("ips") else []
    ips = []
    try:
        url = "https://223.5.5.5/resolve?name=%s&type=A" % urllib.request.quote(host, safe="")
        req = urllib.request.Request(url, headers={"accept": "application/dns-json"})
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        with urllib.request.urlopen(req, timeout=4, context=ctx) as r:
            d = json.loads(r.read(256 * 1024).decode("utf-8", "replace"))
        for a in d.get("Answer", []) or []:
            data = str(a.get("data") or "")
            if a.get("type") == 1 and _valid_ipv4(data) and data not in ips:
                ips.append(data)
    except Exception:
        ips = []
    ttl = 300
    if not ips:
        ips = stale or _sys_resolve_v4(host)
        ttl = 30
    if ips:
        with LOCK:
            CACHE[host] = {"ips": ips, "exp": time.time() + ttl}
            _save()
    return ips


DEFAULT_DOMAINS = ("115.com", "115cdn.com", "115cdn.net", "p115.com", "aliyuncs.com", "aliyun.com")


def install(domains=DEFAULT_DOMAINS):
    _load()
    def gai(host, port, family=0, type=0, proto=0, flags=0):
        # IPv6 查询直接走原解析，不能把 IPv4 字符串塞给 AF_INET6
        if family == socket.AF_INET6 or not isinstance(host, str):
            return _orig(host, port, family, type, proto, flags)
        if any(host == d or host.endswith("." + d) for d in domains):
            ips = resolve(host)
            out = []
            for ip in ips[:6]:
                try:
                    for info in _orig(ip, port, socket.AF_INET, type, proto, flags):
                        if info not in out:
                            out.append(info)
                except Exception:
                    continue
            if out:
                return out
        return _orig(host, port, family, type, proto, flags)
    socket.getaddrinfo = gai
