# zhihu-cli

知乎命令行工具（`v0.3.0`），面向人和 AI Agent：支持只读检索（热榜、关注动态、搜索、问题、回答、文章、收藏夹）以及按风控分级的控频写操作（轻量写走 Cookie + `x-xsrftoken`，内容写走本机受控浏览器 CDP），零第三方运行依赖（仅 Python 标准库）。

## 安装

```bash
uv sync --group dev          # 开发环境
uv run zhihu-cli --version
```

全局安装：

```bash
uv tool install --reinstall .
zhihu-cli --version
```

## 只读命令

| 命令 | 说明 | 是否需要登录 |
| --- | --- | --- |
| `zhihu-cli doctor [--offline]` | 检查配置权限、凭证状态、写护栏与网络连通性 | 否 |
| `zhihu-cli hot [--limit N]` | 热榜（实测服务端忽略 `limit` 并返回 30 条，本地按 `--limit` 截断） | 否 |
| `zhihu-cli feed [--limit N] [--offset N]` | 关注动态 | 是 |
| `zhihu-cli search <query> [--type general\|answer\|article\|question] [--limit N] [--offset N]` | 搜索 | 是 |
| `zhihu-cli question <id_or_url> [--answers N] [--sort default\|updated]` | 问题详情 + 回答列表 | 是 |
| `zhihu-cli answer <id_or_url>` | 单个回答全文（HTML 转纯文本） | 是 |
| `zhihu-cli article <id_or_url>` | 单篇文章全文 | 是 |
| `zhihu-cli collections [--id COLLECTION_ID] [--limit N] [--offset N]` | 我的收藏夹列表；带 `--id` 时列出该收藏夹内容（等价 `collect list`） | 是 |
| `zhihu-cli auth login [--browser PATH] [--timeout SEC] [--profile-dir DIR] [--no-verify]` | 弹出浏览器窗口扫码登录，自动写入 Cookie（含 `_xsrf`） | — |
| `zhihu-cli auth status\|set\|clear\|guide` | 管理本地登录 Cookie（`set` 是手动导入的高级方式） | — |

## 写操作命令（按风控分级）

所有写命令均内置安全护栏与本地频率限制：
- 必须传 `--dry-run`（仅预览动作与目标，不发请求、不启浏览器、不扣配额）或显式传 `--yes` 执行真实写入；两者都未传时直接拒绝并返回 `CONFIRMATION_REQUIRED`。
- 同时传入 `--dry-run` 与 `--yes` 时，以 `--dry-run` 优先。
- 本地滑动窗口节流记录保存在 `~/.config/zhihu-cli/write_rate_limit.json`（权限 `0600`）：
  - **轻量写（`light`）**：默认最小间隔 `3s`，1 小时上限 `30` 次；
  - **内容写（`content`）**：默认最小间隔 `30s`，1 小时上限 `10` 次。

### 1. 轻量写（Cookie + `x-xsrftoken`）

| 命令 | 说明 |
| --- | --- |
| `zhihu-cli vote <answer_id_or_url> --up \| --down \| --neutral \| --cancel` | 给回答赞同、反对或取消投票（`--cancel` 为 `--neutral` 别名） |
| `zhihu-cli thank <answer_id_or_url> [--undo]` | 给回答点喜欢/感谢，或加 `--undo` 取消 |
| `zhihu-cli collect list [--id COLLECTION_ID] [--limit N] [--offset N]` | 列出我的收藏夹或指定收藏夹内容（只读，无需 `--yes`） |
| `zhihu-cli collect add <collection_id> <target> [--type answer\|article]` | 将回答/文章加入收藏夹（传链接自动识别类型，纯数字默认 `answer`） |
| `zhihu-cli collect remove <collection_id> <target> [--type answer\|article]` | 从收藏夹移除回答/文章 |
| `zhihu-cli follow <url_token_or_url>` | 关注用户 |
| `zhihu-cli unfollow <url_token_or_url>` | 取消关注用户 |

### 2. 内容写（本机受控浏览器 CDP）

知乎评论、想法接口带有复杂反爬签名校验；内容写默认通过本机回环地址（`127.0.0.1`）控制独立 profile 的 Chromium 完成页面内输入与提交，不破解签名、不绕过验证码。

| 命令 | 说明 |
| --- | --- |
| `zhihu-cli comment <answer\|article> <id_or_url> --text "..."` | 给回答或文章发布评论 |
| `zhihu-cli pin post --text "..."` | 发布知乎想法 |

通用 CDP 参数：`--cdp-url ws://127.0.0.1:<port>/... | http://127.0.0.1:<port>`（复用已有本机调试端口）、`--browser PATH`、`--profile-dir DIR`、`--timeout SEC`（默认 60）、`--headless`（默认可见窗口）。

```bash
# 先预览（零副作用）
zhihu-cli vote 4004 --up --dry-run --json
zhihu-cli comment answer 4004 --text "补充一个参考链接" --dry-run --json
zhihu-cli pin post --text "记录一条想法" --dry-run --json

# 确认无误后显式传 --yes 执行
zhihu-cli vote 4004 --up --yes --json
```

`--json` 放在子命令前后都可以：`zhihu-cli --json hot` 与 `zhihu-cli hot --json` 等价。

## JSON 契约

