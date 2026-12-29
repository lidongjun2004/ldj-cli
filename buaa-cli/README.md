# buaa-cli

北航校园系统命令行工具（支持 macOS / Windows / Linux，Python 3.11+）。一行命令查询课表、成绩与 GPA、考场、空教室、SPOC 与希冀作业、博雅、图书馆、场馆研讨室、北航课堂逐字稿与 PPT、校园卡余额与宿舍电费，支持校外自动走 WebVPN，写操作默认带安全确认护栏。

## 它能帮你做什么

- **教务与学习**：查今日/本周/整学期课表并导出 `.ics` 导入手机日历；查全部或单学期成绩并自动算北航 4.0 加权 GPA；查考场与座号、培养方案学分进度、三校区空教室；查待评教课程与提交评教；查智学北航 SPOC 课程/作业/课件与希冀（Judge）作业。
- **课堂录播与复习**：检索北航课堂直播与回放、解析流地址、导出官方语音转写 Markdown 逐字稿、拉取课堂 PPT 并自动去除重复翻页导出 `.pptx`。
- **校园生活与查询**：查融合门户 5 项指标（校园卡余额、网费、未读邮件、待还图书、云盘剩余空间）；查本人宿舍绑定与宿舍电表剩余电量；查博雅课程与修读统计、图书馆借阅与余座、场馆/研讨室时段、网上财务收入与报销、北航云盘文件、沙河/学院路校车时刻、新闻网与教务部公告。
- **校外免折腾**：默认浏览器弹窗一次登录同时拿到 `CASTGC` 与 `d.buaa.edu.cn` WebVPN 票据；希冀、财务、智慧教室、教务部公告等校内站点在校外自动切 WebVPN，北航云盘与图书馆等自动保持直连。
- **早晚报一键聚合**：运行 `buaa-cli digest` 一次汇总当日课表、近期考试、待交作业、待评教门数、校园卡/网费余额和阳光打卡进度。

---

## 1 分钟安装

