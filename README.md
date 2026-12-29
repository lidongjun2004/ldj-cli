# ldj-cli

个人命令行工具 Monorepo，使用 `uv workspace` 统一组织 7 个独立的 Python CLI 包。每个子目录保留独立的 `pyproject.toml`、版本号、源码、测试与 `README.md`，既可单包安装，也可在根目录统一开发和回归。

## 子工具一览

| 包名 | 版本 | 定位 | 读写边界与安全护栏 | 运行时依赖 |
| --- | --- | --- | --- | --- |
| [`wechat-cli`](./wechat-cli) | `0.4.1` | 本地微信 4.x SQLite 增量解密与查询、三源账单核对、语音离线转写 | **永远严格只读**：零网络、零进程接触，仅通过 macOS APFS `clonefile` 复制磁盘加密库离线解密 | `cryptography`, `zstandard`（可选 `pilk`） |
| [`mail-cli`](./mail-cli) | `0.3.0` | Microsoft Graph (Outlook/M365) 与 IMAP/SMTP 统一邮件客户端 | IMAP 只读查询用 `READONLY` / `BODY.PEEK[]`；发信/整理等写操作强制 `--dry-run` / `--yes` | 仅 Python 标准库 |
| [`bili-cli`](./bili-cli) | `0.3.0` | B 站查询、终端二维码扫码登录与 CSRF 受控写操作 | 写操作需 `SESSDATA` + `bili_jct` + `--yes`，评论带冷却节流 | `segno` |
| [`zhihu-cli`](./zhihu-cli) | `0.3.0` | 知乎检索与分级控频写操作（Cookie/XSRF 轻量写 + 本机 CDP 内容写） | 所有写操作强制 `--dry-run` / `--yes`，本地 `0600` 滑动窗口限流 | 仅 Python 标准库 |
| [`x-cli`](./x-cli) | `0.3.0` | X (Twitter) 时间线/搜索/书签读取与低频审慎写操作 | 读路径严格 GET-only；写路径隔离并强制 `--dry-run` / `--yes` 与冷却/配额上限 | 仅 Python 标准库 |
| [`xhs-cli`](./xhs-cli) | `0.3.0` | 小红书本机 Chrome CDP 抓取、视频转写与低频受控写操作 | 不逆向纯 HTTP 写接口；写操作单线程 CDP + `--dry-run` / `--yes` + 冷却/配额，草稿禁止自动发布 | 仅 Python 标准库 |
| [`buaa-cli`](./buaa-cli) | `0.1.0` | 北航校园系统命令行工具（双模认证、Direct/WebVPN 自动路由） | 写操作强制 `--dry-run` / `--yes`；`iclass`/`ygdk`/`bus` 仅只读查询，不做伪造定位或抢票 | `truststore`, `cryptography`（可选 `[ppt]`） |

> **`wechat-cli` 安全红线**：任何改动都不得引入联网请求、微信进程附加或写入微信原始数据目录；若微信升级导致已有密钥失效，必须停止同步并交由人工处理。

## 统一设计原则

- **面向人与 Agent**：默认输出适合终端阅读的表格或纯文本，所有子命令统一支持 `--json` 结构化输出。
- **本地自检**：各工具均提供 `doctor`（配合 `--json`）核查配置权限、凭证状态与依赖完整性；其中 `wechat-cli` 本身纯离线，`mail-cli` / `zhihu-cli` / `x-cli` / `xhs-cli` / `buaa-cli` 支持 `doctor --offline`。
- **写操作护栏**：除严格只读的 `wechat-cli` 外，所有变更远端或本地状态的命令均内置 `--dry-run`（仅预览）与 `--yes`（显式确认）以及按平台分级的本地限流。
- **本地凭证隔离**：配置与凭证存放在各自 `~/.config/<cli>/`（目录 `0700`、文件 `0600`），代码仓内严禁提交任何密钥、Cookie、数据库快照或本机绝对路径。

## 安装

需要 Python 3.11+（`wechat-cli` 兼容 3.10+）和 [`uv`](https://docs.astral.sh/uv/)。

**单包免克隆直装（以 `buaa-cli` 为例）**：

```bash
uv tool install "git+https://github.com/lidongjun2004/ldj-cli.git#subdirectory=buaa-cli"
```

或克隆仓库并在根目录按需全局安装（可编辑模式）：

```bash
git clone https://github.com/lidongjun2004/ldj-cli.git
cd ldj-cli

uv tool install --reinstall --editable --with pilk ./wechat-cli
uv tool install --reinstall --editable ./mail-cli
uv tool install --reinstall --editable ./bili-cli
uv tool install --reinstall --editable ./zhihu-cli
uv tool install --reinstall --editable ./x-cli
uv tool install --reinstall --editable ./xhs-cli
uv tool install --reinstall --editable ./buaa-cli
```

安装后核查版本与自检：

```bash
for cmd in wechat-cli mail-cli bili-cli zhihu-cli x-cli xhs-cli buaa-cli; do
  "$cmd" --version
done
wechat-cli --json doctor
bili-cli --json doctor
for cmd in mail-cli zhihu-cli x-cli xhs-cli buaa-cli; do
  "$cmd" doctor --offline --json
done
```

## 开发与测试

同步整个 workspace 及开发依赖：

```bash
uv sync --all-packages --dev
```

对单个子包或全部子包运行 `ruff` 与 `pytest`：

```bash
for pkg in wechat-cli mail-cli bili-cli zhihu-cli x-cli xhs-cli buaa-cli; do
  (cd "$pkg" && uv run ruff check . && uv run pytest)
done
```

## CI 与分发骨架

- `.github/workflows/ci.yml`：按变更路径筛选受影响的子包，只对发生改动的包运行 `ruff check .` 和 `pytest`（改动根 `pyproject.toml`、`uv.lock` 或 workflow 本身时跑全量）。
- `.github/workflows/release.yml`：支持手动选择单包或全部包，或通过 `<package>-v*` tag 构建独立 wheel / sdist 产物，预留对接自建简单索引（PEP 503）分发源的步骤注释。

## 许可证

MIT License，见 [`LICENSE`](./LICENSE)。
