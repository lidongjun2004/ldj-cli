# mail-cli

统一的邮件命令行工具，支持 **Microsoft Graph OAuth2**（Outlook.com / Hotmail / Microsoft 365 只读）与 **标准 IMAP + SMTP 完整读写**（内置 163、126、Gmail、QQ、北航邮箱、Outlook 与自定义服务器预设）。

默认输出适合终端阅读的表格与文本；所有命令均支持 `--json`，便于定时巡检脚本和 AI Agent 直接解析。

## 特性与安全边界

- **双引擎与读写全覆盖**：
  - **读操作**（`msgraph` & `imap`）：`folders`、`list`、`search`、`read`、`attachments`；IMAP 读取全程 `SELECT ... READONLY` 与 `BODY.PEEK[]`，不改变未读状态。
  - **写操作**（`imap` + `smtp`）：
    - 发信 / 回复 / 转发 / 草稿：`send`、`reply`、`forward`、`draft save`（自动适配各厂商草稿箱名）；
    - 状态与整理：`mark`（已读/未读/星标/取消星标）、`move`、`archive`、`delete`（默认移入废纸篓，彻底删除需显式 `--expunge`）。
  - **内置预设（自动推导 IMAP + SMTP 参数）**：
    - `163`：`imap.163.com:993 (SSL)` / `smtp.163.com:465 (SSL)`（自动发送 RFC 2971 ID）
    - `126`：`imap.126.com:993 (SSL)` / `smtp.126.com:465 (SSL)`
    - `gmail`：`imap.gmail.com:993 (SSL)` / `smtp.gmail.com:465 (SSL)`
    - `buaa`：`mail.buaa.edu.cn:993 (SSL)` / `mail.buaa.edu.cn:465 (SSL)`（Coremail）
    - `qq`：`imap.qq.com:993 (SSL)` / `smtp.qq.com:465 (SSL)`
    - `outlook`：`outlook.office365.com:993 (SSL)` / `smtp.office365.com:587 (STARTTLS)`
    - `custom`：支持 `--imap-host`、`--smtp-host`、`--smtp-port`、`--smtp-security {ssl,starttls,none}`
- **写操作双重安全护栏**：
  - 所有写命令（`send`、`reply`、`forward`、`draft save`、`mark`、`move`、`archive`、`delete`）都内置 `--dry-run`（展示完整收件人、主题、附件、SMTP 或 IMAP 指令，不触碰远端）与 `--yes`（真实执行必须显式传入 `--yes`，否则返回 `CONFIRMATION_REQUIRED`）。
- **零运行时外部依赖**：仅依赖 Python 3.11+ 标准库（`imaplib`、`smtplib`、`email`、`urllib`）。
- **凭证隔离与权限检查**：所有账号配置与凭证存放在 `~/.config/mail-cli/`（目录 `0700`、凭证文件 `0600`，可用 `MAIL_CLI_CONFIG_DIR` 覆盖），支持向后兼容旧版 `accounts.json`。

## 安装

