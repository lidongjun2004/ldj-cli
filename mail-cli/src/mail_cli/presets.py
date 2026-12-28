"""Built-in IMAP/SMTP server presets and web authorization guides for common mail providers."""

from __future__ import annotations

from dataclasses import dataclass

from mail_cli.errors import ConfigError
from mail_cli.models import AccountConfig

SMTP_SECURITIES = ("ssl", "starttls", "none")


@dataclass(frozen=True, slots=True)
class ImapPreset:
    """Connection defaults, special-use folder hints, and web setup guidance for an IMAP/SMTP provider."""

    name: str
    host: str
    port: int = 993
    use_ssl: bool = True
    send_id: bool = False
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_security: str = "ssl"  # "ssl" | "starttls" | "none"
    drafts_folders: tuple[str, ...] = ("Drafts", "草稿箱", "Draft")
    sent_folders: tuple[str, ...] = ("Sent", "Sent Messages", "Sent Items", "已发送")
    trash_folders: tuple[str, ...] = ("Deleted Messages", "Deleted", "Trash", "已删除", "废纸篓")
    archive_folders: tuple[str, ...] = ("Archive", "归档", "已归档")
    note: str = ""
    web_url: str = ""
    secret_label: str = "IMAP 客户端授权码 / 专用密码"
    auth_steps: tuple[str, ...] = ()
    strip_internal_spaces: bool = False


IMAP_PRESETS: dict[str, ImapPreset] = {
    "163": ImapPreset(
        name="163",
        host="imap.163.com",
        port=993,
        use_ssl=True,
        send_id=True,
        smtp_host="smtp.163.com",
        smtp_port=465,
        smtp_security="ssl",
        drafts_folders=("草稿箱", "Drafts"),
        sent_folders=("已发送", "Sent Messages", "Sent"),
        trash_folders=("已删除", "Deleted Messages", "Trash"),
        archive_folders=("Archive", "归档", "已归档"),
        note="NetEase 163 Mail requires IMAP/SMTP authorization code and RFC 2971 ID command.",
        web_url="https://mail.163.com/",
        secret_label="网易 163 16 位 IMAP 授权密码（非网页登录密码）",
        auth_steps=(
            "1. 登录网页版 https://mail.163.com/，点顶部「设置」→「POP3/SMTP/IMAP」开启「IMAP/SMTP 服务」",
            "2. 点「新增授权密码」完成短信验证，复制生成的 16 位授权密码粘贴到下方",
        ),
    ),
    "126": ImapPreset(
        name="126",
        host="imap.126.com",
        port=993,
        use_ssl=True,
        send_id=True,
        smtp_host="smtp.126.com",
        smtp_port=465,
        smtp_security="ssl",
        drafts_folders=("草稿箱", "Drafts"),
        sent_folders=("已发送", "Sent Messages", "Sent"),
        trash_folders=("已删除", "Deleted Messages", "Trash"),
        archive_folders=("Archive", "归档", "已归档"),
        note="NetEase 126 Mail requires IMAP/SMTP authorization code and RFC 2971 ID command.",
        web_url="https://mail.126.com/",
        secret_label="网易 126 16 位 IMAP 授权密码（非网页登录密码）",
        auth_steps=(
            "1. 登录网页版 https://mail.126.com/，点顶部「设置」→「POP3/SMTP/IMAP」开启「IMAP/SMTP 服务」",
            "2. 点「新增授权密码」完成短信验证，复制生成的 16 位授权密码粘贴到下方",
        ),
    ),
    "gmail": ImapPreset(
        name="gmail",
        host="imap.gmail.com",
        port=993,
        use_ssl=True,
        send_id=False,
        smtp_host="smtp.gmail.com",
        smtp_port=465,
        smtp_security="ssl",
        drafts_folders=("[Gmail]/Drafts", "Drafts"),
        sent_folders=("[Gmail]/Sent Mail", "Sent"),
        trash_folders=("[Gmail]/Trash", "Trash"),
        archive_folders=("[Gmail]/All Mail", "Archive"),
        note="Gmail IMAP/SMTP requires 2-Step Verification and an App Password.",
        web_url="https://myaccount.google.com/apppasswords",
        secret_label="Gmail 16 位应用专用密码（非 Google 账号密码）",
        auth_steps=(
            "1. 在常用浏览器打开 https://myaccount.google.com/apppasswords（需先开启 Google 两步验证）",
            "2. 输入应用名（如 mail-cli）生成 16 位应用专用密码并复制粘贴到下方（空格会自动忽略）",
        ),
        strip_internal_spaces=True,
    ),
    "qq": ImapPreset(
        name="qq",
        host="imap.qq.com",
        port=993,
        use_ssl=True,
        send_id=False,
        smtp_host="smtp.qq.com",
        smtp_port=465,
        smtp_security="ssl",
        drafts_folders=("Drafts", "草稿箱"),
        sent_folders=("Sent Messages", "已发送", "Sent"),
        trash_folders=("Deleted Messages", "已删除", "Trash"),
        archive_folders=("Archive", "归档"),
        note="QQ Mail requires IMAP/SMTP enabled and a 16-character authorization code.",
        web_url="https://mail.qq.com/",
        secret_label="QQ 邮箱 16 位 IMAP 授权码（非 QQ 登录密码）",
        auth_steps=(
            "1. 登录网页版 https://mail.qq.com/，点顶部「设置」→「账号」找到「POP3/IMAP/SMTP 服务」",
            "2. 开启「IMAP/SMTP 服务」并按提示生成 16 位授权码，复制粘贴到下方",
        ),
    ),
    "buaa": ImapPreset(
        name="buaa",
        host="mail.buaa.edu.cn",
        port=993,
        use_ssl=True,
        send_id=True,
        smtp_host="mail.buaa.edu.cn",
        smtp_port=465,
        smtp_security="ssl",
        drafts_folders=("Drafts", "草稿箱"),
        sent_folders=("Sent", "已发送", "Sent Items"),
        trash_folders=("Trash", "已删除", "Deleted Messages"),
        archive_folders=("Archive", "归档", "已归档"),
        note="BUAA Coremail IMAP/SMTP SSL endpoint; requires 客户端专用密码 after 2FA is enabled.",
        web_url="https://mail.buaa.edu.cn/",
        secret_label="北航邮箱客户端专用密码（非网页登录密码）",
        auth_steps=(
            "1. 登录网页版 https://mail.buaa.edu.cn/，点左下角「设置（齿轮）」→「安全设置」→「客户端专用密码」",
            "2. 点「生成专用密码」填备注名（如 mail-cli），点击「复制」后粘贴到下方（仅显示一次）",
        ),
    ),
    "outlook": ImapPreset(
        name="outlook",
        host="outlook.office365.com",
        port=993,
        use_ssl=True,
        send_id=False,
        smtp_host="smtp.office365.com",
        smtp_port=587,
        smtp_security="starttls",
        drafts_folders=("Drafts", "草稿"),
        sent_folders=("Sent", "Sent Items", "已发送邮件"),
        trash_folders=("Deleted", "Deleted Items", "Trash", "已删除邮件"),
        archive_folders=("Archive", "存档", "归档"),
        note="Outlook / M365 SMTP STARTTLS endpoint (port 587). Personal Outlook accounts typically require OAuth2 / msgraph.",
        web_url="https://outlook.live.com/mail/0/options/mail/accounts",
        secret_label="Outlook 应用密码 / SMTP AUTH 凭证",
        auth_steps=(
            "1. Outlook 个人账号建议优先使用 --provider msgraph（Microsoft Graph OAuth2）",
            "2. 若组织已开启 SMTP AUTH，可在账户安全设置中获取应用密码并输入到下方",
        ),
    ),
    "custom": ImapPreset(
        name="custom",
        host="",
        port=993,
        use_ssl=True,
        send_id=False,
        smtp_host="",
        smtp_port=465,
        smtp_security="ssl",
        note="Custom IMAP/SMTP server; pass --imap-host and optional --smtp-host/--smtp-port/--smtp-security.",
        web_url="",
        secret_label="IMAP 客户端专用密码 / 授权码",
        auth_steps=(
            "请确认已在邮箱网页端开启 IMAP/SMTP 服务，并使用服务商要求的客户端专用密码或授权码。",
        ),
    ),
}


