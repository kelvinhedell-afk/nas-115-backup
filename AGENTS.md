# AGENTS.md — 给 AI 智能体的操作说明

> 你是被用户丢了这个仓库链接的 AI agent（Claude Code / Codex / Cursor / DSH …）。
> 这个文件是给你的入口：**读它 → 跑一条命令 → 按检查清单验收**。
> 目标设备：飞牛 fnOS（Debian 12 内核）NAS，x86_64 / aarch64 均可。

---

## 0. 先花 30 秒确认这条路走得通（只读，不改系统）

```bash
curl -fsSL https://raw.githubusercontent.com/kelvinhedell-afk/nas-115-backup/main/bootstrap.sh -o bootstrap.sh
sudo bash bootstrap.sh --check          # 人类可读表格
sudo bash bootstrap.sh --check --json   # 机器可读，给你自己判断
```

- 退出码 **0** = 没有阻塞项，可以装；**1** = 有 fail（看表格里的 → 提示）。
- 用户已经 git clone 过的话，直接 cd 进仓库跑，不用 curl。
- 这步只做检查：不写文件、不改服务，可以放心执行。

「--check」会查 12 项：飞牛系统、root 身份、Python ≥3.12、systemd、端口、是否已装、
四条定时、磁盘余量、备份配置、115 登录态、WebUI 健康、115 域名是否被劫持。

---

## 1. 安装：一条命令（幂等，重复跑 = 升级）

```bash
sudo bash bootstrap.sh
```

它按顺序做：复制/定位程序目录 → 找 Python 3.12 → 建 `.venv` 并装依赖 →
生成 `config.env` / `web.conf`（随机密码）→ 建 systemd 服务并启动 →
**轮询 `/api/health` 直到真的通** → 写四条 cron（主同步 / 增量镜像 / 每 15 分钟自检 / 系统备份周日 04:30）→
跑一遍体检，最后打印 **地址 / 账号 / 密码**。

- 幂等：中途失败，原样重跑即可；不会重复建服务、不会覆盖已有密码。
- 端口被别的服务占用时**直接报错退出，不会 kill 别人进程**；换端口：`--port 8900`。
- 其它参数：`--dir /path` 装到指定目录；`--no-start` 只准备不启动；`--uninstall` 停服务（保留数据）。
- 脚本内部没有交互提问，可以无人值守跑。

---

## 2. 配置：只有一件事必须由人做

**115 登录**：要么手机扫码（只有人能扫），要么粘贴浏览器 Cookie。
除此之外全部可以 API 完成。

```bash
A="-u admin:PASS"                       # PASS 见安装输出 / web.conf / initial-password.txt
H=http://127.0.0.1:8899

curl $A $H/api/state                    # 读全部状态 + 当前配置（先看这个）
curl $A -X POST -d '{"SOURCE_DIRS":"/vol1/1000/Photos\n/vol1/1000/Documents"}' $H/api/config
curl $A -X POST -d '{"enabled":true,"hour":1,"minute":10}' $H/api/cron
curl $A -X POST -d '{}' $H/api/run      # 立刻跑一轮（手动：忽略时间窗/配额/占空比，只保留限速）
curl $A -X POST -d '{"manual":false}' $H/api/run   # 按定时任务的规则跑（会被窗口拦）
curl $A $H/api/progress                 # 实时进度：pct / speed / current / errors
curl $A $H/api/health                   # 健康（200 才代表真起来了）
curl $A $H/api/selfcheck                # 18 项自检结果 + 自动修复记录
curl $A $H/api/activity?n=20            # 最近活动中文描述
curl $A "$H/api/log?f=compare.log"      # 指定日志；不带 f 返回可选文件列表
curl $A "$H/api/alerts?n=20"             # 最近告警（等级、是否已推送、未推原因）
```

- 告警推送（PushPlus）——异常自动推微信，等级与处置见 [docs/ALERTS.md](docs/ALERTS.md)：
  `POST /api/notify/save` 保存 token/阈值/日上限/去重窗口，`POST /api/notify/test` 立刻发一条测试。
  token 只有用户能拿到（微信扫码登录 pushplus.plus 后「一对一推送」复制），**不要替用户注册或逆向登录**。
- 认证是 **HTTP Basic**（`admin` + 密码）。
- 扫码头：`POST /api/qr/start` → 界面显示二维码 → 人扫 → `POST /api/qr/stop`。
- 已有 Cookie 的话：`POST /api/cookie` 传 115 的 Cookie JSON，可跳过扫码。
- 存盘位置：配置文件 `config.env`，WebUI 账号 `web.conf`（600 权限），状态 `state/`，日志 `logs/`。

---

## 3. 验收：不要只看"装完了"，逐条核

| # | 检查 | 命令 | 期望 |
| - | --- | --- | --- |
| 1 | 服务真的在跑 | `curl -s -o /dev/null -w "%{http_code}" $A $H/api/health` | `200` |
| 2 | 定时真的写了 | `ls /etc/cron.d/nas2-115*` | 4 个文件，内容包含**本次安装目录** |
| 3 | 首轮同步能跑 | `POST /api/run` 后连续 `GET /api/progress` | `pct` 单调上升，`errors` 不增长 |
| 4 | 自检全绿 | `POST /api/selfcheck/run`，等 30 秒，`GET /api/selfcheck` | `ok=true`，`fail=0` |
| 5 | 云端真落地 | `GET /api/state` 的最近一次运行统计，或 115 网页看 `NAS备份/<目录>` | 文件数 > 0 |

