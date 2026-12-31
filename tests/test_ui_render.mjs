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

const code = ["esc", "fmtSize", "fmtBytes", "currentSources", "renderCompare"].map(extractFunction).join("\n");

// ---- 假 DOM ----
function makeEnv() {
  const els = {};
  const $ = (id) => (els[id] ||= { innerHTML: "", textContent: "", value: "", style: {} });
  const api = new Function("$", "var CMP_ABORT='';\n" + code +
    "\nreturn {renderCompare, fmtSize, currentSources};")($);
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
    expect: { meta: ["未跑完"] },
    expectNot: { files: ["完全一致", "没有待上传文件"] },
    defect: false,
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
    expect: { files: ["共 600 个"] },
    expectNot: { files: ["共 500 个"] },
    defect: false,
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
// ---- 实时进度视图（renderCompareLive）：核对过程中必须看得出"到哪一步、预计多久" ----
const liveCode = ["esc", "fmtSpan", "fmtNum", "renderCompareLive"].map(extractFunction).join("\n");

function makeLiveEnv() {
  const els = {};
  const $ = (id) => (els[id] ||= { innerHTML: "", textContent: "", value: "", style: {} });
  const api = new Function("$", liveCode + "\nreturn {renderCompareLive};")($);
  return { $, api, els };
}

const liveCases = [
  {
    name: "读取目录阶段：显示已读 x/y 与预计剩余时间",
    p: { phase: "resolve", phase_label: "读取 115 目录结构", pct: 0.4, list_done: 120, list_total: 320,
         src: "/vol1/1000/Photos", src_i: 1, src_n: 1, elapsed: 80, eta: 133 },
    expect: { html: ["已读取 115 目录 120 / 320", "预计还需 2 分 13 秒", "进度 <b>40%</b>", "已用 1 分 20 秒"],
              meta: ["核对进行中", "40%"] },
  },
  {
    name: "逐文件比对阶段：显示已比对数量与待上传/不一致计数",
    p: { phase: "compare", phase_label: "逐个文件比对", pct: 0.62, files_done: 1200, files_total: 12000,
         counts: { match: 1197, missing: 3, differ: 2 }, current: "/vol1/1000/Photos/a.jpg",
         src: "/vol1/1000/Photos", src_i: 1, src_n: 1, elapsed: 95, eta: 58 },
    expect: { html: ["已比对文件 1,200 / 12,000", "待上传 3", "大小不一致 2", "当前：/vol1/1000/Photos/a.jpg"],
              meta: ["62%"] },
  },
  {
    name: "扫描本地目录阶段：不编造预计时间",
    p: { phase: "walk", phase_label: "扫描本地目录", pct: 0.1, walk_dirs: 120, walk_files: 8000,
         src: "/vol1/1000/Photos", src_i: 1, src_n: 2, elapsed: 12, eta: 0 },
    expect: { html: ["已扫描本地 120 个目录 / 8,000 个文件", "第 1/2 个源目录", "读完目录后才能估算剩余时间"] },
    expectNot: { html: ["预计还需 0 秒"] },
  },
  {
    name: "有进度但还不能估时：说正在估算，不显示 0 秒",
    p: { phase: "compare", phase_label: "逐个文件比对", pct: 0.3, files_done: 2, files_total: 100,
         counts: { match: 1, missing: 1, differ: 0 }, elapsed: 0, eta: null },
    expect: { html: ["正在估算剩余时间"] },
    expectNot: { html: ["预计还需 0 秒"] },
  },
  {
    name: "pct 越界（>1）不能画出超过 100% 的条",
    p: { phase: "compare", phase_label: "逐个文件比对", pct: 1.7, files_done: 10, files_total: 10,
         counts: { match: 10, missing: 0, differ: 0 }, eta: 0 },
    expect: { html: ["width:100%"] },
    expectNot: { html: ["width:170%"] },
  },
];

let liveFailed = 0;
for (const c of liveCases) {
  const { api, els } = makeLiveEnv();
  api.renderCompareLive(c.p, true);
  const html = els.cmpLive.innerHTML || "";
  const meta = els.cmpMeta.textContent || "";
  const hay = (k) => (k === "html" ? html : meta);
  const ok = Object.entries(c.expect || {}).every(([k, subs]) => subs.every((s) => hay(k).includes(s))) &&
             Object.entries(c.expectNot || {}).every(([k, subs]) => subs.every((s) => !hay(k).includes(s)));
  console.log((ok ? "PASS          " : "FAIL          ") + c.name);
  if (!ok) {
    liveFailed++;
    console.log("   期望：" + JSON.stringify(c.expect));
    if (c.expectNot) console.log("   不应出现：" + JSON.stringify(c.expectNot));
    console.log("   html=" + JSON.stringify(html.slice(0, 400)));
    console.log("   meta=" + JSON.stringify(meta));
  }
}

// ---- 告警卡片（renderAlerts）：等级、推送结果、未配置 token 的提示都得看得见 ----
const alertCode = "var LVCN={debug:'调试',info:'信息',notice:'提醒',warn:'警告',error:'错误',critical:'严重'};" +
  "var LVCLR={debug:'x',info:'x',notice:'x',warn:'var(--warn)',error:'var(--err)',critical:'var(--err)'};\n" +
  extractFunction("esc") + "\n" +
  extractFunction("renderAlerts");

function makeAlertEnv() {
  const els = {};
  const $ = (id) => (els[id] ||= { innerHTML: "", textContent: "", value: "", style: {} });
  const api = new Function("$", alertCode + "\nreturn {renderAlerts};")($);
  return { $, api, els };
}

const alertCases = [
  {
    name: "未配置 token：卡片要说清楚「配好后异常会自动推到微信」，不能沉默",
    items: [], st: { token_set: false, level: "warn", daily_max: 30, today_pushed: 0 },
    expect: { meta: ["尚未配置 PushPlus token"], list: ["最近没有告警"] },
  },
  {
    name: "token 已填但开关关着：卡片要直说「开关已关闭」，否则人以为没配好",
    items: [],
    st: { token_set: true, enabled: false, level: "warn", daily_max: 30, today_pushed: 0 },
    expect: { meta: ["已配置 token", "开关已关闭"] },
  },
  {
    name: "token 已填且开关开着：不出现「开关已关闭」的误导提示",
    items: [],
    st: { token_set: true, enabled: true, level: "warn", daily_max: 30, today_pushed: 0 },
    expect: { meta: ["已配置 token"] },
    expectNot: { meta: ["开关已关闭"] },
  },
  {
    name: "有告警：等级中文 + 标题 + 明细 + 推送状态都要出现",
    items: [
      { ts: "2026-12-03 20:16:25", lv: "warn", title: "本轮自动停止",
        detail: "不在上传时间窗（01:00-06:00）内，还剩 100 个文件 / 12.3 GB 待传", queued: true, pushed: true },
      { ts: "2026-12-03 20:20:00", lv: "error", title: "115 风控 405",
        detail: "IP 级风控，已进入 2 小时冷却", queued: false, pushed: false, why: "去重（30 分钟内已推过）" },
    ],
    st: { token_set: true, level: "warn", daily_max: 30, today_pushed: 1, last: "2026-12-03 20:16:26", last_ok: true },
    expect: { meta: ["已配置 token", "今日已推 1/30", "成功"],
              list: ["警告", "本轮自动停止", "已交 PushPlus", "错误", "115 风控 405", "去重"] },
    expectNot: { list: ["undefined", "null"] },
  },
];

let alertFailed = 0;
for (const c of alertCases) {
  const { api, els } = makeAlertEnv();
  api.renderAlerts(c.items, c.st);
  const list = els.alertList.innerHTML || "";
  const meta = els.ntMeta.textContent || "";
  const hay = (k) => (k === "list" ? list : meta);
  const ok = Object.entries(c.expect || {}).every(([k, subs]) => subs.every((s) => hay(k).includes(s))) &&
             Object.entries(c.expectNot || {}).every(([k, subs]) => subs.every((s) => !hay(k).includes(s)));
  console.log((ok ? "PASS          " : "FAIL          ") + c.name);
  if (!ok) {
    alertFailed++;
    console.log("   期望：" + JSON.stringify(c.expect));
    console.log("   list=" + JSON.stringify(list.slice(0, 400)));
    console.log("   meta=" + JSON.stringify(meta));
  }
}

// ---- 运行中心「现在在做什么」与备份时间显示 ----
const centerCode = ["esc", "fmtBytes", "fmtDur", "fmtHMS", "fmtDateYMD", "cronWhen",
                    "_imgTarget", "renderCenter", "_bkPretty"].map(extractFunction).join("\n");

function makeCenterEnv(S) {
  const els = {};
  const $ = (id) => (els[id] ||= { innerHTML: "", textContent: "", value: "", style: {} });
  const api = new Function("$", "S", centerCode +
    "\nreturn {renderCenter, fmtHMS, fmtDateYMD, _imgTarget, _bkPretty};")($, S);
  return { $, api, els };
}

const centerCases = [
  {
    name: "主同步：显示正在传的文件名、目标路径与 hh:mm:ss 剩余时间",
    S: { running: true, cfg: { TARGET_ROOT: "NAS备份" }, cron: null,
         progress: { src: "/vol1/1000/Photos",
                     current: { name: "Photos/a.jpg", size: 2048, target: "NAS备份/Photos/a.jpg" },
                     stat: { percent: 12, speed: "1.2 MB/s", eta_seconds: 62 } } },
    expect: { html: ["Photos/a.jpg", "115:NAS备份/Photos/a.jpg", "00:01:02", "12%"] },
  },
  {
    name: "快照镜像：显示分片文件、115 目标、百分比与剩余时间",
    S: { running: false, cfg: { TARGET_ROOT: "NAS备份" }, cron: null,
         snapshot_image: { vol: "1000", stage: "uploading", size: 1073741824, uploaded: 107374182,
                           pct: 10, speed_bps: 1048576, current_file: "x.tar.zst.part001",
                           part_index: 1, part_count: 12, eta_seconds: 900 } },
    expect: { html: ["x.tar.zst.part001", "分片 1/12", "115:/NAS备份/系统快照/1000/x.tar.zst.part001",
                     "10.00%", "00:15:00"] },
  },
  {
    name: "系统配置备份：读取实时进度显示文件名、目标、已传/总量与剩余时间",
    S: { running: false, cfg: { TARGET_ROOT: "NAS备份" }, cron: null, sysbak_running: [],
         system_live: { stage: "uploading", ts: Math.floor(Date.now() / 1000),
                        current_file: "sysconfig-x.tar.zst", target: "/NAS备份/系统备份/sysconfig-x.tar.zst",
                        uploaded: 1048576, total: 2097152, pct: 50, speed_bps: 1048576,
                        eta: "00:00:05", eta_seconds: 5 } },
    expect: { html: ["sysconfig-x.tar.zst", "/NAS备份/系统备份/sysconfig-x.tar.zst", "50.0%", "00:00:05"] },
  },
  {
    name: "没有任务时不编造进度",
    S: { running: false, cfg: { TARGET_ROOT: "NAS备份" }, cron: null },
    expect: { html: ["当前没有后台任务"] },
    expectNot: { html: ["正在传", "预计剩余"] },
  },
];

let centerFailed = 0;
for (const c of centerCases) {
  const { api, els } = makeCenterEnv(c.S);
  api.renderCenter(c.S);
  const html = els.nowDoing.innerHTML || "";
  const ok = Object.entries(c.expect || {}).every(([k, subs]) => subs.every((s) => html.includes(s))) &&
             Object.entries(c.expectNot || {}).every(([k, subs]) => subs.every((s) => !html.includes(s)));
  console.log((ok ? "PASS          " : "FAIL          ") + c.name);
  if (!ok) {
    centerFailed++;
    console.log("   期望：" + JSON.stringify(c.expect));
    if (c.expectNot) console.log("   不应出现：" + JSON.stringify(c.expectNot));
    console.log("   html=" + JSON.stringify(html.slice(0, 400)));
  }
}

const fmtEnv = makeCenterEnv({ cfg: { TARGET_ROOT: "NAS备份" } });
const fmtChecks = [
  ["fmtHMS(90061) 小时不截断", fmtEnv.api.fmtHMS(90061) === "25:01:01", fmtEnv.api.fmtHMS(90061)],
  ["fmtDateYMD 本地日期", fmtEnv.api.fmtDateYMD(new Date(2026, 11, 31)) === "2026-12-31",
   fmtEnv.api.fmtDateYMD(new Date(2026, 11, 31))],
  ["_bkPretty 快照时间", fmtEnv.api._bkPretty({ stamp: "20261231-033002" }) === "2026-12-31 03:30:02",
   fmtEnv.api._bkPretty({ stamp: "20261231-033002" })],
  ["_bkPretty 设置时间", fmtEnv.api._bkPretty({ stamp: "20261231-0325" }) === "2026-12-31 03:25",
   fmtEnv.api._bkPretty({ stamp: "20261231-0325" })],
];
let fmtFailed = 0;
for (const [name, ok, got] of fmtChecks) {
  console.log((ok ? "PASS          " : "FAIL          ") + name);
  if (!ok) { fmtFailed++; console.log("   实际=" + JSON.stringify(got)); }
}

console.log("\n合计：断言 " + (cases.length - defects + liveCases.length + alertCases.length +
            centerCases.length + fmtChecks.length) + " 条，其中失败 " +
            (failed + liveFailed + alertFailed + centerFailed + fmtFailed) +
            " 条；已知缺陷用例 " + defects + " 条");
process.exit(failed + liveFailed + alertFailed + centerFailed + fmtFailed ? 1 : 0);
