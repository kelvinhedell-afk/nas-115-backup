# 安全策略

## 报告漏洞

请不要开公开 issue。用 GitHub 的 **Security → Report a vulnerability**（私密上报），
或在仓库主页找到维护者邮箱私下联系。

我们会在 7 天内确认，修好后在 release notes 里致谢（除非你希望匿名）。

## 本项目会接触到哪些敏感数据

| 数据 | 位置 | 说明 |
| --- | --- | --- |
| 115 登录 Cookie | `state/115_cookies.json`（600） | 等价于账号登录态，泄露 = 账号被登录 |
| WebUI 密码 | `web.conf`（600） | Basic 认证凭据 |
| 备份内容 | 115 云端 + 本地 `state/` 归档 | 你的私人文件 |

## 部署安全清单

- [ ] WebUI **不要直接暴露到公网**（HTTP + Basic，无 TLS）
- [ ] 如需外网访问，套 Nginx/Caddy 反代并启用 HTTPS
- [ ] `state/`、`logs/`、`web.conf`、`config.env` 不要提交到仓库（`.gitignore` 已覆盖）
- [ ] 定期检查 115 账号的登录设备，异常时改密码并重新扫码

## 已知的安全边界（不是漏洞）

- 程序需要 root：因为要读飞牛 `/vol1/<uid>` 数据卷，这是设计前提，不是缺陷
- 115 风控属于对方策略，无法绕过，只能节流
