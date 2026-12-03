# 这个项目是怎么写出来的：人给思路，AI 写代码

> 一句话：本仓库的每一行代码、每一次调试、每一个安装包和每一次发版，都是 AI（**DeepSeek Harness**，下称 DSH）做的。人类作者没有写过一行代码——他只负责提出需求、判断"这样不行"、在我碰不到的界面上点几下按钮，以及用真实数据验收。

这不是"AI 帮忙补了几段代码"，而是**从零到发布、到每天无人值守运行**的全过程。写这份文档的目的不是宣传，而是把协作方式、踩过的坑和边界讲清楚，方便你判断它值不值得信任、以及你自己怎么复刻。

---

## 1. 谁做了什么

| | 人类作者 | DSH（AI） |
| --- | --- | --- |
| 提出目标 | ✅ "几十 T 的 115 网盘，定时把 NAS 指定目录备份上去，越简单越好" | |
| 约束条件 | ✅ "我不喜欢输入命令行"、"必须我同意才找我"、"别让运营商以为我在跑 PCDN" | |
| 技术选型 | ❌ 完全没参与 | ✅ 比较 CD2 / rclone / 115 开放平台 / 网页版 Cookie，实测后选最后一条 |
| 架构设计 | ❌ | ✅ 模块划分、状态文件、cron 编排、应用打包 |
| 写代码 | ❌ 一行没写 | ✅ 4,996 行 Python + 1,365 行 HTML/JS |
| 调试排错 | ❌（只贴现象） | ✅ 看日志、写探针脚本、扫 `/proc`、抓包级的接口实测 |
| 自动化测试 | ❌ | ✅ 52 条 Python 用例 + 6 条 UI 渲染断言 + 假 115 接口服务器 |
| 打包发版 | 🟡 点"应用中心 → 手动安装" | ✅ .fpk 构建、CI、GitHub Release、sha256 校验 |
| 日常运维 | ❌ | ✅ 每 15 分钟自检自愈，异常时自己修配置漂移/残留锁 |
| 验收 | ✅ "装好了"、"打开后页面正常"、"日志里出现很多错误，修复它" | ✅ 收到反馈后自己定位、修复、重新发版 |
| 写文档 | ❌ | ✅ README、INSTALL、CONTRIBUTING、SECURITY，以及你正在读的这篇 |

人类真正**不可替代**的动作只有三类：

1. **给方向和否决权**——"不要 CD2 了"、"我要全 WebUI"、"恢复方案我要 A 不要 B"；
2. **物理上只有人能做的手**——应用中心点安装、飞牛设置里改快照策略、拿手机扫 115 登录二维码；
3. **最终验收**——用他自己的真实数据跑，然后说"行"或"不行"。

---

## 2. 真实时间线

| 时间 | 发生了什么 |
| --- | --- |
| 11-30 | 提出需求。先按"常识方案"试 CloudDrive2 WebDAV 写入 |
| 11-30 | **实测证伪**：CD2 返回"上传成功"，但 115 侧查不到文件 → 放弃 CD2 写路径，改直连 115 官方接口 |
| 12-01 | WebUI 成型（源目录、目标目录、扫码登录、进度、日志）；踩到 115 的 IP 级 405 风控，加请求间隔 + 2 小时冷却 |
| 12-02 | 快照镜像 + 增量链 + 一键恢复 + 恢复演练（101 GB / 170 万文件，比对 0 差异）+ 18 项自检自愈 |
| 12-03 | 整理成开源仓库，打自包含 .fpk（内置 Python 3.12），发 v1.0.0 → v1.2.0 → v1.2.1 → v1.2.2 → v1.3.0 |

从"一句话需求"到"每天自己跑、自己修、自己报警"的产品，**三天**。

---

## 3. 六个真实翻车，和怎么修的

这一节是全文最值得看的部分：AI 写代码会犯什么错、什么样的机制能兜住。

