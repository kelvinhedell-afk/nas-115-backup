# -*- coding: utf-8 -*-
"""让 115 相关域名绕过被劫持的 DNS：通过 AliDNS 的 DoH 解析并缓存"""
import json, os, socket, ssl, time, threading, urllib.request

CACHE = {}
LOCK = threading.Lock()
CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state", "dns_cache.json")

def _load():
    try:
        with open(CACHE_FILE, encoding="utf-8") as f:
            CACHE.update(json.load(f))
    except Exception:
        pass

def _save():
    try:
        os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(CACHE, f)
    except Exception:
        pass

def resolve(host):
    with LOCK:
        item = CACHE.get(host)
        if item and item["exp"] > time.time():
            return item["ips"]
    url = "https://223.5.5.5/resolve?name=%s&type=A" % host
    req = urllib.request.Request(url, headers={"accept": "application/dns-json"})
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ips = []
    with urllib.request.urlopen(req, timeout=8, context=ctx) as r:
        d = json.load(r)
        for a in d.get("Answer", []):
            if a.get("type") == 1:
                ips.append(a["data"])
    if ips:
        with LOCK:
            CACHE[host] = {"ips": ips, "exp": time.time() + 300}
            _save()
    return ips

_orig = socket.getaddrinfo

DEFAULT_DOMAINS = ("115.com", "115cdn.com", "115cdn.net", "p115.com", "aliyuncs.com", "aliyun.com")


def install(domains=DEFAULT_DOMAINS):
    _load()
    def gai(host, port, family=0, type=0, proto=0, flags=0):
        if isinstance(host, str) and any(host == d or host.endswith("." + d) for d in domains):
            ips = resolve(host)
            if ips:
                return _orig(ips[0], port, family, type, proto, flags)
        return _orig(host, port, family, type, proto, flags)
    socket.getaddrinfo = gai
