"""Custom exception hierarchy and exit codes for buaa-cli.

Exit code contract (aligned with the personal CLI suite):
- 0: success
- 1: general / network / upstream error
- 2: invalid CLI argument or missing write confirmation guard
- 3: authentication required or session expired
- 4: campus network / WebVPN required or captcha / risk-control challenge
"""

from __future__ import annotations

from typing import Any


class BuaaCLIError(Exception):
    """Base error with stable machine-readable code and exit code."""

    code: str = "BUAA_CLI_ERROR"
    exit_code: int = 1

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        hint: str | None = None,
        exit_code: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code
        if exit_code is not None:
            self.exit_code = exit_code
        self.hint = hint
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": str(self)}
        if self.hint:
            payload["hint"] = self.hint
        if self.details:
            payload["details"] = self.details
        return payload


class ConfigError(BuaaCLIError):
    """Local configuration, permission or credential storage error."""

    code = "CONFIG_ERROR"
    exit_code = 1


class InvalidArgumentError(BuaaCLIError):
    """Invalid CLI argument, date, term code or target identifier."""

    code = "INVALID_ARGUMENT"
    exit_code = 2


class WriteConfirmationError(BuaaCLIError):
    """Write operation invoked without --yes (or --dry-run preview)."""

    code = "CONFIRMATION_REQUIRED"
    exit_code = 2


class AuthRequiredError(BuaaCLIError):
    """No valid BUAA session exists for an authenticated endpoint."""

    code = "AUTH_REQUIRED"
    exit_code = 3


class AuthExpiredError(BuaaCLIError):
    """Stored session was rejected by CAS or upstream service."""

    code = "AUTH_EXPIRED"
    exit_code = 3


class VpnRequiredError(BuaaCLIError):
    """Endpoint requires campus network or WebVPN session."""

    code = "VPN_REQUIRED"
    exit_code = 4


class RiskControlError(BuaaCLIError):
    """Captcha, slider verification or anti-automation challenge triggered."""

    code = "RISK_CONTROL"
    exit_code = 4


class BrowserNotFoundError(BuaaCLIError):
    """No Chromium-family browser executable was found."""

    code = "BROWSER_NOT_FOUND"
    exit_code = 1


class BrowserLoginError(BuaaCLIError):
    """Temporary browser DevTools login failed."""

    code = "BROWSER_LOGIN_FAILED"
    exit_code = 1


class LoginTimeoutError(BuaaCLIError):
    """Interactive browser login timed out before CASTGC appeared."""

    code = "LOGIN_TIMEOUT"
    exit_code = 1


class NotFoundError(BuaaCLIError):
    """Requested course, room, order, file or record was not found."""

    code = "NOT_FOUND"
    exit_code = 1


class NetworkError(BuaaCLIError):
    """Transport failure (DNS, TLS, timeout, connection reset)."""

    code = "NETWORK_ERROR"
    exit_code = 1


class ApiError(BuaaCLIError):
    """Upstream returned non-2xx, malformed payload or business error."""

    code = "API_ERROR"
    exit_code = 1


class OptionalDependencyError(BuaaCLIError):
    """Optional extra dependency (e.g. Pillow / python-pptx) is missing."""

    code = "OPTIONAL_DEPENDENCY_MISSING"
    exit_code = 1
