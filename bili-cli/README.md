# bili-cli

B 站命令行工具，提供只读查询、二维码扫码登录与带安全护栏的 CSRF 写操作。唯一的第三方依赖是纯 Python 的 `segno`，仅用于渲染登录二维码。

## 安装与自检

```bash
uv sync --group dev
uv run bili-cli --version
uv run bili-cli doctor
```

需要 Python 3.11 及以上。

## 免登与登录能力

| 命令 | 免登 | 写操作 | 说明 |
| --- | --- | --- | --- |
| `search` | 可用 | 否 | 视频、用户、番剧搜索 |
| `video` | 可用 | 否 | 视频详情、评论；字幕多数需要登录 |
| `popular` | 可用 | 否 | 综合热门 |
| `user` | 部分 | 否 | UP 主档案可用；投稿列表未登录常触发风控 |
| `feed` | 不可用 | 否 | 需要 `SESSDATA` |
| `favorites` / `favorite folders` | 不可用 | 否 | 需要 `SESSDATA` |
| `watch-later` / `watchlater list` | 不可用 | 否 | 需要 `SESSDATA` |
| `watchlater add/remove` | 不可用 | 是 | 需 `SESSDATA` + `bili_jct` + `--yes` |
| `favorite add/remove` | 不可用 | 是 | 需 `SESSDATA` + `bili_jct` + `--yes` |
| `like` / `coin` | 不可用 | 是 | 需 `SESSDATA` + `bili_jct` + `--yes` |
| `follow` / `unfollow` | 不可用 | 是 | 需 `SESSDATA` + `bili_jct` + `--yes` |
| `comment post` | 不可用 | 是 | 需 `SESSDATA` + `bili_jct` + `--yes`（10s 温和节流） |

## 登录配置

推荐扫码登录，会自动写入 `SESSDATA` 与 `bili_jct`：

```bash
uv run bili-cli auth login                      # 终端渲染二维码，B 站 App 扫码确认
uv run bili-cli auth login --open               # 在浏览器里打开二维码页面
uv run bili-cli auth login --timeout 60         # 等待扫码的总超时秒数（默认 180）
uv run bili-cli auth login --no-poll --json     # 只生成二维码，返回 qrcode_key 与 qr_url
```

扫码流程只发 GET 请求，只访问 `passport.bilibili.com` 与 `api.bilibili.com`：

1. 取二维码：`/x/passport-login/web/qrcode/generate`。
2. 终端直接渲染二维码；传 `--open` 或终端宽度不足时，额外写一个 0600 权限的本地临时 HTML（内联 SVG，不请求任何外部图片服务），登录结束或异常退出时立即删除。
3. 每 2 秒轮询 `/x/passport-login/web/qrcode/poll`：等待扫码（86101）→ 已扫码待确认（86090）→ 成功（0）。过期（86038）返回错误码 `QR_EXPIRED`，超时返回 `QR_TIMEOUT`。
4. 成功后把 `SESSDATA`、`bili_jct`、`DedeUserID`（有 `buvid3` 也一并）原子写入配置，再调一次 `/x/web-interface/nav` 校验，输出昵称与脱敏 UID。

`--json` 模式下二维码打印到 `stderr`，`stdout` 只有 JSON；任何模式都不回显明文 Cookie。

```bash
uv run bili-cli auth status                     # 脱敏查看当前配置及 CSRF 就绪状态
uv run bili-cli auth clear                      # 删除本地配置
```

### 手动导入 Cookie

```bash
uv run bili-cli auth guide                      # 打印获取 SESSDATA / bili_jct 的步骤
uv run bili-cli auth set --cookie-stdin         # 粘贴 SESSDATA=值; bili_jct=值 后 Ctrl-D
```

- 配置文件 `~/.config/bili-cli/config.json`，目录 0700、文件 0600。
- 不落盘方式：环境变量 `BILI_CLI_SESSDATA`（仅只读）或 `BILI_CLI_COOKIE`（完整 Cookie 字符串）。
- 命令行参数会留在 shell 历史里，优先用 `--cookie-stdin` 或环境变量。
- `SESSDATA` 与 `bili_jct` 等同登录凭证，不要贴进聊天记录、issue 或提交进 Git。

## 只读命令

