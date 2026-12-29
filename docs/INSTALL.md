# 安装与首次配置

> 两条路：**A 安装包**（点几下，不用命令行）和 **B 一条命令**（源码部署）。
> 两条路装完都是同一个 WebUI，配置方式完全一样。
> 全程 3–5 分钟；唯一必须人做的是「手机扫 115 二维码」。

---

## 先做一次环境体检（可选，只读）

```bash
git clone https://github.com/kelvinhedell-afk/nas-115-backup.git
cd nas-115-backup
sudo bash bootstrap.sh --check
```

输出 12 行，每行是 ✓ / ! / ✗。退出码 0 = 可以装。**这步不写任何文件。**

---

## 方式 A：飞牛安装包（推荐给不想碰命令行的人）

1. 打开 <https://github.com/kelvinhedell-afk/nas-115-backup/releases>，下载最新
   `nas2-115-x.y.z.fpk`（约 55 MB）。
2. 飞牛桌面 → **应用中心** → 右上角 **手动安装** → 选这个 .fpk → 安装（约 1 分钟）。
3. 桌面出现 **「115 自动备份」** 图标，点开；账号 `admin`。
4. 初始密码：

   ```bash
   sudo cat /vol1/@appdata/nas2-115/data/initial-password.txt
   ```

   登录后到「设置 → 账号与密码」改成自己的。

包内自带 Python 3.12 和依赖，**不联网**。结构：

| 路径 | 内容 |
| --- | --- |
| `/var/apps/nas2-115/target/app` | 程序 + WebUI |
| `/var/apps/nas2-115/target/runtime` | 内置 Python 3.12 |
| `/var/apps/nas2-115/target/pylib` | p115client 等依赖 |
| `/vol1/@appdata/nas2-115/data` | 配置 / 状态 / 日志（升级、卸载都保留） |

> 发布的是 `fnpack --nosign` 未签名包（签名要飞牛开发者证书）。
> 系统拒绝安装时走方式 B，或自己 `bash packaging/build-fpk.sh` 重打包。

### 从源码部署升级到安装包

直接在应用中心「手动安装」装新版即可，**不用先卸载**（同 appname 覆盖 = 升级）。
安装脚本会自动把 `config.env`、`web.conf`、`state/`、`logs/` 迁到
`/vol1/@appdata/nas2-115/data`；几十 GB 的历史归档**只建软链接不复制**，所以**旧目录别删**。

---

## 方式 B：一条命令（源码部署）

前提：Debian 12 系（飞牛就是）、Python ≥ 3.12、root。

```bash
git clone https://github.com/kelvinhedell-afk/nas-115-backup.git
cd nas-115-backup
sudo bash bootstrap.sh
```

它按顺序做（每一步都有输出，失败退出码非 0）：

1. 定位/复制程序目录（`--dir` 可指定）
2. 找 `python3.13` / `python3.12`，断言 ≥ 3.12
3. 建 `.venv`、装 `requirements.txt`
4. 缺 `config.env` 就从示例复制；缺 `web.conf` 就生成随机密码并写 `initial-password.txt`（600）
5. 端口若被别的服务占用 → **报错退出，不 kill 别人**（换 `--port 8900`）
6. 建 systemd 服务并启动，**轮询 `/api/health` 直到真的通**
7. 写四条定时（主同步 / 增量镜像 / 每 15 分钟自检 / 系统备份周日 04:30）
8. 跑一遍体检，打印地址 / 账号 / 密码

常用参数：

| 参数 | 作用 |
| --- | --- |
| `--check` | 只体检，不改系统（可加 `--json` 给脚本/AI 用） |
| `--port 8900` | 换端口（默认 8899） |
| `--dir /opt/nas2-115` | 装到指定目录 |
| `--no-start` | 只准备文件与依赖，不建服务 |
| `--uninstall` | 停服务、删 systemd 单元，**保留配置和状态** |

**重复跑同一条命令就是升级**：幂等，不会覆盖已有密码，也不会重复建服务。

---

## 装完后的两件事（在网页里点）

打开 `http://<NAS-IP>:8899`，用 `admin` + 刚拿到的密码登录。

### ① 登录 115

「备份」页 → 「115 登录」→ **扫码登录**（手机 115 App 扫屏幕上的码）。
已有 Cookie 也可以直接粘贴。

### ② 选目录 + 跑第一次

1. 「备份」页选**源目录**（可多选，比如 `/vol1/1000/Photos`）
2. 填 115 上的**目标目录**（默认 `NAS备份`）
3. 「运行中心」→ **立即同步**，看百分比 / 速度 / 当前文件
4. 「设置」页确认定时（默认每天 **01:10**）与上传窗口

第一次会扫全量目录建索引，**几十万文件时几分钟到几十分钟都正常**，
只要「当前文件」还在变就不是卡死。

---

## 验收（建议逐条过一遍）

| # | 检查 | 怎么做 | 期望 |
| - | --- | --- | --- |
| 1 | 服务在跑 | `sudo bash bootstrap.sh --check` | 端口 ✓、已安装 ✓ |
| 2 | 定时已写 | `ls /etc/cron.d/nas2-115*` | 4 个文件，指向本次安装目录 |
| 3 | 能备份 | 「立即同步」后看进度 | 百分比上升、失败 0 |
| 4 | 自检全绿 | 「运行中心 → 立即自检」 | 18 项，异常 0 |
| 5 | 云端有货 | 115 网页看 `NAS备份/<目录>` | 文件数 > 0 |

更全的机器侧验收清单在 [AGENTS.md](../AGENTS.md) §3。

---

## 常见问题

**Q：提示没有 Python 3.12？**
用方式 A 的安装包（自带运行时）。或 `uv python install 3.12` / `pyenv install 3.12` 后再跑 `bootstrap.sh`。

**Q：pip 装不上（没网 / 源不通）？**
同样改用安装包；包里依赖是预置的。

**Q：端口 8899 被占用？**
`sudo bash bootstrap.sh --port 8900`。脚本只会报错，不会去杀别人的进程。

**Q：网页登录不上 / 忘了密码？**
`sudo cat <安装目录>/initial-password.txt`；或看 `web.conf`（600）。
应用中心安装的在 `/vol1/@appdata/nas2-115/data/` 下。

**Q：同步立刻失败，提到 405 / 风控？**
115 对 IP 级限流。程序会写 `state/blocked_until` 自动冷却 2 小时，界面顶部有横幅；
急的话点「清除冷却」（`POST /api/unblock`）。

**Q：定时任务不执行？**
「运行中心 → 立即自检」，C2 会按当前安装目录重建 cron。也可 `sudo <python> selfcheck.py`。

**Q：想彻底卸载？**
`sudo bash bootstrap.sh --uninstall` 停服务并删单元（数据保留）；
应用中心安装的用应用中心的卸载（同样保留 `data`，想清干净再 `rm -rf /vol1/@appdata/nas2-115`）。

---

## 给 AI 智能体

不要按本文件一步步操作，直接读 [AGENTS.md](../AGENTS.md)：它有机器可读的体检
（`--check --json`）、一条命令安装、配置用 API（不是点界面）、5 条验收和常见失败对照表。

---

## 开发者：自己打包

```bash
bash packaging/build-fpk.sh          # 产物在 build/fpk/nas2-115-<version>.fpk
```
需要 `fnpack`（脚本会自动下载）。没有开发者证书时自动 `--nosign`。
