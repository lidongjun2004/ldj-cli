"""Custom exception hierarchy for zhihu-cli.

Every error carries a stable machine-readable `code` plus an `exit_code`, so
`--json` consumers and shell scripts can branch on failures without parsing
human text.
"""

from __future__ import annotations

from typing import Any


class ZhihuCLIError(Exception):
    """Base error for zhihu-cli operations."""

    code: str = "ZHIHU_CLI_ERROR"
    exit_code: int = 1

    def __init__(self, message: str, *, code: str | None = None, hint: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code
        self.hint = hint

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": str(self)}
        if self.hint:
            payload["hint"] = self.hint
        return payload


class ConfigError(ZhihuCLIError):
    """Local configuration or credential storage error."""

    code = "CONFIG_ERROR"


class InvalidArgumentError(ZhihuCLIError):
    """CLI argument cannot be interpreted (bad ID, URL or range)."""

    code = "INVALID_ARGUMENT"


class AuthRequiredError(ZhihuCLIError):
    """No Zhihu login cookie is configured, but the endpoint needs one."""

    code = "AUTH_REQUIRED"
    exit_code = 3


class AuthExpiredError(ZhihuCLIError):
    """A login cookie is configured but Zhihu rejected it."""

    code = "AUTH_EXPIRED"
    exit_code = 3


class RiskControlError(ZhihuCLIError):
    """Zhihu anti-bot / signature / security verification blocked the request."""

    code = "RISK_CONTROL"
    exit_code = 4


class BrowserNotFoundError(ZhihuCLIError):
    """No Chromium-family browser is installed, or the given path is unusable."""

    code = "BROWSER_NOT_FOUND"


class BrowserLoginError(ZhihuCLIError):
    """The temporary browser login session failed (launch, DevTools, cookies)."""

    code = "BROWSER_LOGIN_FAILED"


class LoginTimeoutError(ZhihuCLIError):
    """The sign-in was not finished before the timeout elapsed."""

    code = "LOGIN_TIMEOUT"


class NotFoundError(ZhihuCLIError):
    """Requested question, answer, article or collection does not exist."""

    code = "NOT_FOUND"


class NetworkError(ZhihuCLIError):
    """Transport-level failure (DNS, TLS, timeout, connection reset)."""

    code = "NETWORK_ERROR"


class ApiError(ZhihuCLIError):
    """Zhihu returned an unexpected or unparsable response."""

    code = "API_ERROR"


class ConfirmationRequiredError(ZhihuCLIError):
    """Write command invoked without --dry-run or explicit --yes."""

    code = "CONFIRMATION_REQUIRED"


class RateLimitError(ZhihuCLIError):
    """Local write rate-limit guard blocked a too-frequent write action."""

    code = "RATE_LIMITED"
    exit_code = 4


class BrowserWriteError(ZhihuCLIError):
    """Controlled browser CDP write flow failed (navigation, editor, submit)."""

    code = "BROWSER_WRITE_FAILED"
