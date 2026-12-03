#!/bin/bash
# 兼容旧文档：安装/升级/体检/卸载现在统一走 bootstrap.sh。
# 保留这个文件名，是为了不让旧教程里的复制粘贴失效。
exec bash "$(cd "$(dirname "$0")" && pwd)/bootstrap.sh" "$@"
