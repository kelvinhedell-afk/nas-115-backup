#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""零第三方依赖的安全工具：配置解析、原子写、精确进程匹配、文件尾读。

不 import doh / p115client，可被 app.py、sync、自检、doctor 共用。
进程匹配铁律：按可执行文件或脚本 basename 精确相等匹配，绝不用子串 in cmdline。
"""
import json
import os
import stat
import threading


def _unescape_dq(s):
    """解析双引号内的常见反斜杠转义，未知转义原样保留。"""
    out = []
    i, n = 0, len(s)
    while i < n:
        c = s[i]
        if c == "\\" and i + 1 < n:
            nx = s[i + 1]
            if nx == "n":
                out.append("\n")
            elif nx == "t":
                out.append("\t")
            elif nx in ('"', "\\", "$", "`"):
                out.append(nx)
            else:
                out.append("\\")
                out.append(nx)
            i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _find_close(s, qch):
    """在 s（不含起始引号）中找未转义的闭合引号下标；找不到返回 -1。"""
    j = 0
    while j < len(s):
        c = s[j]
        if c == "\\":
            j += 2
            continue
        if c == qch:
            return j
        j += 1
    return -1


def quote_env_value(v):
    """把值写成安全的双引号字面量：转义 \\ " $ `，不产生命令替换。"""
    s = str(v if v is not None else "")
    s = s.replace("\\", "\\\\").replace('"', '\\"')
    s = s.replace("$", "\\$").replace("`", "\\`")
    return '"' + s + '"'


def unquote(v):
    v = (v or "").strip()
    if len(v) >= 2 and v[0] == '"':
        end = _find_close(v[1:], '"')
        inner = v[1:1 + end] if end >= 0 else v[1:]
        return _unescape_dq(inner)
    if len(v) >= 2 and v[0] == "'" and v[-1] == "'":
        return v[1:-1]
    return v


def parse_env_text(text):
    """纯 Python 解析 KEY=VALUE（支持双引号跨多行值，绝不执行 shell）。"""
    out = {}
    lines = (text or "").replace("\r\n", "\n").split("\n")
    i = 0
    while i < len(lines):
        raw = lines[i].strip()
        i += 1
        if not raw or raw.startswith("#") or "=" not in raw:
            continue
        k, v = raw.split("=", 1)
        k = k.strip()
        if k.startswith("export "):
            k = k[7:].strip()
        if not k or not (k[0].isalpha() or k[0] == "_") or not k.replace("_", "").isalnum():
            continue
        v = v.strip()
        if v[:1] in ('"', "'"):
            qch = v[0]
            buf = v[1:]
            end = -1
            while True:
                end = _find_close(buf, qch) if qch == '"' else buf.find(qch)
                if end >= 0:
                    break
                if i >= len(lines):
                    break
                buf += "\n" + lines[i]
                i += 1
            val_part = buf[:end] if end >= 0 else buf
            out[k] = _unescape_dq(val_part) if qch == '"' else val_part
            continue
        out[k] = v
    return out


def read_env(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return parse_env_text(f.read())
    except Exception:
        return {}


def atomic_write_text(path, text, mode=None):
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    tmp = os.path.join(d, ".%s.%d.%d.tmp" % (os.path.basename(path), os.getpid(), threading.get_ident()))
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass


def atomic_write_json(path, obj, mode=None, indent=None):
    atomic_write_text(path, json.dumps(obj, ensure_ascii=False, indent=indent), mode=mode)


def safe_join(base, rel):
    """把 rel 安全拼到 base 下；绝对路径、.. 逃逸、空路径一律抛 ValueError。"""
    if rel is None:
        raise ValueError("空路径")
    r = str(rel).replace("\\", "/").strip()
    if not r or r.startswith("/"):
        raise ValueError("非法相对路径: %r" % rel)
    norm = os.path.normpath(r)
    if norm in (".", "..") or norm.startswith(".." + os.sep) or os.path.isabs(norm):
        raise ValueError("路径越界: %r" % rel)
    b = os.path.realpath(base)
    target = os.path.realpath(os.path.join(b, norm))
    # 注意：允许 base 内软链接指向的既有文件路径字符串，但对 rel 本身拒绝越界；
    # 为防止 base 内预置软链接把写入引出 base，拒绝目标 realpath 逃出 base。
    if target != b and not target.startswith(b + os.sep):
        raise ValueError("路径越出目标目录: %r" % rel)
    return os.path.join(b, norm)


def is_regular_nonlink(path):
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode)


def _argv(pid):
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            raw = f.read()
        if not raw:
            return []
        return [x.decode("utf-8", "replace") for x in raw.split(b"\0") if x]
    except Exception:
        return []


def match_argv_script(argv, script_name):
    """纯 argv 精确匹配（供已读 /proc/<pid>/cmdline 的调用方复用，与 pid_matches_script 规则一致）。"""
    if not script_name or not argv:
        return False
    a = argv
    b0 = os.path.basename(str(a[0]))
    if b0 == script_name:
        return True
    if b0.startswith("python") and len(a) >= 2:
        arg1 = a[1]
        if arg1 in ("-c", "-m", "-"):
            return False
        return os.path.basename(arg1) == script_name
    if b0 in ("bash", "sh", "dash") and len(a) >= 2 and not str(a[1]).startswith("-"):
        return os.path.basename(a[1]) == script_name
    return False


def pid_matches_script(pid, script_name):
    """按精确 basename 匹配进程（拒绝子串匹配，避免 vim/grep 参数误命中）。"""
    if not script_name:
        return False
    return match_argv_script(_argv(pid), script_name)


def procs_by_script(script_name, exclude_pids=None):
    """返回 [(pid, argv_list)]，只匹配真正的脚本进程，vim/grep/tail 参数含同名文件不算。"""
    excl = set(exclude_pids or ()) | {os.getpid()}
    out = []
    try:
        pids = [int(x) for x in os.listdir("/proc") if x.isdigit()]
    except Exception:
        return out
    for pid in sorted(pids):
        if pid in excl:
            continue
        if pid_matches_script(pid, script_name):
            out.append((pid, _argv(pid)))
    return out


def tail_lines(path, n=200, chunk=262144):
    """高效读文件最后 n 行（找不到换行时持续向前读块，不截半行）。"""
    n = max(1, int(n))
    try:
        with open(path, "rb") as f:
            pos = f.seek(0, os.SEEK_END)
            buf = b""
            while pos > 0 and buf.count(b"\n") <= n:
                start = max(0, pos - chunk)
                f.seek(start)
                buf = f.read(pos - start) + buf
                pos = start
                if len(buf) > 16 * 1024 * 1024:
                    break
            lines = buf.decode("utf-8", "replace").splitlines()
            return lines[-n:]
    except Exception:
        return []