需要 **Python 3.11+**。推荐用 [`uv`](https://docs.astral.sh/uv/)（无需克隆仓库，自动隔离依赖）；也可以用 `pip` 直接装。

### 方式一：使用 `uv`（推荐，一行直装）

先安装 `uv`（若本机还没有）：

- **macOS / Linux**：
  ```bash
  curl -LsSf https://astral.sh/uv/install.sh | sh
  ```
- **Windows（PowerShell）**：
  ```powershell
  powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
  ```

再一行安装 `buaa-cli`：

```bash
uv tool install "git+https://github.com/lidongjun2004/ldj-cli.git#subdirectory=buaa-cli"
buaa-cli --version
```

> 也可以不安装直接临时试用：`uvx --from "git+https://github.com/lidongjun2004/ldj-cli.git#subdirectory=buaa-cli" buaa-cli --version`

### 方式二：使用 `pip`

```bash
pip install "git+https://github.com/lidongjun2004/ldj-cli.git#subdirectory=buaa-cli"
buaa-cli --version
```

### 可选：启用课堂 PPT 去重与 `.pptx` 导出

如需使用 `buaa-cli classroom ppt --dedup --export-pptx`，安装时带上 `[ppt]` 扩展（包含 `Pillow` 和 `python-pptx`）：

```bash
uv tool install --with Pillow --with python-pptx "git+https://github.com/lidongjun2004/ldj-cli.git#subdirectory=buaa-cli"
# 或 pip：
pip install "buaa-cli[ppt] @ git+https://github.com/lidongjun2004/ldj-cli.git#subdirectory=buaa-cli"
```

---

## 两步上手

### 第一步：登录北航统一身份认证

```bash
buaa-cli auth login
```

命令会拉起本机 Chrome 或 Edge 的独立登录窗口打开北航统一身份认证页。你在窗口里亲手扫码或输入密码登录后，工具会自动捕获直连 `CASTGC` 与 `d.buaa.edu.cn` WebVPN 双票并写入本地 `~/.config/buaa-cli/session.json`（无需手动开 F12 复制 Cookie）。

- 如果只需要直连（不激活 WebVPN）：`buaa-cli auth login --direct-only`
- 如果没有图形界面，想在终端无头登录（密码经 stdin 传入，不留命令历史）：
  ```bash
  printf '%s' "$BUAA_PASSWORD" | buaa-cli auth login --username <你的学号> --password-stdin --save-credentials
  ```
- 查看当前登录态与权限（绝不输出明文 Cookie 或密码）：
  ```bash
  buaa-cli auth status
  ```

### 第二步：试试最常用的几条命令

```bash
# 1. 一键查看今日校园摘要（课表、考试、作业、评教、余额、打卡）
buaa-cli digest

# 2. 导出本学期课表为 .ics，双击导入 Apple / Google / Outlook 日历
buaa-cli schedule term --export-ics ~/buaa-schedule.ics

# 3. 查询全部历史成绩并计算北航 4.0 加权均分与 GPA（也可加 --term 2025-2026-2 查单学期）
buaa-cli grades list

# 4. 查看校园卡余额、网费、未读邮件、待还图书和云盘空间
buaa-cli portal metrics

# 5. 查询空教室、近期考场、待评教课程
buaa-cli rooms free --campus shahe
buaa-cli exams list
buaa-cli eval status

# 6. 免登也能用：查校车时刻、北航新闻、公开电表楼栋
buaa-cli bus schedule --direction s2x
buaa-cli notices list --source news --limit 5
buaa-cli dorm electricity --list-buildings
```

> 所有命令都支持追加 `--json` 输出标准 JSON（适合脚本、Raycast、快捷指令或 AI Agent 调用）。

---

## 安全与边界承诺

1. **纯本地运行**：`buaa-cli` 只直接访问北航官方域名（`*.buaa.edu.cn`），不经过任何第三方中转服务器，不上传或统计任何个人信息。
2. **本地凭证保护**：会话与配置保存在 `~/.config/buaa-cli/`（macOS / Linux 下目录 `0700`、文件 `0600`）；`--save-credentials` 在 macOS 优先存入系统 Keychain，其余系统使用本地加密文件保存；全程保持 TLS 证书严格校验（通过 `truststore` 接入系统根证书库）。
3. **写操作强制护栏**：所有会修改远端状态的命令（选/退课、博雅选/退、评教提交、图书馆订座/取消、场馆预约/取消、云盘建目录/上传、SPOC 交作业、校园网上下线、注销会话）默认**不会直接执行**，缺省返回退出码 `2`：
   ```bash
   # 先 --dry-run 预览目标与请求内容（零网络写入）
   buaa-cli boya enroll 12345 --dry-run
   # 确认无误后再加 --yes 执行
   buaa-cli boya enroll 12345 --yes
   ```
4. **明确不做的违规能力**：不提供虚假 GPS 自动跑阳光打卡（TD）、不提供伪造定位课堂代签、不提供校车挂机抢票。`iclass`、`ygdk`、`bus` 严格限定为只读查询与进度提醒。

---

## 常用命令速查

| 分类 | 常用命令示例 | 说明 |
| --- | --- | --- |
| 自检与早晚报 | `buaa-cli doctor --offline` / `buaa-cli digest` | 检查本机环境与权限 / 汇总当日校园状态 |
| 认证 | `buaa-cli auth login` / `status` / `logout --yes` | 浏览器弹窗或无头登录 / 查看状态 / 注销 |
| 融合门户 | `buaa-cli portal metrics` | 校园卡、网费、未读邮件、待还图书、云盘剩余 |
| 课表与导出 | `buaa-cli schedule today` / `week` / `term --export-ics out.ics` | 本科教务课表（`--graduate` 预留研究生入口） |
| 考场与成绩 | `buaa-cli exams list` / `buaa-cli grades list [--term 2025-2026-2]` | 考场地点座号 / 全量或单学期成绩与 GPA |
| 培养方案 | `buaa-cli program progress` | 培养方案总学分与修读完成率 |
| 空教室 | `buaa-cli rooms free --campus shahe\|xueyuanlu\|hangzhou` | 按校区和日期查空闲教室 |
| 教学评教 | `buaa-cli eval status` / `list` / `submit --task-id ... --questionnaire-id ... --course ... --teacher ... --level perfect --comment "..." --yes` | 查待评课程与教师工号 / 提交评教（满分或不合格需 10–200 字评语） |
| 本科选课 | `buaa-cli xk list` / `search --keyword 算法` / `select` / `drop` | 查已选、检索与受控选/退课 |
| 智学北航 SPOC | `buaa-cli spoc courses` / `homework --pending` / `materials --course-id <id>` / `download` / `submit` | 课程、待交作业、课件下载与提交 |
| 希冀作业 | `buaa-cli judge courses` / `homework [--pending]` | 校外自动走 WebVPN 拉取课程与作业 |
| 北航课堂 | `buaa-cli classroom search --title 线代` / `detail --course-id <id>` / `stream --course-id <id> --sub-id <id>` / `transcript` / `ppt --dedup --export-pptx out.pptx` | 直播/回放检索、流地址、逐字稿 Markdown 与去重 PPT |
| 博雅课程 | `buaa-cli boya list` / `mine` / `stats` / `enroll <id>` / `drop <id>` | 博雅列表、已选、分类统计与选/退 |
| 图书馆 | `buaa-cli library loans` / `seats [--area-id <id>]` / `reserve` / `cancel` | 在借图书、馆区余座与座位预约 |
| 场馆与研讨室 | `buaa-cli venue list` / `slots --site-id <id>` / `book` / `cancel` | 研讨室/场馆站点、时段与预约 |
| 网上财务 | `buaa-cli finance incomes [--only-new]` / `reimbursements` | 校外自动走 WebVPN 查学生收入与报销记录 |
| 北航云盘 | `buaa-cli bhpan ls [docid]` / `stat <docid>` / `download` / `mkdir` / `upload` | AnyShare 7 直连列目录、统计、下载与上传 |
| 宿舍与电费 | `buaa-cli dorm info` / `dorm electricity --list-buildings` / `dorm electricity --meter-id <id>` | 查询本人宿舍绑定与宿舍电表剩余电量 |
| 智慧教室（只读） | `buaa-cli iclass today` | 查今日智慧教室课表与已签/未签状态 |
| 阳光打卡（只读） | `buaa-cli ygdk overview` / `records` | 查本学期阳光打卡进度与历史记录 |
| 公告与校车 | `buaa-cli notices list --source news\|jiaowu` / `buaa-cli bus schedule --direction s2x\|x2s` | 新闻网/教务部公告（免登）与校车时刻参考 |
| 校园网网关 | `buaa-cli gateway status` / `login` / `logout` | 仅校内有效：深澜 SRun 网关查询与认证 |

需要查看任意子命令的详细参数，直接加 `--help`，例如 `buaa-cli classroom ppt --help`。

---

## 常见问题（FAQ）

1. **在宿舍外 / 家里连不上希冀、财务、智慧教室、教务部公告怎么办？**
   - 直接运行一次 `buaa-cli auth login`（不要加 `--direct-only`），在弹窗里完成登录后会自动拿到 WebVPN 票据；之后 `--route auto`（默认）会自动把校内主机切到 `d.buaa.edu.cn` WebVPN。
2. **Windows 上提示“未找到浏览器”或弹窗打不开？**
   - Windows 会自动查找标准安装目录下的 Chrome、Edge 和 Brave。如果你装在自定义目录，可用 `--browser "D:\Chrome\chrome.exe"` 或设置环境变量 `BUAA_CLI_BROWSER` 指定路径；也可以改用无头账密登录。
3. **无头登录遇到图形验证码怎么办？**
   - 终端无头登录不会绕过验证码，遇到时会返回退出码 `4` 并提示切换 `buaa-cli auth login` 浏览器弹窗手动完成验证。
4. **如何更新到最新版本？**
   - 用 `uv` 安装的同学执行：`uv tool upgrade buaa-cli` 或重新运行 `uv tool install --force "git+https://github.com/lidongjun2004/ldj-cli.git#subdirectory=buaa-cli"`。
   - 用 `pip` 安装的同学执行：`pip install --upgrade --force-reinstall "git+https://github.com/lidongjun2004/ldj-cli.git#subdirectory=buaa-cli"`。

---

## 协议验证状态与技术细节

> 2026-12-29 已基于真实双槽登录态（直连 `CASTGC` + `d.buaa.edu.cn` WebVPN）完成全部只读接口及教学评教提交流程的真机校准与回归测试；其余写操作、研究生 `--graduate` 及校内网关分支已按开源协议对齐并通过离线单元测试。

| 模块 | 子命令 | 读写属性 | 校外直连 | 协议验证层级 |
| --- | --- | --- | --- | --- |
| 自检与摘要 | `doctor`、`digest` | 只读 | 是（内网项自动 WebVPN） | `live-verified` |
| 认证 | `auth login / status / logout` | 读写（本地） | 是 | `live-verified`（双槽 CDP 弹窗与无头表单） |
| 宿舍电表 | `dorm electricity`、`dorm info` | 只读 | 是 | `live-verified`（电表目录/读数与 `gy` 本人绑定） |
| 公开公告 | `notices list` | 只读 | `news` 是；`jiaowu` 自动 WebVPN | `live-verified`（`news` + `jiaowu` 双源） |
| 校车时刻 | `bus schedule` | 只读 | 是（离线参考表） | `live-verified`（内置通勤参考表） |
| 门户指标 | `portal metrics` | 只读 | 是 | `live-verified`（身份 + 5 项余额/计数） |
| 课表/考场/成绩/培养方案/空教室 | `schedule`（含 `--export-ics`）、`exams`、`grades`、`program`、`rooms` | 只读 | 是 | 本科 `byxt` 与空教室 `live-verified`；`--graduate` `protocol-aligned-pending-auth-test` |
| 选课 | `xk list / search / select / drop` | 读写（护栏） | 是 | 非选课轮次提示 `live-verified`；选/退写操作 `protocol-aligned-pending-auth-test` |
| 评教 | `eval status / list / submit` | 读写（护栏） | 是 | `live-verified`（含教师工号/姓名与实机提交） |
| 智学北航 SPOC | `spoc courses / homework / materials / download / submit` | 读写（护栏） | 是 | 只读查询 `live-verified`；`submit` `protocol-aligned-pending-auth-test` |
| 希冀作业 | `judge courses / homework` | 只读 | 否（自动 WebVPN） | `live-verified` |
| 课堂录播与 PPT | `classroom search / detail / stream / transcript / ppt` | 只读 + 本地导出 | 是 | `search` / `detail` / `stream` / `transcript` `live-verified`；PPT 导出离线单测覆盖 |
| 博雅课程 | `boya list / mine / stats / enroll / drop` | 读写（护栏） | 是 | 只读查询 `live-verified`；选/退写操作 `protocol-aligned-pending-auth-test` |
| 图书馆 | `library loans / seats / reserve / cancel` | 读写（护栏） | 是（`loans` 直连） | 只读查询 `live-verified`；订座写操作 `protocol-aligned-pending-auth-test` |
| 场馆与研讨室 | `venue list / slots / book / cancel` | 读写（护栏） | 是 | `list` / `slots` `live-verified`；预约写操作 `protocol-aligned-pending-auth-test` |
| 财务收入/报销 | `finance incomes / reimbursements` | 只读 | 否（自动 WebVPN） | `live-verified`（学生收入 + 对私报销） |
| 北航云盘 | `bhpan ls / stat / download / upload / mkdir` | 读写（护栏） | 是（`DIRECT_ONLY`） | `ls` / `stat` `live-verified`；上传/建目录 `protocol-aligned-pending-auth-test` |
| 校园网 SRun | `gateway status / login / logout` | 读写（护栏） | 仅校内 | `protocol-aligned-pending-auth-test` |
| 智慧教室 | `iclass today` | 严格只读 | 否（自动 WebVPN） | `live-verified` |
| 阳光打卡 | `ygdk overview / records` | 严格只读 | 是 | `live-verified` |

### JSON 输出契约与退出码

`--json` 放在子命令前后均可：

```json
{
  "ok": true,
  "command": "doctor",
  "data": {},
  "warnings": []
}
```

退出码：`0` 成功，`1` 一般/网络/上游错误，`2` 参数错误或写操作缺 `--yes`，`3` 未登录或会话过期，`4` 需校内网/WebVPN 或触发图形验证码。

### 本地开发

```bash
git clone https://github.com/lidongjun2004/ldj-cli.git
cd ldj-cli/buaa-cli
uv sync --group dev
uv run ruff check .
uv run pytest
```

## 许可

MIT License.
