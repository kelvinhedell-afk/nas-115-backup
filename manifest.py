#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成文件清单（jsonl.zst）：路径/类型/模式/属主/大小/mtime。

支持多个根目录并加前缀，例如：
  build(out, [(stage, ""), ("/etc", "etc/")])
t: f=普通文件, d=目录, l=软链接(记录 ln 目标)

约束（与打包保持一致，否则恢复验收会把「tar 本来就不收的条目」误报缺失）：
- excludes 与 skip_fn 同时在目录遍历层剪枝和文件层过滤；
- Unix socket 不写进清单（GNU tar 本身也会跳过 socket）。
"""
import fnmatch, json, os, posixpath, stat, subprocess, sys, tempfile


def _clean_rel(p):
    s = str(p or "").replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return posixpath.normpath(s) if s else ""


def _match_excl(p, patterns):
    if not patterns:
        return False
    pn = _clean_rel(p)
    if not pn or pn == ".":
        return False
    for raw in patterns:
        if not raw:
            continue
        pat_n = _clean_rel(str(raw).strip())
        if not pat_n or pat_n == ".":
            continue
        base = pat_n.rstrip("/")
        if pn == base or pn.startswith(base + "/"):
            return True
        if fnmatch.fnmatchcase(pn, pat_n) or fnmatch.fnmatchcase(posixpath.basename(pn), pat_n):
            return True
    return False


def _should_skip(full_rel, p_full, excludes, skip_fn):
    if skip_fn is not None:
        try:
            if skip_fn(full_rel):
                return True
        except Exception:
            pass
    return _match_excl(full_rel, excludes) or (_match_excl(p_full, excludes) if p_full != full_rel else False)


def _walk(root, prefix, out_fh, excludes=None, skip_fn=None, errs=None):
    n = 0
    root = os.path.abspath(root)
    def _onerr(e):
        if errs is not None and getattr(e, 'errno', None) != 2:
            errs.append((getattr(e, 'filename', '') or root, e.strerror or str(e)))
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=_onerr):
        rel_d = os.path.relpath(dirpath, root)
        base_rel = "" if rel_d == "." else rel_d.replace(os.sep, "/")
        keep_dirs = []
        for dn in dirnames:
            full_rel = posixpath.join(base_rel, dn) if base_rel else dn
            p_full = prefix + full_rel
            if _should_skip(full_rel, p_full, excludes, skip_fn):
                continue
            keep_dirs.append(dn)
            full = os.path.join(dirpath, dn)
            # 软链接指向目录：followlinks=False 时 os.walk 不会深入，这里写一条 l 记录即可
            if _emit_one(full, p_full, out_fh, errs=errs):
                n += 1
        dirnames[:] = keep_dirs
        for fn in filenames:
            full_rel = posixpath.join(base_rel, fn) if base_rel else fn
            p_full = prefix + full_rel
            if _should_skip(full_rel, p_full, excludes, skip_fn):
                continue
            if _emit_one(os.path.join(dirpath, fn), p_full, out_fh, errs=errs):
                n += 1
    return n


def _emit_one(full, p_name, out_fh, errs=None):
    try:
        st = os.lstat(full)
    except OSError as e:
        if errs is not None and getattr(e, 'errno', None) != 2:
            errs.append((full, e.strerror or str(e)))
        return False
    mode = st.st_mode
    if stat.S_ISSOCK(mode):
        return False
    if stat.S_ISLNK(mode):
        t = "l"
        ln = None
        try:
            ln = os.readlink(full)
        except OSError as e:
            if errs is not None and getattr(e, 'errno', None) != 2:
                errs.append((full, e.strerror or str(e)))
    elif stat.S_ISDIR(mode):
        t, ln = "d", None
    elif stat.S_ISREG(mode):
        t, ln = "f", None
    else:
        t, ln = "o", None
    rec = {"p": p_name, "m": mode & 0o7777, "u": st.st_uid, "g": st.st_gid,
           "t": t, "z": st.st_size if t == "f" else 0, "mt": int(st.st_mtime)}
    if ln is not None:
        rec["ln"] = ln[:1024]
    out_fh.write((json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8"))
    return True


def build(out, roots, compress='zstd -3 -T0 -q', excludes=None, skip_fn=None):
    """roots: [(root_dir, prefix), ...]；excludes/skip_fn 用于与 tar 保持同一套排除规则。"""
    out = os.path.abspath(out)
    out_dir = os.path.dirname(out)
    os.makedirs(out_dir, exist_ok=True)
    tmp_out = "%s.part.%d" % (out, os.getpid())
    cmd = compress.split() if isinstance(compress, str) else list(compress)
    err_f = tempfile.TemporaryFile()
    p = None
    broken = False
    total = 0
    ok = False
    errs = []
    try:
        p = subprocess.Popen(cmd + ["-q", "-f", "-o", tmp_out], stdin=subprocess.PIPE, stderr=err_f)
        try:
            for root, prefix in roots:
                if not os.path.isdir(root):
                    raise RuntimeError('清单根目录不存在或不是目录：%s' % root)
                total += _walk(root, prefix, p.stdin, excludes, skip_fn=skip_fn, errs=errs)
            if errs:
                sample = '；'.join('%s(%s)' % (a, b) for a, b in errs[:3])
                raise RuntimeError('清单扫描遇到 %d 个不可读项（%s），已拒绝产出残缺清单以防漏备' % (len(errs), sample))
        except BrokenPipeError as be:
            if errs or p.poll() not in (None, 0):
                try:
                    p.stdin.close()
                except Exception:
                    pass
                raise RuntimeError('清单写入中断（zstd 提前退出或扫描错误）：%s' % be)
            broken = True
        except Exception:
            try:
                p.stdin.close()
            except Exception:
                pass
            p.wait()
            raise
        try:
            p.stdin.close()
        except BrokenPipeError:
            broken = True
        rc = p.wait()
        err_f.seek(0)
        err = err_f.read().decode("utf-8", "replace")[-400:]
        if broken or rc != 0:
            raise RuntimeError("清单压缩失败(zstd rc=%s): %s" % (rc, err))
        os.replace(tmp_out, out)
        ok = True
        return total
    finally:
        if p is not None and p.poll() is None:
            try:
                p.kill()
            except Exception:
                pass
            p.wait()
        err_f.close()
        if not ok:
            try:
                if os.path.exists(tmp_out):
                    os.unlink(tmp_out)
            except OSError:
                pass


if __name__ == "__main__":
    out = sys.argv[1]
    roots = [(sys.argv[2], "")]
    print(build(out, roots))