需要 Python 3.11+，推荐使用 [`uv`](https://docs.astral.sh/uv/)：

```bash
git clone https://github.com/lidongjun2004/mail-cli.git
cd mail-cli
uv tool install --editable .
mail-cli --version
```

## 账号接入

### 1. 北航邮箱（Coremail IMAP/SMTP + 客户端专用密码）

1. 登录网页版 `https://mail.buaa.edu.cn/`，点左下角 **设置（齿轮）→ 安全设置 → 客户端专用密码**；
2. 点击 **生成专用密码**，填备注名（如 `mail-cli`），复制生成的 16 位专用密码（仅显示一次）。

```bash
mail-cli account add buaa --provider imap --preset buaa --email you@buaa.edu.cn
mail-cli auth login buaa --open-web
```

### 2. 网易 163 / 126 邮箱（IMAP/SMTP + 16 位授权密码）

1. 登录网页版 `https://mail.163.com/`，点顶部 **设置 → POP3/SMTP/IMAP**，开启 **IMAP/SMTP 服务**；
2. 点击 **新增授权密码** 完成短信验证，复制生成的 16 位授权密码。

```bash
mail-cli account add 163 --provider imap --preset 163 --email you@163.com --default
mail-cli auth login 163 --open-web
```

### 3. Gmail（IMAP/SMTP + 16 位应用专用密码）

1. 在常用浏览器打开 `https://myaccount.google.com/apppasswords`（需先开启 Google 两步验证）；
2. 输入应用名（如 `mail-cli`）生成 16 位应用专用密码，粘贴时带空格会自动忽略。

```bash
mail-cli account add gmail --provider imap --preset gmail --email you@gmail.com
mail-cli auth login gmail --open-web
```

### 4. 自定义 IMAP/SMTP 邮箱

```bash
mail-cli account add work --provider imap --preset custom \
  --imap-host imap.example.org --imap-port 993 \
  --smtp-host smtp.example.org --smtp-port 587 --smtp-security starttls \
  --email alice@example.org
mail-cli auth login work
```

### 5. Outlook.com / Hotmail / Microsoft 365（Microsoft Graph OAuth2 只读）

```bash
mail-cli account add outlook \
  --provider msgraph \
  --email you@outlook.com \
  --client-id 00000000-0000-0000-0000-000000000000

mail-cli auth login outlook --open-web
```

## 命令速查

所有命令均支持 `--json`（放在子命令前后均可）。

### 只读查询

```bash
mail-cli doctor --json
mail-cli account list
mail-cli folders --account 163
mail-cli list --account 163 --folder INBOX --unread --since 7d --limit 20
mail-cli search "面试通知" --account 163 --since 30d --limit 10
mail-cli read "INBOX:1042" --account 163 --body-format markdown
mail-cli attachments "INBOX:1042" --account 163 --save-dir ./downloads
```

### 发信 / 回复 / 转发 / 草稿（均须 `--dry-run` 预览或 `--yes` 确认）

```bash
# 先预览，确认无误再换 --yes 执行
mail-cli send --account 163 \
  --to bob@example.com --cc team@example.com \
  --subject "项目周报" --body "附件为本周进度。" --attach ./report.pdf \
  --dry-run --json

mail-cli send --account 163 \
  --to bob@example.com --subject "项目周报" --body-file ./weekly.txt \
  --yes --json

# 回复（支持 --reply-all、--no-quote、--attach）
mail-cli reply "INBOX:1042" --account 163 --body "收到，明天按时提交。" --dry-run
mail-cli reply "INBOX:1042" --account 163 --body "收到，明天按时提交。" --yes

# 转发（默认附带原邮件非内联附件，可用 --no-original-attachments 关闭）
mail-cli forward "INBOX:1042" --account 163 --to carol@example.com --body "转给你参考" --dry-run
mail-cli forward "INBOX:1042" --account 163 --to carol@example.com --body "转给你参考" --yes

# 存草稿（IMAP APPEND 至自动探测的草稿箱）
mail-cli draft save --account 163 --to bob@example.com --subject "待发送" --body "草稿正文" --dry-run
mail-cli draft save --account 163 --to bob@example.com --subject "待发送" --body "草稿正文" --yes
```

### 邮件状态与整理（支持多 UID，均须 `--dry-run` 或 `--yes`）

```bash
# 标记已读/未读/星标/取消星标
mail-cli mark "INBOX:101" "INBOX:102" --account 163 --read --star --dry-run
mail-cli mark "INBOX:101" "INBOX:102" --account 163 --read --star --yes

# 移动到指定文件夹
mail-cli move "INBOX:101" --account 163 --to "Work" --yes

# 归档（自动探测 Archive / 归档 / [Gmail]/All Mail）
mail-cli archive "INBOX:101" --account 163 --yes

# 删除（默认移入废纸篓；彻底删除需显式 --expunge）
mail-cli delete "INBOX:101" --account 163 --yes
mail-cli delete "INBOX:101" --account 163 --expunge --yes
```

## 开发与测试

```bash
uv sync --group dev
uv run pytest
uv run ruff check .
```

## License

MIT
