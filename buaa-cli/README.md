# buaa-cli

北航校园系统命令行工具（Python 3.11+ / `uv`），支持双模登录、Direct / Wengine WebVPN 自动路由、统一 `--json` 输出契约与写操作安全护栏。

## 特性与边界

- **双模认证（`buaa-cli auth`）**
  - **浏览器弹窗（默认推荐）**：纯标准库调用本机 Chrome/Edge Browser-level CDP，在隔离 profile 中打开 `sso.buaa.edu.cn/login?service=...d.buaa.edu.cn/login?cas_login=true`（或 `--direct-only` 仅开 `sso.buaa.edu.cn/login`），亲手扫码或过验证码后自动提取 `HttpOnly` 的 `CASTGC` 与 `wengine_vpn_ticketd_buaa_edu_cn`，`0600` 原子写入 `~/.config/buaa-cli/session.json`。
  - **终端无头 SSO 登录**：支持 `buaa-cli auth login --username <学号> --password-stdin [--save-credentials]`；遇到图形验证码自动停止并提示回退浏览器弹窗；可选把凭据存入 macOS Keychain 或 `0600` 本地加密文件，实现 `CASTGC` 过期后的静默续票。
- **双槽 CookieJar 与智能路由（`--route auto|direct|webvpn`）**
  - `direct` 与 `webvpn` 会话严格隔离，避免网关 Cookie 污染直连业务。
  - 基于 `truststore` 接入操作系统根证书信任库，修复 `d.buaa.edu.cn` 与 `bhpan.buaa.edu.cn` 缺少 `GlobalSign Root R46` 中间证书链的问题，全程保持 TLS 校验开启。
  - `bhpan.buaa.edu.cn`、`space.lib.buaa.edu.cn`、`shsd.buaa.edu.cn`、`xylktsd.buaa.edu.cn`、`news.buaa.edu.cn`、`gw.buaa.edu.cn` 锁定为 `DIRECT_ONLY`；`judge.buaa.edu.cn`、`icw.buaa.edu.cn`、`chaxun.icw.buaa.edu.cn`、`iclass.buaa.edu.cn`、`jiaowu.buaa.edu.cn` 在校外 `auto` 模式下自动走 `d.buaa.edu.cn` Wengine WebVPN（AES-128-CFB）。
- **写操作安全护栏**
  - 所有变更远端或本地状态的写命令（选/退课、博雅选/退、评教提交、图书馆订座/取消、场馆预约/取消、云盘建目录/上传、SPOC 交作业、校园网上下线、注销会话）均强制提供 `--dry-run`（仅打印将要执行的请求与目标摘要）和 `--yes`（显式确认），缺省拦截并返回退出码 `2`。
- **明确不做的违规能力**
  - 不实现虚假 GPS 轨迹自动跑 TD、伪造定位课堂代签或校车挂机抢票；`iclass`、`ygdk`、`bus` 严格限定为只读查询与进度提醒。

## 安装

