"""Exception hierarchy for xhs-cli: every error carries a code, a hint and an exit code."""

from __future__ import annotations

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_INVALID_ARGUMENT = 2
EXIT_AUTH_REQUIRED = 3
EXIT_CDP_UNAVAILABLE = 4


class XhsCliError(Exception):
    """Base error for xhs-cli operations."""

    code: str = "XHS_CLI_ERROR"
    exit_code: int = EXIT_ERROR

    def __init__(self, message: str, *, hint: str = "", code: str | None = None) -> None:
        super().__init__(message)
        self.hint = hint
        if code is not None:
            self.code = code

    def to_dict(self) -> dict[str, str]:
        """Serializable payload used by the `--json` error contract."""
        return {"code": self.code, "message": str(self), "hint": self.hint}


class ConfigError(XhsCliError):
    """Local configuration or private store error."""

    code = "CONFIG_ERROR"


class InvalidArgumentError(XhsCliError):
    """User supplied an argument the CLI cannot use."""

    code = "INVALID_ARGUMENT"
    exit_code = EXIT_INVALID_ARGUMENT


class AuthRequiredError(XhsCliError):
    """The page needs a logged-in Xiaohongshu session in the attached browser."""

    code = "AUTH_REQUIRED"
    exit_code = EXIT_AUTH_REQUIRED


class CDPUnavailableError(XhsCliError):
    """The local Chrome DevTools endpoint is not reachable."""

    code = "CDP_UNAVAILABLE"
    exit_code = EXIT_CDP_UNAVAILABLE


class CDPProtocolError(XhsCliError):
    """The browser answered, but the CDP exchange failed."""

    code = "CDP_PROTOCOL_ERROR"


class NotFoundError(XhsCliError):
    """The requested page, panel or note could not be read."""

    code = "NOT_FOUND"


class BlockedDomainError(XhsCliError):
    """A navigation outside the allowed Xiaohongshu host was refused."""

    code = "BLOCKED_DOMAIN"


class ReadOnlyViolationError(XhsCliError):
    """A CDP method outside the allowed list was refused."""

    code = "READ_ONLY_VIOLATION"


class RateLimitError(XhsCliError):
    """A cautious write guard blocked an action because of cooldown or quota caps."""

    code = "RATE_LIMITED"
