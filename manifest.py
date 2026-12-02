#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成文件清单（jsonl.zst）：路径/类型/模式/属主/大小/mtime。

支持多个根目录并加前缀，例如：
  build(out, [(stage, ""), ("/etc", "etc/")])
"""
import json, os, subprocess, sys


def _walk(root, prefix, out_fh):
    n = 0
    root = os.path.abspath(root)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in dirnames + filenames:
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root)
            if rel == ".":
                continue
            try:
                st = os.lstat(full)
            except OSError:
                continue
            rec = {"p": prefix + rel, "m": st.st_mode & 0o7777, "u": st.st_uid, "g": st.st_gid,
                   "t": "l" if os.path.islink(full) else ("d" if os.path.isdir(full) else "f"),
                   "z": st.st_size if not os.path.isdir(full) else 0, "mt": int(st.st_mtime)}
            out_fh.write((json.dumps(rec, ensure_ascii=False) + "\n").encode())
            n += 1
    return n


def build(out, roots, compress="zstd -3 -T0 -q"):
    """roots: [(root_dir, prefix), ...]"""
    p = subprocess.Popen(compress.split() + ["-o", out], stdin=subprocess.PIPE)
    total = 0
    for root, prefix in roots:
        total += _walk(root, prefix, p.stdin)
    p.stdin.close()
    p.wait()
    return total


if __name__ == "__main__":
    out = sys.argv[1]
    roots = [(sys.argv[2], "")]
    print(build(out, roots))
