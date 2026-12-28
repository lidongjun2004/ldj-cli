# xhs-cli

小红书本机 Chrome CDP 命令行工具。零运行时依赖（只用 Python 3.11+ 标准库），通过本机 Chrome 的 CDP 调试端口复用已登录浏览器会话：默认只读 DOM、温和滚动；同时提供带严格防风控护栏的低频审慎写操作（`like` / `collect` / `follow` / `comment` / `draft create`）。

## 一键登录（推荐）

    uv sync --group dev
    uv run xhs-cli auth login

`auth login` 做的事：

1. 自动检测本机 Chrome / Chromium / Edge（macOS 优先 `/Applications/Google Chrome.app/Contents/MacOS/Google Chrome`，可用 `--browser PATH` 或 `XHS_CLI_BROWSER` 指定）。
2. 用隔离且持久化的 profile `~/.config/xhs-cli/chrome-profile`（目录 0700）拉起**可见**浏览器窗口，打开 `https://www.xiaohongshu.com/explore`。
3. 轮询 CDP 判断登录态：页面存在 `a[href*='/user/profile/']` 且没有 `.login-container` / `.login-modal`。扫码或点击登录后自动检测成功。
4. 把 `cdp_url` 写入 `~/.config/xhs-cli/config.json`（文件 0600），提示已就绪。

默认登录成功后安全关闭窗口，登录态留在 profile 里，下次直接复用；加 `--keep-open` 保持窗口，方便立刻只读抓取。

    uv run xhs-cli auth login --keep-open --timeout 300
    uv run xhs-cli auth status --json
    uv run xhs-cli auth logout --yes    # 清理本地 profile，不可逆，必须显式 --yes

常用参数：`--browser PATH`、`--port PORT`（默认取配置里 `cdp_url` 的端口，如 9222）、`--timeout SEC`（默认 180）、`--keep-open`。

## 读写模式与低频风控提示

- **默认只读**：读取类命令仅访问 `https://www.xiaohongshu.com` 域下页面，使用只读 CDP 方法白名单（白名单外拒绝并返回 `READ_ONLY_VIOLATION`），默认 1.2–2.2 秒随机节流（下限 0.3 秒）。
- **绝对不逆向纯 HTTP 写接口**：所有写操作同样只通过本机已登录 Chrome CDP 做单线程真人节奏 DOM 交互，绝不逆向 `x-s` / `x-t` 签名或发原生 `fetch` / `XHR` 写请求。
- **双护栏（`--dry-run` + `--yes`）**：全部写命令（`like`、`collect`、`follow`、`comment`、`draft create`）均支持 `--dry-run` 离线预览（不连 CDP、不扣配额）；真实写入必须显式传入 `--yes`，否则直接拒绝（退出码 `2`）。
- **更保守的写操作延迟与滑动窗口防刷上限**：
  - 步间随机延迟默认 **2.5–4.5 秒**，安全下限 **1.5 秒**（传入更小的 `--delay` 会直接拒绝）。
  - 单次命令严格只执行 **1 个写动作**；本机 `~/.config/xhs-cli/write-log.json`（权限 `0600`，仅存时间戳与动作名，不含任何 Cookie 或内容）执行滑动窗口限流：两次写入冷却至少 **15 秒**、近 1 小时上限 **10 次**、近 24 小时上限 **30 次**（超限返回 `RATE_LIMITED`）。可通过 `XHS_CLI_WRITE_COOLDOWN`、`XHS_CLI_WRITE_MAX_PER_HOUR`、`XHS_CLI_WRITE_MAX_PER_DAY` 调整（仍受硬下限/硬上限约束）。
- **创作者草稿绝不自动公开发布**：`draft create` 仅允许访问 `https://creator.xiaohongshu.com` 填表并点击「存草稿 / 暂存离开」按钮，代码与测试双重禁止任何包含「发布」文案的按钮，避免误发与高频风控。
- **安全建议**：小红书对自动化写行为风控严格，请仅低频自用，操作前先跑 `--dry-run`，切勿循环脚本高频批量刷赞/刷评/刷关注。

## 命令

| 命令 | 说明 |
| --- | --- |
| `xhs-cli auth login [--browser PATH] [--port PORT] [--timeout SEC] [--keep-open]` | 拉起浏览器并等待扫码登录 |
| `xhs-cli auth status` | profile 是否存在、CDP 是否可达、当前登录态 |
| `xhs-cli auth logout --yes` | 清理本地持久化 profile |
| `xhs-cli doctor [--offline]` | 配置目录权限、bloggers.json、CDP 连通性、写护栏配额与离线转写依赖自检 |
| `xhs-cli config show` / `config set` | 查看或更新 `cdp_url`、`min_delay`、`max_delay`、`default_out_dir`、`profile_dir` 及离线转写项 |
| `xhs-cli following [--limit N] [--out FILE]` | 打开关注列表弹窗，慢滚导出关注博主（昵称、简介、星标） |
| `xhs-cli blogger <url_or_id> [--limit N] [--out-dir DIR] [--no-details] [--comments N] [--transcribe]` | 博主档案 + 近期笔记；`--out-dir` 每篇写成 Markdown，`--transcribe` 离线转写视频口播 |
| `xhs-cli note <url_or_id> [--comments N] [--out FILE] [--transcribe]` | 单篇笔记标题、正文、图片、日期、互动数据、视频口播逐字稿与高赞热评 |
| `xhs-cli fav [--tab fav\|liked\|history] [--limit N]` | 导出收藏 / 赞过 / 浏览记录 |
| `xhs-cli search <keyword> [--limit N]` | 按关键词只读检索笔记列表 |
| `xhs-cli track list\|add\|remove\|sync` | 本地私密追踪博主与低频增量同步（`sync` 支持 `--transcribe`） |
| `xhs-cli like <note_id_or_url> [--undo] [--dry-run] [--yes]` | 点赞 / 取消赞单篇笔记（带幂等检查与低频护栏） |
| `xhs-cli collect <note_id_or_url> [--undo] [--dry-run] [--yes]` | 收藏 / 取消收藏单篇笔记（带幂等检查与低频护栏） |
| `xhs-cli follow <user_id_or_url> [--undo] [--dry-run] [--yes]` | 关注 / 取关单个用户（带幂等检查与二次确认处理） |
| `xhs-cli comment <note_id_or_url> --text "..." [--dry-run] [--yes]` | 在单篇笔记发表一条评论（1–1000 字） |
| `xhs-cli draft create --title "..." --body "..." [--image PATH ...] [--dry-run] [--yes]` | 在创作者中心填表并**仅存草稿**（绝不自动公开发布） |

