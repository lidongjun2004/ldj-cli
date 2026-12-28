"""Diagnostics (`buaa-cli doctor [--offline]`) for config, TLS, browser and reachability."""

from __future__ import annotations

import importlib.util
import platform
import sys
from typing import Any

from buaa_cli import __version__
from buaa_cli.auth import detect_browser, probe_sso_endpoint
from buaa_cli.config import ConfigStore
from buaa_cli.errors import BrowserNotFoundError
from buaa_cli.transport import build_ssl_context, probe_url

PROBE_TARGETS = (
    ("sso", "https://sso.buaa.edu.cn/login"),
    ("webvpn", "https://d.buaa.edu.cn/login?cas_login=true"),
    ("byxt", "https://byxt.buaa.edu.cn/jwapp/sys/homeapp/index.do?contextPath=/jwapp"),
    ("spoc", "https://spoc.buaa.edu.cn/spocnewht/cas"),
    ("shsd", "https://shsd.buaa.edu.cn/PubBuaa"),
    ("bhpan", "https://bhpan.buaa.edu.cn/"),
)


def run_doctor(store: ConfigStore, *, offline: bool = False) -> dict[str, Any]:
    """Run local environment, permissions, TLS, browser and optional network checks."""
    session = store.load_session()
    perms = store.check_permissions()
    perms_ok = all(item.get("ok", False) for item in perms)

    # TLS check (truststore)
    tls_ok = False
    tls_error: str | None = None
    try:
        ctx = build_ssl_context()
        tls_ok = bool(ctx.check_hostname)
    except Exception as exc:
        tls_error = str(exc)

    # Browser detection
    browser_path: str | None = None
    browser_error: str | None = None
    try:
        browser_path = detect_browser()
    except BrowserNotFoundError as exc:
        browser_error = str(exc)

    # Optional extras
    optional_deps = {
        "Pillow": importlib.util.find_spec("PIL") is not None,
        "python-pptx": importlib.util.find_spec("pptx") is not None,
    }

    network_checks: dict[str, Any] = {}
    if not offline:
        network_checks["sso_form"] = probe_sso_endpoint()
        for key, url in PROBE_TARGETS:
            network_checks[key] = probe_url(url)

    warnings = list(store.warnings)
    if not perms_ok:
        warnings.append("部分配置目录或凭证文件权限偏宽，建议修复为 0700 / 0600。")
    if not optional_deps["Pillow"] or not optional_deps["python-pptx"]:
        warnings.append("可选依赖 [ppt]（Pillow / python-pptx）未安装；课堂 PPT 去重与 .pptx 导出将优雅降级。")

    return {
        "version": __version__,
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "offline": offline,
        "config_dir": str(store.config_dir),
        "permissions_ok": perms_ok,
        "permissions": perms,
        "tls": {
            "backend": "truststore",
            "verify_enabled": tls_ok,
            "error": tls_error,
        },
        "browser": {
            "available": browser_path is not None,
            "path": browser_path,
            "error": browser_error,
        },
        "optional_dependencies": optional_deps,
        "session": session.masked(),
        "saved_credentials": store.has_saved_credentials(),
        "network": network_checks if not offline else {"skipped": True},
        "warnings": warnings,
        "healthy": perms_ok and tls_ok,
    }
