#!/usr/bin/env node
// ui.html 的"核对结果"渲染测试：把 renderCompare 从页面里抠出来，在 Node 里用假 DOM 跑。
// 目的：验证界面到底会不会在"没有证据"的时候打出绿字。
//
// 运行：node tests/test_ui_render.mjs
// KNOWN DEFECT 标记的用例断言的是"当前会把绿的错误结论打出来"，
// 一旦界面修好，这些用例会失败，提醒把它改成正确断言。

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const html = fs.readFileSync(path.join(here, "..", "ui.html"), "utf8");

// ---- 从页面里抠出需要的函数（按大括号配对，跳过字符串） ----
function extractFunction(name) {
  const start = html.indexOf("function " + name + "(");
  if (start < 0) throw new Error("找不到函数：" + name);
  let i = html.indexOf("{", start);
  let depth = 0;
  let quote = null;
  for (let j = i; j < html.length; j++) {
    const ch = html[j];
    const prev = html[j - 1];
    if (quote) {
      if (ch === quote && prev !== "\\") quote = null;
      continue;
    }
    if (ch === "'" || ch === '"' || ch === "`") { quote = ch; continue; }
    if (ch === "{") depth++;
    else if (ch === "}") {
      depth--;
      if (depth === 0) return html.slice(start, j + 1);
    }
  }
  throw new Error("函数不完整：" + name);
}

const code = ["fmtSize", "fmtBytes", "currentSources", "renderCompare"].map(extractFunction).join("\n");

// ---- 假 DOM ----
function makeEnv() {
  const els = {};
  const $ = (id) => (els[id] ||= { innerHTML: "", textContent: "", value: "", style: {} });
  const api = new Function("$", code + "\nreturn {renderCompare, fmtSize, currentSources};")($);
  return { $, api, els };
}

const cases = [
  {
    name: "正常有缺件：应报数量并列出文件名",
    payload: {
      ts: "2026-11-17 09:00:00", done: true,
      sources: [{ src: "/vol1/1000/Photos", local_files: 10, local_bytes: 100,
                  counts: { match: 7, missing: 3, differ: 0 },
                  new_files: [{ path: "a.jpg", size: 1 }, { path: "b.jpg", size: 2 },
                              { path: "c.jpg", size: 3 }] }],
    },
    expect: { files: ["待上传文件", "a.jpg"], meta: ["待上传合计 3"] },
    defect: false,
  },
  {
    name: "核对进行中（done=false）：不能当作通过",
    payload: { ts: new Date(Date.now() - 60e3).toISOString().slice(0, 19).replace("T", " "),
               done: false,
               sources: [{ src: "/vol1/1000/Photos", local_files: 10,
                           counts: { match: 0, missing: 0, differ: 0 }, new_files: [] }] },
    expect: { files: ["没有待上传文件"] },
    defect: true,
    note: "界面仍不看 done 字段：跑到一半的空结果会被渲染成绿字（遗留缺陷）",
  },
  {
    name: "风控导致核对没跑（blocked=true, sources=[]）：不能报绿",
    payload: { ts: "x", done: true, blocked: true, sources: [] },
    expect: { meta: ["风控"] },
    expectNot: { files: ["完全一致"] },
    defect: false,
  },
  {
    name: "大小不一致但无缺件：必须报出来",
    payload: { ts: "x", done: true,
               sources: [{ src: "/vol1/1000/Photos", local_files: 10,
                           counts: { match: 9, missing: 0, differ: 1 }, new_files: [] }] },
    expect: { files: ["大小不一致"] },
    expectNot: { files: ["完全一致", "没有待上传文件"] },
    defect: false,
  },
  {
    name: "所有源目录都读取失败（error）：必须报错，不能报绿",
    payload: { ts: "x", done: true,
               sources: [{ src: "/vol1/1000/Photos", error: "115 风控：405", local_files: 0,
                           counts: { match: 0, missing: 0, differ: 0 }, new_files: [] }] },
    expect: { files: ["不完整"] },
    expectNot: { files: ["完全一致"] },
    defect: false,
  },
  {
    name: "明细被截断（counts.missing=600，明细只有 500）：不能少报",
    payload: { ts: "x", done: true,
               sources: [{ src: "/vol1/1000/Photos", local_files: 600,
                           counts: { match: 0, missing: 600, differ: 0 },
                           new_files: Array.from({ length: 500 }, (_, i) => ({ path: "f" + i, size: 1 })) }] },
    expect: { files: ["共 500 个"] },
    defect: true,
    note: "界面用明细长度当总数，把 600 说成 500",
  },
];

let failed = 0;
let defects = 0;
for (const c of cases) {
  const { api, els } = makeEnv();
  api.renderCompare(c.payload, false);
  const files = els.cmpFiles.innerHTML || "";
  const meta = els.cmpMeta.textContent || "";
  const hay = (k) => (k === "files" ? files : meta);
  const ok = Object.entries(c.expect || {}).every(([k, subs]) => subs.every((s) => hay(k).includes(s))) &&
             Object.entries(c.expectNot || {}).every(([k, subs]) => subs.every((s) => !hay(k).includes(s)));
  if (c.defect) {
    defects++;
    console.log((ok ? "KNOWN-DEFECT  " : "FIXED?  ") + c.name + (ok ? "" : "  <-- 行为已变，请更新用例"));
    if (!ok) {
      console.log("   期望当前仍出现：" + JSON.stringify(c.expect));
      console.log("   实际 files=" + JSON.stringify(files.slice(0, 160)));
    }
    if (ok && c.note) console.log("   说明：" + c.note);
  } else {
    console.log((ok ? "PASS          " : "FAIL          ") + c.name);
    if (!ok) {
      failed++;
      console.log("   期望：" + JSON.stringify(c.expect));
      console.log("   files=" + JSON.stringify(files.slice(0, 200)));
      console.log("   meta=" + JSON.stringify(meta.slice(0, 200)));
    }
  }
}
console.log("\n合计：断言 " + (cases.length - defects) + " 条，其中失败 " + failed +
            " 条；已知缺陷用例 " + defects + " 条");
process.exit(failed ? 1 : 0);