```bash
bili-cli search "Python" --limit 10 [--type video|user|bangumi] [--page 1] [--order click]
bili-cli video BV1xx411c7mD [--comments 10] [--subtitles] [--page 1]
bili-cli user 946974 [--limit 10] [--page 1] [--order pubdate]
bili-cli popular [--limit 20] [--page 1]
bili-cli feed [--limit 20] [--page 1]
bili-cli favorites [--media-id 收藏夹ID] [--limit 20] [--page 1]
bili-cli favorite folders [--media-id 收藏夹ID] [--limit 20] [--page 1]
bili-cli watch-later [--limit 20]
bili-cli doctor
```

`--limit`、`--comments` 超出接口单页上限时会直接报错，不会静默截断。

## 写操作命令与安全护栏

写操作基于 B 站标准 Web POST 表单接口与 `bili_jct` CSRF Token，全部内建以下护栏：

1. **预览优先（`--dry-run`）**：展示目标 URL、POST 表单参数（`csrf` 始终脱敏）与节流配置，不发起任何网络请求，也不改写本地状态。
2. **显式确认（`--yes`）**：未传 `--dry-run` 且未传 `--yes` 时拒绝发出请求，返回 `CONFIRMATION_REQUIRED`（退出码 `2`）。同时传 `--dry-run` 与 `--yes` 时以 `--dry-run` 优先。
3. **CSRF 强制检查**：缺少 `bili_jct` 时返回 `CSRF_REQUIRED`（退出码 `3`），提示执行 `bili-cli auth login` 重新扫码登录。
4. **接口白名单与温和节流**：POST 仅允许访问内置写接口白名单；连续写操作默认最小间隔 2 秒，`follow`/`unfollow` 为 3 秒，`comment post` 为 10 秒（状态仅存时间戳于 `~/.config/bili-cli/write_state.json`，0600 权限）。

```bash
# 稍后再看增删
bili-cli watchlater add BV1xx411c7mD --dry-run --json
bili-cli watchlater add BV1xx411c7mD --yes --json
bili-cli watchlater remove BV1xx411c7mD --yes --json

# 收藏夹列表与增删收藏
bili-cli favorite folders --json
bili-cli favorite add BV1xx411c7mD --folder 1001 --dry-run --json
bili-cli favorite remove BV1xx411c7mD --folder 1001 --yes --json

# 点赞 / 取消点赞 / 投币
bili-cli like BV1xx411c7mD --dry-run --json
bili-cli like BV1xx411c7mD --undo --yes --json
bili-cli coin BV1xx411c7mD --num 1 --also-like --dry-run --json

# 关注 / 取关
bili-cli follow 946974 --dry-run --json
bili-cli unfollow 946974 --yes --json

# 发评论（10 秒温和节流）
bili-cli comment post BV1xx411c7mD --text "感谢分享" --dry-run --json
```

## JSON 输出

`--json` 放在子命令前后都可以。

成功：

```json
{ "ok": true, "command": "like", "data": { }, "warnings": [] }
```

失败（同时返回非零退出码）：

```json
{ "ok": false, "error": { "code": "CSRF_REQUIRED", "message": "..." } }
```

退出码：`0` 成功，`1` 接口或网络错误，`2` 参数或确认护栏错误，`3` 需要登录或缺少 `bili_jct`。

常见错误码：`AUTH_REQUIRED`、`CSRF_REQUIRED`、`CONFIRMATION_REQUIRED`、`INVALID_ARGUMENT`、`NOT_FOUND`、`RISK_CONTROL`、`API_ERROR`、`NETWORK_ERROR`、`CONFIG_ERROR`、`QR_EXPIRED`、`QR_TIMEOUT`、`QR_LOGIN_ERROR`。

## 已知限制

- 空间投稿列表（`user`）在未登录时常返回 `-352` 或 `-412`。此时命令仍返回 UP 主档案，`videos` 为空数组，并在 `warnings` 里说明原因。
- 视频字幕接口对多数视频要求登录，未登录时 `subtitles.items` 为空、`need_login` 为 true。
- 匿名请求会自动向 `/x/frontend/finger/spi` 取 buvid3/buvid4 指纹，只保存在内存里，不写盘。
- 频繁请求可能触发 `-799` 限流，属于风控错误，稍后重试即可。

## 开发

```bash
uv run ruff check .
uv run pytest
```

## 许可证

MIT，见 [LICENSE](LICENSE)。