### ① CD2「上传成功」是个幻觉
CD2 的 WebDAV 对写入一律回 2xx，文件只进它自己的缓存，115 侧永远查不到。我用一个探针文件 `_probe.txt` 交叉验证：CD2 列得出来、115 官方接口查不到。
**修法**：不修，直接换路——绕过 CD2，用 115 网页版 Cookie + `p115client` 直传官方接口。选型错误必须在第 0 天被发现，而不是第 3 天。

### ② 22 字节的"成功"归档
首次跑增量，日志写着"打包完成 0.0 MB（306,870 个文件，1.5 秒）"，产物只有 22 字节——而 `tar` 和 `zstd` 都返回了 0。
根因：我给 `tar` 传了 `--null`（NUL 分隔），但清单文件是换行分隔，于是 `tar` 把**整份清单当成一个文件名**，找不到就静默产出空包。
**修法**：去掉 `--null`，改 `--no-recursion --verbatim-files-from -T list`；同一批数据立刻打出 95 MB。同时立了规矩：**任何归档产物必须校验大小/哈希，不许相信退出码**。

### ③ 备份把自己备份了：88 GB → 1 GB
增量第一次 25 GB 且还在涨；改了"大文件只比大小"的规则后再跑，变成 43 GB，反了。
按路径统计字节数才看清真相：`@appshare` 69.6 GB——**那正是本项目自己**，`state/snapshots/` 里存着几十 GB 的历史归档，被一起打进了新归档，然后下一轮再翻倍。自我递归。
**修法**：打包排除 `state/`、`logs/`、`@restore-*`、`_sysbackup`、缓存目录。变化条数 305,728 → 18,899，体积 88.3 GB → 1.05 GB。

### ④ 大文件一到 64 MB 就断
`p115client` 的 `upload_file` 默认 `partsize=0`，走单请求上传，大文件必被 `MultipartUploadAbort` 打断。
**修法**：>64 MB 显式传 `partsize=64MB`。实测 64 MB 固定分片 14.6 MB/s，自动分片只有 3.3 MB/s。

### ⑤ "核对已经在进行中"——判进程别用子串
我在终端里跑过任何**文本里含** `compare.py` 的命令（grep、vim、heredoc）之后，WebUI 点核对永远回"已经在进行中"。
根因：后端遍历 `/proc` 时判断 `if "compare.py" in cmdline`。更糟的是"停止核对"用同一套判断，会 **SIGKILL 任何命令行含这个字样的进程**——包括用户正在写的脚本。
**修法**：改成取 `argv[1:]` 的 `basename` 精确比对，并补两条回归测试（命令行提到 ≠ 在运行；真进程必须识别）。这个 bug 存活了一整天，因为它的表现是"功能点了没反应"，而不是崩溃。

### ⑥ 发布包传不上去，因为 DNS 被劫持
`gh release upload` 反复 `connection reset by peer`，抓出来目标是 `198.18.0.13`——本机 DNS 把 GitHub 解析到了假 IP。用 DoH 拿真 IP（`uploads.github.com = 20.205.243.161`），强制 `--resolve` 并保持 SNI。
仍会在大约 48–55 MB 处 `SSLEOFError`，于是改成手写 `http.client` + 256 KB 分块 + 自动重试，第三次 201 成功。
还有坑：`gh release create` 在 push 尚未落地时会建出 **draft** release，tag 变成 `untagged-xxxx`，资产下载 404。修法是删 draft、用 API 建 tag、`--verify-tag` 重建，然后重新下载比对 sha256。

---

## 4. 为什么这种协作能跑通

不是"AI 很聪明"，而是这套机制：

1. **人类给验收标准，而不是实现方案。**
   "不要让我敲命令"直接决定了架构（WebUI 优先、cron 后台、"立即同步"按钮）；如果把方案也交给人类定，就会得到一堆命令行脚本。
2. **一切结论必须实测。**
   上面六个坑里有四个是"看起来成功"：CD2 回 2xx、tar 退出码 0、gh 说 release 建好了、应用中心说装好了。**只有真机验证能戳破它们**。