需要 Python 3.11+ 与 [`uv`](https://docs.astral.sh/uv/)：

```bash
uv sync --group dev
uv tool install --editable --force .
buaa-cli --version
```

如需启用课堂 PPT 视觉相似度去重与 `.pptx` 导出，可安装可选依赖组 `[ppt]`：

```bash
uv pip install -e ".[ppt]"
```

## 快速开始

```bash
# 1. 本地自检
buaa-cli doctor --offline --json

# 2. 免登查询公开电表楼栋 / 公开公告 / 校车时刻
buaa-cli dorm electricity --list-buildings --json
buaa-cli notices list --source news --limit 5
buaa-cli bus schedule --direction s2x

# 3. 浏览器弹窗登录（同时拿 CASTGC 与 WebVPN 票据）
buaa-cli auth login

# 或：无头 SSO 账密登录（密码走 stdin，不留 shell 历史）
printf '%s' "$BUAA_PASSWORD" | buaa-cli auth login --username <学号> --password-stdin --save-credentials

# 4. 一键聚合早晚报快照
buaa-cli digest --json

# 5. 写操作先预览，确认后再加 --yes 执行
buaa-cli boya enroll 12345 --dry-run
buaa-cli boya enroll 12345 --yes
```

## 命令与协议验证层级

> 诚实标注：当前代码按 2026-12 活跃开源协议（`BUAASubnet/UBAA`、`fontlos/buaa-api`、`CoolwindHF/Auto-BUAA-icw`、`xdedss/dist_bhpan`、`JUANWANG-BUAA/ginkgo` 及独立重写的 `classroom.msa` 协议）实现并通过全套合成单元测试。需要登录态的业务端点标为 `protocol-aligned-pending-auth-test`，待本机亲手登录后逐项回归实测字段。

| 模块 | 子命令 | 读写属性 | 校外直连 | 协议验证层级 |
| --- | --- | --- | --- | --- |
| 自检与摘要 | `doctor`、`digest` | 只读 | 是 | `live-verified`（离线/公网探测） |
| 认证 | `auth login / status / logout` | 读写（本地） | 是 | `live-verified`（SSO 表单探测） |
| 宿舍电表 | `dorm electricity`、`dorm info` | 只读 | 是 | 电表 `live-verified`；`gy` 绑定 `protocol-aligned-pending-auth-test` |
| 公开公告 | `notices list` | 只读 | `news` 是；`jiaowu` 需校内/WebVPN | `live-verified` |
| 校车时刻 | `bus schedule` | 只读 | 是（离线参考表） | `live-verified`（内置通勤参考表） |
| 门户指标 | `portal metrics` | 只读 | 是 | `protocol-aligned-pending-auth-test` |
| 课表/考场/成绩/培养方案/空教室 | `schedule`（含 `--export-ics`）、`exams`、`grades`、`program`、`rooms` | 只读 | 是 | `protocol-aligned-pending-auth-test` |
| 选课 | `xk list / search / select / drop` | 读写（护栏） | 是 | `protocol-aligned-pending-auth-test` |
| 评教 | `eval status / list / submit` | 读写（护栏） | 是 | `protocol-aligned-pending-auth-test` |
| 智学北航 SPOC | `spoc courses / homework / materials / download / submit` | 读写（护栏） | 是 | `protocol-aligned-pending-auth-test` |
| 希冀作业 | `judge courses / homework` | 只读 | 否（自动 WebVPN） | `protocol-aligned-pending-auth-test` |
| 课堂录播与 PPT | `classroom search / detail / stream / transcript / ppt` | 只读 + 本地导出 | 是 | `protocol-aligned-pending-auth-test` |
| 博雅课程 | `boya list / mine / stats / enroll / drop` | 读写（护栏） | 是 | `protocol-aligned-pending-auth-test` |
| 图书馆 | `library loans / seats / reserve / cancel` | 读写（护栏） | 是（`loans` 直连） | `protocol-aligned-pending-auth-test` |
| 场馆与研讨室 | `venue list / slots / book / cancel` | 读写（护栏） | 是 | `protocol-aligned-pending-auth-test` |
| 财务收入/报销 | `finance incomes / reimbursements` | 只读 | 否（自动 WebVPN） | `protocol-aligned-pending-auth-test` |
| 北航云盘 | `bhpan ls / stat / download / upload / mkdir` | 读写（护栏） | 是（`DIRECT_ONLY`） | `protocol-aligned-pending-auth-test` |
| 校园网 SRun | `gateway status / login / logout` | 读写（护栏） | 仅校内 | `protocol-aligned-pending-auth-test` |
| 智慧教室 | `iclass today` | 严格只读 | 否（自动 WebVPN） | `protocol-aligned-pending-auth-test` |
| 阳光打卡 | `ygdk overview / records` | 严格只读 | 是 | `protocol-aligned-pending-auth-test` |

## JSON 契约与退出码

`--json` 放在子命令前后均生效：

```json
{
  "ok": true,
  "command": "doctor",
  "data": {},
  "warnings": []
}
```

退出码：`0` 成功，`1` 一般/网络/上游错误，`2` 参数错误或写操作缺 `--yes`，`3` 未登录或会话过期，`4` 需校内网/WebVPN 或触发图形验证码。

## 许可

MIT License.
