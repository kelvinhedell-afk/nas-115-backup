#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""快照台账（只读）：列出可发送的快照链，评估 btrfs send 增量可行性。"""
import json, os, subprocess, sys

SNAP = "/vol1/@snapshot"


def run(cmd, t=30):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=t)
        return (p.stdout or "").strip()
    except Exception as e:
        return "ERR " + str(e)[:80]


def show(p):
    out = run(["btrfs", "subvolume", "show", p])
    d = {}
    for line in out.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            d[k.strip().lower()] = v.strip()
    return d


def main():
    res = {"root": SNAP, "groups": {}}
    try:
        groups = sorted(os.listdir(SNAP))
    except Exception as e:
        print(json.dumps({"err": str(e)[:80]})); return
    for g in groups:
        gp = os.path.join(SNAP, g)
        try:
            snaps = sorted(os.listdir(gp))
        except Exception:
            continue
        items = []
        for s in snaps:
            p = os.path.join(gp, s)
            info = show(p)
            items.append({"name": s, "ro": run(["btrfs", "property", "get", p, "ro"]),
                          "uuid": info.get("uuid", ""), "parent_uuid": info.get("parent uuid", ""),
                          "created": info.get("creation time", "")})
        res["groups"][g] = items
    print(json.dumps(res, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