`track sync [--out-dir DIR] [--limit N] [--only ID_OR_NAME] [--dry-run] [--transcribe]` 逐位抓取新帖，按 `seen_note_ids` 与落盘文件双去重，写入 `<out_dir>/<博主名>/<note_id>-<slug>.md`，并更新 `last_sync_at`。

## 视频口播离线转写（`--transcribe`）

`note`、`blogger`、`track sync` 支持 `--transcribe`（也可以通过 `xhs-cli config set --transcribe` 默认开启，再用 `--no-transcribe` 单次关闭）：

1. 读取视频笔记时自动从页面状态（`video.media.stream`）或 DOM `<video>` 提取只读视频直链；图文笔记自动跳过。
2. 下载到临时目录 → 用本机 `ffmpeg` 抽 16kHz 单声道 WAV → 用本机 `whisper.cpp`（默认中文 `-l zh`，可用 `--whisper-lang` 或 `XHS_CLI_WHISPER_LANG` 调整）离线转写，结束后自动清理临时音视频文件。
3. 转写结果写入 JSON 的 `transcript` 字段，并在 Markdown 中独立生成「## 视频口播逐字稿」小节，与正文和精选热评并列。
4. 缺少 `ffmpeg`、`whisper-cli` 或 ggml 模型时不会报错中断，而是输出安装提示并保留笔记其余内容。

依赖探测优先级：命令行 / 环境变量（`XHS_CLI_FFMPEG_BIN`、`XHS_CLI_WHISPER_BIN`、`XHS_CLI_WHISPER_MODEL`、`XHS_CLI_WHISPER_LANG`）→ `~/.config/xhs-cli/config.json` → 本机常见安装目录与模型目录。可用 `xhs-cli doctor --json` 中的 `transcribe_ready` 查看就绪状态。

## 全局选项

`--json`、`--cdp-url URL`、`--config-dir DIR`、`--delay SEC`、`--cdp-timeout SEC`、`--version`。

`--json` 放在子命令前后都可以；其余全局选项必须放在子命令之前，例如：

    uv run xhs-cli --cdp-url http://127.0.0.1:9333 doctor --json

## 输出契约

成功（`--json`）：

    {"ok": true, "command": "note", "data": {...}, "warnings": []}

失败（`--json`）：

    {"ok": false, "error": {"code": "CDP_UNAVAILABLE", "message": "...", "hint": "..."}}

退出码：`0` 成功，`1` 一般错误，`2` 参数非法，`3` 需要登录，`4` CDP 未启动。

## 配置与隐私

- 配置目录 `~/.config/xhs-cli/`（目录 0700、文件 0600，可用 `--config-dir` 或 `XHS_CLI_CONFIG_DIR` 覆盖）。
- `config.json` 只存非敏感设置；`bloggers.json` 是本机私密的追踪白名单。两者都用 `mkstemp + fchmod + os.replace` 原子写入。
- 全程不读取、不保存、不打印任何 Cookie / Token / 账号凭证；登录态只存在于浏览器 profile 中。
- `doctor` 与 `auth status` 会检查权限，非 0600/0700 时给出 `chmod` 修复提示。

## 测试

    uv run ruff check .
    uv run pytest

测试覆盖：0700/0600 原子写入与权限告警、loopback CDP URL 校验、纯标准库 RFC 6455 编解码（126/127 扩展长度、masking、分片、ping/pong、close）、本地 Mock CDP 服务器端到端、URL/ID 规范化（含不把 `/user/profile/<uid>` 误当笔记 ID 的回归用例）、Markdown 渲染与 `note_id` 增量去重、`track` 状态机、全部子命令 `--json` 契约与 CDP 未启动时的错误码。

## 已知限制

- 依赖小红书网页端 DOM 结构，选择器变化时需要更新 `src/xhs_cli/scraper.py`。
- 笔记详情页可能要求 `xsec_token`；从博主主页卡片进入时会自动带上，直接用裸笔记 ID 可能读不到正文。
- `auth logout` 只删除配置目录内的 profile；`profile_dir` 指向目录外时拒绝删除，需要手动清理。
