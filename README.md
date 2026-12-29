# NAS → 115 网盘 定时自动备份

> 把 NAS 上指定的目录，按天增量备份到 115 网盘；带 WebUI、自动核对、自动自检修复、一键恢复。全流程不需要命令行。

[![tests](https://github.com/kelvinhedell-afk/nas-115-backup/actions/workflows/tests.yml/badge.svg)](https://github.com/kelvinhedell-afk/nas-115-backup/actions/workflows/tests.yml)
[![license: GPL v3](https://img.shields.io/badge/license-GPLv3-blue.svg)](LICENSE)

**English**: An automated NAS → 115 cloud drive backup system with a web console: incremental upload via the official 115 API, scheduled snapshots with incremental chains, self-check & self-heal, cloud read-back verification, and one-click guided restore.

---

## 一键安装（约 3 分钟）

**方式 1 · 飞牛安装包（不碰命令行）**
[Releases](https://github.com/kelvinhedell-afk/nas-115-backup/releases) 下载最新 `nas2-115-*.fpk`
→ 飞牛桌面 → 应用中心 → 右上角「手动安装」→ 选它。包内自带 Python 与依赖，不联网。

**方式 2 · 一条命令（源码部署，任意 Debian 系）**
```bash
git clone https://github.com/kelvinhedell-afk/nas-115-backup.git
cd nas-115-backup
sudo bash bootstrap.sh      # 装依赖 → 建服务 → 写定时 → 健康检查 → 打印地址和密码
```
重复执行同一条命令就是**升级**（幂等，不覆盖你已有配置）。
只想先看看这台机器行不行：`sudo bash bootstrap.sh --check`（只读）。

**方式 3 · 把仓库丢给你的 AI 智能体**
Claude Code / Codex / Cursor / DSH 之类，把仓库链接给它并说：

> 把这个仓库装到我的飞牛 NAS 上，按 AGENTS.md 走。装完把访问地址、账号密码告诉我，并跑完它的验收清单。

仓库根目录的 **[AGENTS.md](AGENTS.md)** 就是给 AI 的操作手册：环境检查 → 安装 → 配置 API →
5 条验收标准 → 常见失败对照表（含本机 DNS 被劫持、115 风控 405、端口被占、没有 Python 3.12 等）。
它的「已知坑」全部来自这个项目的真实故障，不是泛泛而谈。

装完打开 `http://<NAS-IP>:8899`（账号 `admin`，密码脚本会打印），**只剩两件事要人做**：
① 「备份」页扫码登录 115；② 选要备份哪些目录。之后每天 01:10 自动跑。

---

## 这个项目是 AI 写的（人只给思路）

**全部代码、调试、测试、打包、发版，由 AI（[DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness)）完成；人类作者没有写过一行代码。**

| 人类做了 | AI 做了 |
| --- | --- |
| 提需求与约束：「几十 T 的 115，定时备份 NAS 目录，越简单越好」「我不喜欢敲命令行」「别让运营商以为我在跑 PCDN」 | 选型、架构、全部编码、调试、离线测试、.fpk 打包、CI、GitHub 发布 |
| 否决方向：「CD2 那套不要了」「恢复我要方案 A」 | 每天 18 项自检自愈，盯着自己跑 |
| 只有人能做的：应用中心点安装、改飞牛快照策略、手机扫 115 二维码 | 写文档（含这一节） |
| 验收：「装好了」「页面正常」「日志里出现很多错误，修复它」 | 定位 → 修 → 重新发版 |

不是"AI 帮忙补了几段代码"，而是从零到每天无人值守运行的**全过程**：

| 项 | 数量 |
| --- | --- |
| Python 代码 | 10,159 行 / 25 个模块 |
| 前端 | 1,688 行（单文件，无框架、无构建） |
| HTTP 接口 | 36 个 |
| 离线测试 | 111 条 Python 用例 + 23 条 UI 断言（不需要真 115 账号） |
| 人类编写代码 | **0 行** |

里面也如实写了 AI 翻过的车：CD2「上传成功」其实是幻觉、22 字节的空归档、备份把自己备份成 88 GB、大文件必断在 64 MB、用子串判进程导致误杀……以及为什么最后能跑通。
→ **[docs/AI-DEVELOPED.md](docs/AI-DEVELOPED.md)：这个项目是怎么写出来的**

---

## v1.4.6 更新

- **修复分片上传调用方式**：`p115client` 的 `P115MultipartUpload` 内部用关键字 `url=` 调用 p115oss 的 positional-only 参数，网页版上传初始化后会报 `oss_multipart_upload_part_iter() missing 1 required positional argument: 'url_or_key'`。现已直接使用 p115oss 分片原语（初始化/列已有分片/续传分片/完成分片），并按位置传 key；断点续传会先刷新 upload_resume，再只补传剩余分片。

## v1.4.5 更新

- **修复快照镜像大包上传失败**：115 网页版 Cookie 接口的 `upload_file_init` 返回的是 OSS `object` 而不是 OpenAPI 的 `url`，此前导致增量/全量镜像在上传阶段报 `KeyError: 'url'`（2026-12-30 03:30 增量即因此失败）。现按网页版返回的 `object` 直接做 115 原生分片上传，断点续传、秒传与上传后尺寸+SHA1 复核均补了离线回归测试。
- **镜像续传真正复用已打好包**：失败后点「续传上次」会复用本地增量产物与分片断点，只补传未完成的分片，并继续走完整链路更新，不会跳过清单/删除清单或污染增量链。

## v1.4.4 更新

- **系统配置备份改读飞牛每日自动导出包**：飞牛 `sysrestore.service` 每天 00:00 自动把当前系统配置导出到 `/vol1/_sysbackup/sys/restore.bin`（并写 `meta.json`）；系统备份现在优先上传这两份，不再误用 2026-09 的旧手工导出包（此前因此误报「116 天未更新」）。旧版 `.cache.trim-sysrestore/export` 只在每日导出缺失时兜底。
- **提示文案纠正**：飞牛系统设置里没有手动「重新导出」入口，告警改为提示检查飞牛系统备份服务。

## v1.4.3 更新

- **升级后自检定时不再丢失**：应用中心升级会先执行旧版的卸载清理，把 `/etc/cron.d/nas2-115-self` 一并删掉；新版启动时会自动补回，自检恢复每 15 分钟运行。
- **卸载清理补全**：卸载时一并移除周日系统备份定时（`nas2-115-sys`），不留残留任务。

## v1.4.2 更新

- **115 同名重复文件自动清理**：上传成功后把旧同名文件移入 115 回收站（保留最新一份）；同步/核对遇到远端同名多条时逐条比对，任一条与本地一致即算匹配，不再反复重传、核对也不再永远报不一致。
- **文件浏览更安全**：WebUI 的目录选择器只允许浏览存储卷（`/vol1` 等、`/mnt`、`/media`），不再能列 `/etc` 等系统目录。
- **核对进度不丢**：核对过程中每 60 秒把已算出的 SHA1 缓存落盘，进程被中断也不用重读几百 GB。
- **续传记录保留**：分片上传中途失败时不再删除断点记录，下一晚可以接着已上传的分片继续传。
- **文档补齐**：安装与验收说明更新为四条定时（含周日 04:30 系统备份）。

## v1.4.1 更新

- **核对进度**：核对阶段现在实时显示当前目录与阶段名，不再停在「准备中」。
- **哈希缓存共享**：同步与核对共用同一份 SHA1 缓存（`local_hashes.json`），首轮核对后不再对几百 GB 重复读盘；核对结束时同时写回两份缓存。
- **同步不再等核对**：同步结束后自动拉起核对/系统备份后立即退出并释放锁，界面不会再误报「同步仍在运行」。
- **进程检测测试**：测试改为使用隔离的 proc 根目录，不再受宿主机正在运行的真实任务影响。

## v1.4.0 更新（全项目压力测试与修复）

- **界面**：修复「首页是概览、左侧菜单概览却排第二」——菜单顺序、高亮、页面标题与 URL hash 完全一致，刷新和前进/后退不再跳页；全站动态文本做 HTML 转义（文件名/日志/告警里的特殊字符不会再破坏页面或注入脚本）；清掉硬编码的假计划时间、假「已推送」状态。
- **同步与核对**：分页四重保护；405/429 风控快速失败并进入冷却；同尺寸改内容的文件按 SHA1 重传；115 返回文件 SHA1 时按内容比对，否则按大小；核对不再复用过期快照，缺失/不一致明细截断会明确标注、不再给出错误结论；坏清单直接拒绝比对，避免误报大批文件被删。
- **快照镜像**：大包上传支持跨晚断点续传（115 分片），本地已打好的包可复用不重打；增量包与清单的排除规则一一对应；清理规则无条件保护当前基线/增量链。
- **恢复**：路径穿越防护、类型/权限/软链校验、只叠加同卷且晚于基线的增量；恢复演练临时目录不再落到系统盘公共目录。
- **告警与运维**：PushPlus 限流调度修复（突发不再被平台静默丢弃）；补齐系统备份周定时（周日 04:30）；四条 cron 缺失/漂移由自检自动补齐；备份进程检测统一按脚本名精确匹配。
- **安全**：Web 空密码拒绝访问；保存配置纯 Python 解析不再 `bash source`（防命令注入）；恢复的 apply 模式需显式确认；敏感接口限制请求体大小与跨站来源。

---

## 为什么不用 CloudDrive2 / rclone

| 方案 | 问题 |
| --- | --- |
| CloudDrive2 WebDAV 写入 | 返回成功，但文件只进 CD2 自己的缓存，115 侧永远查不到（实测反复确认） |
| rclone + 115 驱动 | 依赖 115 开放平台，需要开发者资质、ClientID 审核，个人用户拿不到 |
| **本项目** | 走 115 **网页版** Cookie + [p115client](https://github.com/ChenyangGao/web-mount-p115)，直传官方接口，个人账号即可用 |

## 功能

- **增量同步**：按「大小 + 秒传」判断，已存在的文件直接跳过，每天只传变化量
- **WebUI 全操作**：源目录、115 目标目录、账号密码、定时、登录 115（支持扫码）、日志，全部网页里点
- **上传闸门（防运营商误判 PCDN）**：只在上传窗口内传、限速、占空比（传 45 分钟歇 15 分钟）、每日上限、断网等待
- **手动同步不等窗口**：网页点「立即同步」立刻开传（忽略时间窗、每日配额、占空比，只保留限速）；定时任务仍按策略
- **分级日志 + 微信告警（PushPlus）**：debug/info/notice/warn/error/critical 六级，异常按紧急程度推到微信；同一类告警 30 分钟内只推一次，每天有上限，见 [docs/ALERTS.md](docs/ALERTS.md)
- **定时快照镜像**：把系统/数据卷打成 tar.zst（可增量链）备份到 115，支持按时间点回滚
- **自动核对**：同步后比对本地与云端，列出待传/不一致/失败明细
- **一键重传**：把云端不一致的文件删掉重传（同名不覆盖的问题已在内部处理）
- **自检自愈（每 15 分钟）**：18 项检查——进程、端口、定时任务、Cookie、风控冷却、备份新鲜度、磁盘余量、残留锁……能自动修的自动修
- **活动流**：界面上实时看到「现在在做什么」，不需要去看日志文件
- **云端回读校验**：定期读回云端归档的头尾各 1MB 做 sha256 比对，确认文件没坏（不下载整包）
- **一键恢复**：从 115 自动下载最新归档 → 解包 → 校正权限/归属 → 全量比对，可选链式还原（基线 + 增量 + 删除清单）

## 架构

```
cron 01:10  sync_direct.py ──► 115 /备份/<目录>      （增量上传）
                          ├─► compare.py            （核对，产出差异清单）
                          └─► backup_system.py      （系统配置归档；周日再跑云端回读）

cron 03:30  snapshot_image.py --incremental
            └─► 清单比对 → 只打变化 → tar.zst → 上传 → 登记增量链

cron */15   selfcheck.py    ──► 18 项自检 + 自愈 + 写活动流

浏览器 ──► app.py (8899) ──► 读 state/*.json / 起子进程 / 实时进度
```

## 环境要求

- **Linux**（在飞牛 fnOS / Debian 12 上验证；其它发行版一般可用）
- **root 运行**：普通用户读不了飞牛的 `/vol1/<uid>` 数据卷（挂载带 `trimacl`）
- **Python ≥ 3.12**（p115client 的要求；用下面的飞牛安装包时不需要自己装）
- 一个 115 账号（网页版即可，不需要开放平台资质）

## 飞牛（fnOS）一键安装包

不想碰命令行就用这个：安装包自带 Python 3.12 与全部依赖，装完点桌面图标即用。

1. 到 [Releases](https://github.com/kelvinhedell-afk/nas-115-backup/releases) 下载 `nas2-115-1.4.6.fpk`
2. 飞牛桌面 → **应用中心** → 右上角「**手动安装**」→ 选择这个 .fpk → 安装
3. 装完桌面出现「**115 自动备份**」图标，点进去用 `admin` 登录
4. **初始密码**：安装日志里会打印；也可以在 SSH 里看
   `sudo cat /vol1/@appdata/nas2-115/data/initial-password.txt`
5. 登录后到「设置 → 账号与密码」改成自己的密码

数据都在 `/vol1/@appdata/nas2-115/data/`（`config.env`、`web.conf`、`state/`、`logs/`）：
升级不丢、卸载也保留。

**从源码部署 / 1.1.x 升级**：装新版时会自动找旧目录（`project.path` 指向的位置），把
`config.env`、`web.conf`、`state/`、`logs/` 迁进上面的 data 目录，并把旧路径记在
`data/legacy.path`。其中体积大的目录（如 `state/snapshots` 的历史归档，常见几十 GB）
**不复制**，只在新位置建软链接指回原目录——所以旧目录请保留，删掉它那些归档就没了。
迁移完会自动把服务拉起来（幂等，已在运行就跳过）。

> 安装包用开发者证书签名需要飞牛开发者资质，这里发布的是**未签名包**（`fnpack --nosign`）。
> 如果你的系统拒绝手动安装，请改用下面的源码方式，或到飞牛社区申请开发者证书后自行 `bash packaging/build-fpk.sh` 重打包。

## 手动部署（不想用脚本）

```bash
git clone https://github.com/kelvinhedell-afk/nas-115-backup.git /opt/nas2-115
cd /opt/nas2-115
python3.12 -m venv .venv && ./.venv/bin/pip install -r requirements.txt
cp config.example.env config.env && $EDITOR config.env      # 至少改 SOURCE_DIRS
sudo bash bootstrap.sh                                     # 建服务、写定时、健康检查
```

`bootstrap.sh` 已覆盖旧文档里的 `install-web.sh` 全部步骤（那个文件名现在只是转发）。
逐步手搓也行，见 [docs/INSTALL.md](docs/INSTALL.md)。


## 配置说明（config.env）

| 键 | 说明 | 示例 |
| --- | --- | --- |
| `SOURCE_DIRS` | 要备份的本地目录，每行一个 | `/mnt/nas/Photos` |
| `EXCLUDES` | 排除的目录名/文件名模式，空格分隔 | `@eaDir .thumbnails` |
| `DELETE_EXTRA` | 云端多余文件是否删除（1=镜像删除） | `0` |
| `UPLOAD_WINDOW` | 允许上传的时间窗，空=全天 | `01:00-06:00` |
| `UPLOAD_RATE` | 限速（rclone 风格写法） | `10M` |
| `DUTY_ON` / `DUTY_OFF` | 占空比：传 N 秒 / 停 M 秒（0 关闭） | `45` / `15` |
| `DAILY_MAX_GB` | 每日上传上限（GB，0=不限） | `400` |
| `UPLINK_MBPS` | 家宽上行带宽，仅用于页面显示占用率 | `150` |
| `REBOOT_WINDOW` | 路由器每日重启时段，期间暂停上传 | `03:30-03:35` |
| `COMPARE_AFTER` | 同步后自动核对（1=开） | `1` |

115 的 Cookie 保存在 `state/115_cookies.json`（权限 600），不写进配置。

## 目录结构

```
app.py               WebUI 后端（标准库 http.server）
ui.html              单页前端（无框架，无构建步骤）
sync_direct.py       主同步：直连 115 官方接口上传
compare.py           本地 ↔ 云端核对
repair.py            一键重传不一致文件
snapshot_image.py    快照镜像打包上传（--incremental 走增量链）
snapshot_incr.py     增量引擎（清单比对 / 差异打包 / 删除清单）
restore.py           恢复（从 115 下载 / 链式还原 / 权限校正 / 全量比对）
backup_system.py     系统配置归档 + 周日云端回读
verify_image.py      云端头尾回读校验
selfcheck.py         18 项自检 + 自愈
activity.py          统一活动流
governor.py          上传闸门（窗口/限速/占空/日上限）
doh.py               DoH 解析补丁（应对 DNS 劫持）
fnos-app/            飞牛应用骨架（manifest / cmd / 桌面入口）
packaging/build-fpk.sh  打自包含 .fpk（内置 Python 3.12 + 依赖）
tests/               离线测试（含 115 接口假服务器）
state/               运行时状态（不进版本库）
logs/                运行日志（不进版本库）
```

## 已知限制

1. **115 有 IP 级风控**：偶发 `HTTP 405`。已内置 0.35 秒请求间隔与 2 小时冷却，但触发后当天基本别想再传。
2. **增量对「≥4MB 且大小不变」的文件不敏感**（只看大小省时间），原地改且大小不变的大文件可能漏，靠每周全量兜底。
3. **首次基线很慢**：几 TB 数据在限速 + 时间窗下需要好几个晚上，目前版本不支持跨夜断点续传（重启会重新扫描）。
4. **只在飞牛 fnOS 上完整验证过**：其它系统能用，但快照镜像部分依赖 fnOS 的 `/vol1/@snapshot` 与 `@appconf`，非飞牛环境会跳过。
5. **没有 Docker 镜像**（要 root + 直接读宿主卷，容器化意义不大）；欢迎 PR。

## 安全提示

- WebUI 默认 **HTTP + Basic 认证**，请**只在内网使用**；要外网访问请套反代加 HTTPS/TLS。
- `state/115_cookies.json` 等价于 115 账号的登录态，泄露即等于账号被登录；不要提交、不要分享。
- 备份归档里有你的私有数据，**115 分享链接请谨慎**。
- 发现安全问题请按 [SECURITY.md](SECURITY.md) 私下告知，不要开公开 issue。

## 参与贡献

欢迎 issue / PR。先读 [CONTRIBUTING.md](CONTRIBUTING.md)（含离线测试怎么跑，不需要真 115 账号）。

## 真实部署

本项目不是玩具，是作者自己每天在跑的：

| 项 | 实际情况 |
| --- | --- |
| 系统 | 飞牛 fnOS（Debian 12），root 运行，WebUI 走飞牛网关 + 内网访问 |
| 备份源 | 5 个目录（Photos / 手机备份 / 电脑备份 / 微信备份 等），约 8.7 万个文件 |
| 主同步 | 每天 01:10，通常 2 分钟内跑完（绝大多数文件跳过） |
| 上传策略 | 窗口 01:00–06:00，限速 10 MB/s，占空比 45/15 秒，日上限 400 GB，家宽上行 150 Mbps |
| 快照镜像 | 系统卷基线 69.5 GB + 每天增量约 400 MB（只传变化，约为全量的 0.6%） |
| 核对 | 每天同步后自动比对，最近一次 5/5 目录完全一致、失败 0 |
| 自检 | 每 15 分钟 18 项，常态全绿，能自己修定时任务漂移、残留锁、进程假死 |
| 恢复演练 | 实测 1,705,968 个文件 / 101 GB，解包 + 权限校正（986 处修正、0 处不一致）+ 全量比对 0 差异 |

> 为什么限速：家宽长时间满速上行容易被运营商误判成 PCDN 而限速/封端口，这是踩过坑之后加的闸门。

## 截图

（运行中心 / 备份 / 系统备份 / 恢复 四屏）

| 运行中心 | 备份 |
| --- | --- |
| ![运行中心](docs/screenshots/01-dashboard.png) | ![备份](docs/screenshots/02-backup.png) |
| **系统备份** | **恢复** |
| ![系统备份](docs/screenshots/03-system.png) | ![恢复](docs/screenshots/04-restore.png) |

> 截图取自作者真实运行环境（部署规模见上表）；涉及具体文件名的列表已替换为占位文字，目录结构与统计数字保留原样。

## 许可

[GPL-3.0](LICENSE)

选 GPL-3.0 的原因：这个项目会接触到你的账号凭据和全部私人文件，作者希望**任何人对它的修改也必须开源回馈**，而不是被包一层闭源壳子拿去卖。

## 致谢

- [p115client](https://github.com/ChenyangGao/web-mount-p115)（MIT）——115 接口封装，本项目的基础
- [fnpack](https://www.fnnas.com/)——飞牛应用打包工具
