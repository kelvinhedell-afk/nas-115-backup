# 安装与首次配置

> 目标读者：会用 SSH，但不熟悉本项目的朋友。全程约 20 分钟。
> 只想点几下就用：直接看下面「方式 A」。

## 方式 A：装飞牛安装包（不用命令行）

1. 下载：<https://github.com/kelvinhedell-afk/nas-115-backup/releases> → `nas2-115-1.2.2.fpk`
2. 飞牛桌面 → 应用中心 → 右上角「手动安装」→ 选这个 .fpk → 安装（约 1 分钟解包 177MB）
3. 桌面出现「115 自动备份」→ 点开 → 账号 `admin`
4. 初始密码：
   ```bash
   sudo cat /vol1/@appdata/nas2-115/data/initial-password.txt
   ```
   登录后到「设置 → 账号与密码」改掉。
5. 后面的配置（115 登录、目录、定时）与方式 B 第 3 步之后完全一样。

安装包结构（都在这一个包里，不联网装依赖）：

| 路径 | 内容 |
| --- | --- |
| `<app>/target/app` | 程序代码 + WebUI |
| `<app>/target/runtime` | 内置 Python 3.12 |
| `<app>/target/pylib` | p115client 等依赖 |
| `/vol1/@appdata/nas2-115/data` | 配置、状态、日志（升级/卸载都保留） |

> 包是 `fnpack --nosign` 未签名版：签名需要飞牛开发者证书。若系统拒绝安装，走方式 B，
> 或自己 `bash packaging/build-fpk.sh` 重打包。

### 从源码部署升级到安装包

直接用应用中心的「手动安装」装新版即可，**不用先卸载**（同一个 appname 覆盖安装 = 升级）。
安装时脚本会自动：

- 从旧目录（`project.path` 指向处，或 `data/legacy.path`，或限定范围搜索带
  `SOURCE_DIRS` 的 `config.env`）把 `config.env`、`web.conf`、`state/`、`logs/` 迁到
  `/vol1/@appdata/nas2-115/data`；
- 体积大的目录（如 `state/snapshots` 里的历史归档，常见几十 GB）**只建软链接、不复制**，
  所以旧目录**不要删**；
- 迁移完自动启动服务（幂等，已在运行就跳过），桌面图标随即可用。

升级后如果 WebUI 变成「首次安装」样子（登录不上、要重新扫码），说明旧目录没被找到：
填 `/vol1/@appdata/nas2-115/data/legacy.path` 指向旧目录后重启应用即可重新迁移。

## 方式 B：源码部署

## 0. 检查环境

```bash
uname -m                 # x86_64 / aarch64 均可
python3 -V               # 需要 >= 3.12；低于此版本见文末「常见问题」
id -u                    # 后面安装步骤需要 root
```

## 1. 取代码并装依赖

```bash
sudo mkdir -p /opt/nas2-115 && sudo chown "$USER" /opt/nas2-115
git clone https://github.com/kelvinhedell-afk/nas-115-backup.git /opt/nas2-115
cd /opt/nas2-115

python3.12 -m venv .venv
./.venv/bin/pip install -U pip
./.venv/bin/pip install -r requirements.txt
```

> 如果系统 Python 低于 3.12：用 `uv` 或 `pyenv` 装一个 3.12，再用它建 venv；
> p115client 依赖 3.12 的语法，低版本会直接 import 失败。

## 2. 写配置

```bash
cp config.example.env config.env
$EDITOR config.env      # 改 SOURCE_DIRS / TARGET_ROOT
```

最保守的配置（推荐第一次就这么用）：

```ini
UPLOAD_WINDOW="01:00-06:00"   # 半夜传，不打扰白天用网
UPLOAD_RATE="5M"              # 家宽上行 100M 以内建议 5M~10M
DUTY_ON=45
DUTY_OFF=15
DAILY_MAX_GB=200
```

## 3. 启动 WebUI

```bash
sudo bash install-web.sh
```

脚本会：建 `/etc/systemd/system/nas2-115-web.service`、随机生成登录密码写入 `web.conf`（权限 600）、
启动服务并打印访问地址。**密码只打印一次**，忘了就 `sudo cat web.conf`。

## 4. 登录 115

打开 `http://<NAS-IP>:8899`：

1. 「备份」页右上 → **扫码登录**（推荐）。手机 115 App 扫码即可，有效期很长。
2. 或手动粘贴浏览器 Cookie（F12 → Network → 任一 `webapi.115.com` 请求 → Request Headers 的 `Cookie`）。

登录成功后点「测试连接」，能看到账号信息就说明通了。

## 5. 跑第一次同步

「运行中心」→「立即同步」。第一次是全量，会很慢（限速 + 时间窗），进度会实时显示。

如果看到 `HTTP 405`：那是 115 的 IP 级风控，程序会自动进入 2 小时冷却。
**不要反复点**，等冷却结束再试；连续触发可能让 IP 进入更长封禁。

## 6. 定时任务

安装脚本会请求 `/api/cron` 让程序自己写 `/etc/cron.d/nas2-115`：

```
10 1 * * *     主同步（含核对与系统配置归档）
30 3 * * *     快照镜像增量
*/15 * * * *   自检
```

时间在「设置」页改，程序会自己重写 cron 文件（不需要你动 `/etc/cron.d`）。

## 7. 可选：打包成飞牛应用（桌面图标 + 应用中心管理）

只在飞牛 fnOS 上有意义：

```bash
curl -o /tmp/fnpack https://static2.fnnas.com/fnpack/fnpack-1.2.3-linux-amd64
chmod +x /tmp/fnpack
cd fnos-app && /tmp/fnpack build
# 产物 ../../*.fpk，拖进飞牛「应用中心 → 手动安装」
```

`fnos-app/` 里已经写好 manifest（端口 8899、网关 socket、图标、安装/卸载回调）。

## 常见问题

**Q：Python 只有 3.10/3.11 怎么办？**
用 `uv python install 3.12` 或 `pyenv install 3.12`，用它创建 venv 即可，不影响系统 Python。

**Q：提示 `Permission denied` 读源目录？**
本项目必须 root 运行（飞牛用户卷默认 `d---------` + `trimacl`，ACL 也不生效）。

**Q：域名解析到 198.18.x.x 这类假 IP？**
被 DNS 劫持了。项目自带 `doh.py`，会给 115 相关域名打 DoH 补丁；如仍不通，
检查 `doh.py` 里 `HOSTS` 是否包含你需要的域名（例如 `115cdn.net` 漏了会 403）。

**Q：WebUI 打不开？**
`systemctl status nas2-115-web`、`ss -lntp | grep 8899`、`journalctl -u nas2-115-web -n 50`。

**Q：能不用 WebUI 吗？**
可以，所有功能都是独立脚本：`sync_direct.py`、`compare.py`、`snapshot_image.py`、`restore.py`、`selfcheck.py`。
