"""Custom exception hierarchy for bili-cli."""

from __future__ import annotations


class BiliCLIError(Exception):
    """Base error for bili-cli operations."""

    code: str = "BILI_CLI_ERROR"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


class ConfigError(BiliCLIError):
    """Local configuration or credential storage error."""

    code = "CONFIG_ERROR"


class InvalidArgumentError(BiliCLIError):
    """User supplied an argument the CLI cannot use."""

    code = "INVALID_ARGUMENT"


class ConfirmationRequiredError(InvalidArgumentError):
    """A real write action was invoked without explicit --yes confirmation."""

    code = "CONFIRMATION_REQUIRED"


class AuthRequiredError(BiliCLIError):
    """The endpoint needs a logged-in session (SESSDATA)."""

    code = "AUTH_REQUIRED"


class CsrfRequiredError(AuthRequiredError):
    """A write endpoint needs a valid bili_jct CSRF token."""

    code = "CSRF_REQUIRED"


class ApiError(BiliCLIError):
    """Bilibili API returned an error payload or an unusable response."""

    code = "API_ERROR"

    def __init__(self, message: str, *, code: str | None = None, api_code: int | None = None) -> None:
        super().__init__(message, code=code)
        self.api_code = api_code


class RiskControlError(ApiError):
    """Bilibili risk control rejected the request (-412 / -352 / -799)."""

    code = "RISK_CONTROL"


class NotFoundError(ApiError):
    """Requested video, user, folder or resource does not exist."""

    code = "NOT_FOUND"


class NetworkError(BiliCLIError):
    """Transport-level failure while talking to the Bilibili API."""

    code = "NETWORK_ERROR"


class QrLoginError(BiliCLIError):
    """QR-code login failed or returned an unusable payload."""

    code = "QR_LOGIN_ERROR"


class QrExpiredError(QrLoginError):
    """The login QR code expired before it was confirmed."""

    code = "QR_EXPIRED"


class QrTimeoutError(QrLoginError):
    """Nobody scanned and confirmed the QR code before the deadline."""

    code = "QR_TIMEOUT"