成功（stdout，退出码 0）：

```json
{"ok": true, "command": "hot", "data": {"items": [], "count": 0, "fresh_text": null}}
```

失败（`--json` 时 stdout 打印 JSON；不带 `--json` 时 stderr 打印中文说明）：

```json
{"ok": false, "command": "vote", "error": {"code": "CONFIRMATION_REQUIRED", "message": "...", "hint": "..."}}
```

| `error.code` | 退出码 | 触发条件 |
| --- | --- | --- |
| `AUTH_REQUIRED` | 3 | 未配置 Cookie，缺少 `_xsrf`，知乎返回 401 或错误码 101 |
| `AUTH_EXPIRED` | 3 | 已配置 Cookie 但被知乎拒绝，或受控浏览器跳转到登录页 |
| `RISK_CONTROL` | 4 | 错误码 10003 / 40362、HTTP 429，或跳转 `/account/unhuman` / 人机验证 |
| `RATE_LIMITED` | 4 | 触发本地写操作最小间隔或小时上限保护 |
| `CONFIRMATION_REQUIRED` | 1 | 写命令未传 `--dry-run` 且未显式传 `--yes` |
| `INVALID_ARGUMENT` | 1（参数解析错误为 2） | ID/链接/token/正文不合法、`--limit` 越界 |
| `NOT_FOUND` | 1 | HTTP 404 |
| `NETWORK_ERROR` | 1 | DNS、TLS、超时等传输失败 |
| `API_ERROR` | 1 | 其他未预期的响应 |
| `CONFIG_ERROR` | 1 | 本地凭证或节流状态文件读写/校验失败 |
| `BROWSER_NOT_FOUND` | 1 | 未找到 Chrome / Chromium / Edge / Brave，或 `--browser` 路径不可用 |
| `LOGIN_TIMEOUT` | 1 | `auth login` 在 `--timeout` 内没有检测到 `z_c0` |
| `BROWSER_LOGIN_FAILED` | 1 | `auth login` 启动浏览器失败或本机调试连接中断 |
| `BROWSER_WRITE_FAILED` | 1 | CDP 内容写定位输入框、提交或确认超时/失败 |

## 登录 Cookie

多数接口需要登录。凭证只存在本机，文件权限 `0600`、目录权限 `0700`，`auth status` 只显示长度，不显示明文。

### 推荐：一键弹窗登录

```bash
zhihu-cli auth login                    # 弹出浏览器窗口，扫码或一键登录知乎
zhihu-cli auth login --timeout 300      # 等待登录的秒数（默认 180）
zhihu-cli auth login --browser /path/to/chrome
zhihu-cli auth login --profile-dir ~/.config/zhihu-cli/browser-profile
zhihu-cli auth login --no-verify        # 只写入，不校验登录态
```

`auth login` 会自动保存 `z_c0`、`d_c0` 以及 `_xsrf` / `SESSIONID` / `JOID` / `OSD` / `q_c1`（固定白名单），同时保留独立的 `browser-profile` 供后续 CDP 内容写复用。

### 高级方式：手动导入 Cookie

```bash
zhihu-cli auth guide
printf '%s' '<粘贴的 Cookie>' | zhihu-cli auth set
zhihu-cli auth set --z-c0 '<z_c0>' --d-c0 '<d_c0>' --cookie-extra '_xsrf=<xsrf>'
zhihu-cli auth status
zhihu-cli auth clear
```

环境变量优先于配置文件：`ZHIHU_CLI_Z_C0`、`ZHIHU_CLI_D_C0`、`ZHIHU_CLI_XSRF`、`ZHIHU_CLI_COOKIE`。
其他：`ZHIHU_CLI_CONFIG_DIR`（默认 `~/.config/zhihu-cli`）、`ZHIHU_CLI_BROWSER`、`ZHIHU_CLI_TIMEOUT`（秒，默认 15）、`ZHIHU_CLI_MIN_WRITE_INTERVAL`、`ZHIHU_CLI_USER_AGENT`、`ZHIHU_CLI_DEBUG=1`。

## 安全边界

- 只读接口仅发 `GET`；轻量写接口仅发 `POST` / `DELETE`，强制携带 `Cookie` + `x-xsrftoken` + `Origin` + `Referer`；非 HTTPS、非 `zhihu.com` 域名（含重定向后）一律拒绝。
- CDP 连接严格限定本机回环地址 `127.0.0.1` / `localhost`；正文通过标准 `Input.insertText` 输入，不做字符串拼接注入。
- 不做签名破解、不绕过验证码：触发风控时立即中止并如实返回 `RISK_CONTROL`。

## 开发

```bash
uv run ruff check .
uv run pytest
```

```
src/zhihu_cli/
  cli.py            命令行入口、安全护栏与输出
  client.py         HTTP 客户端（只读 GET + 轻量写 POST/DELETE）、错误码映射
  ratelimit.py      本地分层滑动窗口写节流
  browser_login.py  一键弹窗登录：浏览器检测、WebSocket/CDP、Cookie 提取
  browser_write.py  受控浏览器 CDP 内容写（评论、发想法）
  parsers.py        响应解析、URL/ID/token 提取
  formatting.py     HTML 转纯文本、表格渲染
  config.py         凭证存储与权限检查
  errors.py         错误类型与退出码
```