def get_imap_preset(name: str) -> ImapPreset:
    """Return preset by case-insensitive key."""
    key = name.strip().lower()
    if key not in IMAP_PRESETS:
        supported = ", ".join(sorted(IMAP_PRESETS))
        raise ValueError(f"Unknown IMAP preset {name!r}. Supported presets: {supported}")
    return IMAP_PRESETS[key]


def get_preset_for_account(preset_name: str | None, imap_host: str | None = None) -> ImapPreset | None:
    """Resolve preset by explicit name or by matching known IMAP hostnames."""
    if preset_name:
        key = preset_name.strip().lower()
        if key in IMAP_PRESETS:
            return IMAP_PRESETS[key]
    if imap_host:
        host_lower = imap_host.strip().lower()
        for preset in IMAP_PRESETS.values():
            if preset.host and preset.host.lower() == host_lower:
                return preset
    return None


def resolve_smtp_settings(account: AccountConfig) -> tuple[str, int, str]:
    """Resolve effective (smtp_host, smtp_port, smtp_security) for an account.

    Explicit values on AccountConfig always win; missing fields smoothly fall back to preset
    defaults or imap_host derivation so existing accounts.json files keep working unchanged.
    """
    preset = get_preset_for_account(account.preset, account.imap_host)
    if preset is None and account.provider == "msgraph":
        preset = IMAP_PRESETS["outlook"]

    host = (account.smtp_host or "").strip()
    if not host and preset and preset.smtp_host:
        host = preset.smtp_host
    if not host and account.imap_host:
        imap_h = account.imap_host.strip()
        if imap_h.lower().startswith("imap."):
            host = "smtp." + imap_h[5:]
        else:
            host = imap_h

    if not host:
        raise ConfigError(
            f"Account {account.name!r} has no SMTP host configured. "
            "Re-add with --smtp-host <host> or use a built-in preset."
        )

    security = (account.smtp_security or (preset.smtp_security if preset else "ssl")).strip().lower()
    if security not in SMTP_SECURITIES:
        raise ConfigError(
            f"Unsupported smtp_security {security!r} for account {account.name!r}. "
            f"Expected one of: {', '.join(SMTP_SECURITIES)}."
        )

    if account.smtp_port is not None:
        port = int(account.smtp_port)
    elif preset and preset.smtp_host and preset.smtp_security == security:
        port = preset.smtp_port
    else:
        port = 465 if security == "ssl" else (587 if security == "starttls" else 25)

    return host, port, security