第 3 步注意：第一次会扫全量目录建索引，几十万文件时几分钟到几十分钟都正常，
`/api/progress` 里的 `current` 会一直变；**不要因为慢就判定卡死**。

---

## 4. 常见失败（本项目真实踩过的，按此顺序查）

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| 体检「运行身份」fail | 没用 sudo | 必须以 root 跑：`/vol1/1000` 是 `d---------` 且 btrfs 挂载带 `trimacl`，普通账号读不了 |
| 「端口已被其它程序占用」 | 8899 是别的服务 | 换端口 `--port 8900` 重跑；**不要** kill 那个进程 |
| pip 装不上依赖 | 没网 / pip 源不通 | 改用安装包路线（§5） |
| 同步立刻退出、写 `state/blocked_until` | 115 返回 405（IP 级风控） | 等 2 小时自动解；急的话 `POST /api/unblock` |
| 上传说成功但 115 里查不到 | 用了 CloudDrive2 WebDAV（幻影缓存，已证伪） | 只能走本项目的直传 API |
| 域名解析到 `198.18.x` | 本机 DNS 被劫持 | `doh.py` 已自动绕过，不要手改 `/etc/hosts` |
| 点了「立即同步」没动静 | 旧版把手动任务也按时间窗拦了 | 1.3.2+ 手动任务忽略窗口/配额/占空比；看 `/api/progress` 的 `msg` |
| 微信收不到告警 | token 没填 / 等级高于阈值 / 触发去重 | `/api/alerts` 看每条 `why`；`/api/notify/test` 验通道 |
| 定时任务不执行 | cron 指向旧目录 / 缺失 | `POST /api/selfcheck/run`，C2 会按当前目录重建 |
| 网页登录不上 | 密码在 `web.conf`（600） | `sudo cat <dir>/initial-password.txt`；改密码走「设置 → 账号与密码」 |
| 本地镜像里选不到电脑目录 | 网页在 NAS 上运行，不能直接读电脑磁盘 | 先在「恢复 → 本地电脑快照镜像」连接电脑 SMB 共享（填电脑地址/共享名/账号密码），再「浏览备份目录」；共享挂载在 `/mnt/nas2-115-pc/` 下 |

---

## 5. 没有 Python 3.12 / 装不上依赖 → 用安装包

到 <https://github.com/kelvinhedell-afk/nas-115-backup/releases> 下载最新 `nas2-115-*.fpk`，
让用户在飞牛桌面 → 应用中心 → 右上角「手动安装」选它。包内自带 Python 3.12 与依赖，**不联网**。

装完：`http://<NAS>:8899`，密码 `sudo cat /vol1/@appdata/nas2-115/data/initial-password.txt`。
覆盖安装同 appname 的旧版即升级，**不需要先卸载**。

---

## 6. 不要做的事

- ❌ 不要 kill 占用端口的其它进程（脚本只报错不杀）。
- ❌ 不要删 `/vol1/@appshare/...` 旧目录：安装包安装时 `state/snapshots` 是指向它的软链接。
- ❌ 不要用 `systemctl` 管理**应用中心安装**的实例（由应用中心托管；要重启用网页或 `POST /api/restart`）。
- ❌ 不要改飞牛快照策略（用户已设：每天 07:00、保留 7 份）。
- ❌ 不要在用户未确认时删除云端文件：`repair.py` 会删远端同名文件再重传，只能由用户点「重传不一致」触发。
- ❌ 不要把 115 Cookie 写进任何会提交到 git 的文件（`state/` 已在 `.gitignore`）。

---

## 7. 目录地图（判断东西在哪）

```
<安装目录或 /var/apps/nas2-115/target/app>
├── app.py            WebUI 后端（HTTP :8899，49 个接口）
├── ui.html           单页前端（无构建、无外部 CDN）
├── sync_direct.py    主同步：直接调 115 网页版接口上传
├── compare.py        核对本地 vs 云端
├── snapshot_image.py 卷镜像打包/上传（--incremental 走增量链，--local 备份到本地电脑 SMB 共享）
├── snapshot_incr.py  清单比对与增量打包
├── backup_system.py  系统配置备份（周任务 + 云端回读）
├── selfcheck.py      18 项自检 + 自愈（cron 每 15 分钟）
├── logkit.py         分级日志（每行带 [信息]/[警告]/[错误] 标签）
├── notifier.py       告警去重 / 每日上限 / PushPlus 推送（activity.emit 是总入口）
├── governor.py       上传闸门（窗口/限速/占空比/日上限）
├── restore.py        恢复（基线 + 增量链 + 删除清单）
├── doctor.py         环境体检（§0 就是它）
├── bootstrap.sh      安装 / 升级 / 卸载
├── config.env        备份配置（源目录、目标目录、上传参数）
├── web.conf          WebUI 端口与账号（600）
├── state/            运行状态、Cookie、索引、活动流
└── logs/             每天一个 sync-YYYYMMDD.log
```

---

## 8. 一句话总结给用户

> 装好了：打开 `http://<NAS IP>:8899`，账号 `admin`，密码是安装最后打印的那串。
> 第一件事在「备份」页扫码登录 115，选好要备份的目录保存，
> 然后「运行中心」点「立即同步」。之后每天 01:10 自动跑，你什么都不用管。
