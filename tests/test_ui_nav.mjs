#!/usr/bin/env node
// 导航与侧边栏一致性回归测试（不依赖浏览器，Node 直接跑）
// 运行：node tests/test_ui_nav.mjs
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import assert from "node:assert/strict";

const here = path.dirname(fileURLToPath(import.meta.url));
const html = fs.readFileSync(path.join(here, "..", "ui.html"), "utf8");

let passed = 0;
function check(name, fn) { fn(); passed++; console.log("  ok - " + name); }

// 1) 静态 HTML 检查（JS 还没跑时也不能闪错页/错高亮）
const navHtml = html.match(/<nav class="nav">([\s\S]*?)<\/nav>/)[1];
const navKeys = [...navHtml.matchAll(/data-nav="([^"]+)"/g)].map(m => m[1]);
check("侧边栏第一项必须是概览（overview），第二项是运行中心（center）", () => {
  assert.equal(navKeys[0], "overview");
  assert.equal(navKeys[1], "center");
});
check("静态 HTML 初始只有 overview 页面带 on、只有概览菜单带 on", () => {
  const onPages = [...html.matchAll(/<section class="page on" data-page="([^"]+)"/g)].map(m => m[1]);
  assert.deepEqual(onPages, ["overview"]);
  const onLinks = [...navHtml.matchAll(/<a\b[^>]*>/g)].map(m => m[0]).filter(t => /\bclass="[^"]*\bon\b[^"]*"/.test(t)).map(t => (t.match(/data-nav="([^"]+)"/) || [])[1]);
  assert.deepEqual(onLinks, ["overview"]);
  assert.ok(html.includes('<h1 id="pageTitle">概览</h1>'));
});

// 2) 提取导航 IIFE 在假 DOM 下执行
const marker = html.indexOf("var links=[].slice.call(document.querySelectorAll('[data-nav]'));");
const iifeStart = html.lastIndexOf("(function(){", marker);
assert.ok(iifeStart > 0, "找不到导航脚本");
const iifeEnd = html.indexOf("})();", iifeStart) + 5;
const iifeCode = html.slice(iifeStart, iifeEnd);

function makeClassList(init) {
  const s = new Set(init || []);
  return {
    toggle(c, on) { if (on === undefined) { s.has(c) ? s.delete(c) : s.add(c); } else if (on) s.add(c); else s.delete(c); },
    add(c) { s.add(c); }, remove(c) { s.delete(c); },
    contains(c) { return s.has(c); },
  };
}

function boot(hash) {
  const labels = { overview: "概览", center: "运行中心", backup: "备份", system: "系统备份", restore: "恢复", settings: "设置", logs: "日志" };
  const links = navKeys.map(k => ({
    dataset: { nav: k }, classList: makeClassList(k === "overview" ? ["on"] : []),
    attrs: {}, listeners: {},
    setAttribute(n, v) { this.attrs[n] = v; }, removeAttribute(n) { delete this.attrs[n]; },
    addEventListener(ev, fn) { this.listeners[ev] = fn; },
  }));
  const pages = navKeys.map(k => ({ dataset: { page: k }, classList: makeClassList(k === "overview" ? ["page", "on"] : ["page"]) }));
  const pageTitle = { textContent: "概览" };
  const body = { classList: makeClassList([]) };
  const byId = { pageTitle, burger: { onclick: null }, mask: { onclick: null } };
  const document = {
    querySelectorAll(sel) { return sel === "[data-nav]" ? links : sel === ".page" ? pages : []; },
    getElementById(id) { return byId[id]; },
    body,
  };
  const location = { hash: hash || "" };
  const listeners = {};
  const window = { addEventListener(ev, fn) { listeners[ev] = fn; } };
  const history = { replaceState(_a, _b, url) { location.hash = url; } };
  new Function("document", "location", "window", "history", iifeCode)(document, location, window, history);
  return { links, pages, pageTitle, location, listeners, window, labels };
}

function assertConsistent(env, key) {
  assert.equal(env.labels[key], env.pageTitle.textContent, "标题必须等于当前页名");
  for (const p of env.pages) assert.equal(p.classList.contains("on"), p.dataset.page === key, "可见页面只能是当前页");
  for (const a of env.links) {
    const on = a.dataset.nav === key;
    assert.equal(a.classList.contains("on"), on, "高亮菜单必须与当前页一致");
    assert.equal(a.attrs["aria-current"], on ? "page" : undefined);
  }
  assert.equal(env.location.hash, "#" + key, "URL hash 必须与当前页一致");
}

check("无 hash 打开：概览页 + 侧边栏第 1 项高亮 + 标题概览 + hash=#overview", () => {
  const e = boot("");
  assertConsistent(e, "overview");
  assert.equal(e.links[0].dataset.nav, "overview");
});
check("带 #center 打开：停在运行中心而不是回跳概览", () => {
  const e = boot("#center");
  assertConsistent(e, "center");
});
check("非法 hash 回退概览并规范化 URL", () => {
  const e = boot("#does-not-exist");
  assertConsistent(e, "overview");
});
check("逐个点击侧边栏菜单：高亮、可见区、标题、hash 四者一致", () => {
  const e = boot("");
  for (const a of e.links) {
    let prevented = false;
    a.listeners.click({ preventDefault() { prevented = true; } });
    assert.ok(prevented);
    assertConsistent(e, a.dataset.nav);
  }
});
check("hashchange（前进/后退或改 hash）同步页面与高亮", () => {
  const e = boot("#overview");
  e.location.hash = "#backup"; e.listeners.hashchange();
  assertConsistent(e, "backup");
  e.location.hash = "#center"; e.listeners.hashchange();
  assertConsistent(e, "center");
});
check("代码调用 __showPage('settings') 同步更新 hash（不会刷新后跳回）", () => {
  const e = boot("#center");
  e.window.__showPage("settings");
  assertConsistent(e, "settings");
});

console.log("\n导航测试全部通过：" + passed + " 项");