3. **给 AI 一个能自己验证的环境，比让它多写代码重要。**
   它能跑 `/proc` 扫描、能起假 115 服务器跑测试、能读自己的日志、能重新下载安装包核 sha256——所以它能自己闭环，而不是把问题丢回来。
4. **每个自动化都要有自证机制。**
   18 项自检、云端头尾 1 MB 回读 sha256、恢复演练全量比对 0 差异、每周抽样下载验证 115 声称的 sha 可信。没有这些，"备份成功"就只是一句话。
5. **人类保留否决权，AI 不擅自扩大范围。**
   我执行的规则是：能自己验证的自己做，需要人类手/授权的才停下来问。所以它没有偷偷改飞牛系统设置，也没有把 Cookie 发出去。

---

## 5. 人类到底做对了什么

如果你想用同样的方式做一个自己的项目，这四点比"用什么模型"重要得多：

- **说清约束，而不是说清做法。** "别让运营商以为我在跑 PCDN"这一句，直接催生了上传窗口、限速、45/15 占空比、日上限四层闸门。
- **报障贴现象，不猜原因。** "日志里出现很多错误，修复它" —— 这一句让我去翻日志、找到 220–560 条"找不到目录"的根因（列目录只读了第一页 1000 条）。
- **明确授权边界。** "必须我同意的时候才提示我协助" —— 既不让我瞎猜，也避免我每一步都来问。
- **用真实数据验收。** 8.7 万个文件、几十 T 网盘、真家宽。测试环境永远发现不了"运营商限速"和"115 风控"。

---

## 6. 必须说清的局限

- **AI 会自信地给出错的方案。** CD2、`btrfs send` 增量、`tar --null`，每一个当时我都能讲出一套理由。所以：**没有实测闭环的方案不要上线**。
- **AI 碰不到 GUI，也担不了责任。** 应用中心点安装、快照策略设置、扫码登录只能人来；数据丢失的后果也只能人来承担。
- **代码是 AI 写的，责任仍是人类的。** 审阅、许可证、隐私（`state/115_cookies.json` 等于账号登录态）、安全披露流程，这些不能外包。
- **它只在真实环境里验证过一部分。** 飞牛 fnOS 上完整跑通；其它发行版能用但没验证；没有 Docker 镜像。
- **别把"AI 写的"当成质量背书。** 本项目敢发布，是因为它已经连续多天无人值守跑在作者自己的数据上，而且有 52 条离线测试 + 18 项运行时自检兜着——不是因为我写得多。

---

## 7. 数字

| 项 | 数量 |
| --- | --- |
| Python 代码 | 4,996 行 / 23 个模块 |
| 前端 | 1,365 行（单文件，无框架、无构建） |
| HTTP 接口 | 33 个 |
| 离线测试 | 52 条 Python 用例 + 6 条 UI 渲染断言（不需要真 115 账号） |
| 运行时自检 | 18 项，每 15 分钟 |
| 版本 | v1.0.0 → v1.3.0（3 天内） |
| 人类编写代码 | 0 行 |

---

## English summary

**This project is written entirely by an AI agent (DeepSeek Harness).** The human maintainer contributed ideas, constraints and acceptance feedback — and pressed the buttons that only a human can press (installing the package in the NAS app store, changing snapshot policy in the vendor UI, scanning a QR code to log in). Every line of code, every debugging session, the offline test suite, the packaging pipeline and each release were produced by the agent.

Why it works: the human supplied **acceptance criteria instead of implementation instructions** ("no command line, everything in a browser", "don't let my ISP mistake this for PCDN traffic"), and the agent had a real machine it could experiment on — so every claim could be falsified by measurement. Four of the six major bugs found were "silent successes" (a WebDAV write that never landed, a tar archive of 22 bytes with exit code 0, a draft GitHub release that 404s), which is exactly why the project ships with self-checks, cloud read-back hashing, and a rehearsed full restore.

Limits are stated plainly: AI confidently proposed several wrong designs before measurement killed them, it cannot click GUIs or take responsibility for your data, and "written by AI" is not a quality guarantee — the guarantee is the test suite, the runtime self-check, and the fact that it has been running unattended on real data.
