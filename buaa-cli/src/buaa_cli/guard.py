"""Write-operation safety guard: mandatory --dry-run preview and --yes confirmation.

Every state-mutating command in buaa-cli routes through `guard_write(...)`
before firing a network mutation so accidental course drops, evaluation
submissions, cancellations, or cloud uploads cannot happen silently.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Any

from buaa_cli.errors import WriteConfirmationError


@dataclass(slots=True)
class WritePlan:
    """Declarative preview of one mutating request."""

    action: str
    target: str
    method: str
    url: str
    summary: str
    payload: dict[str, Any] | None = None
    irreversible: bool = False

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "dry_run": True,
            "executed": False,
            "action": self.action,
            "target": self.target,
            "method": self.method,
            "url": self.url,
            "summary": self.summary,
            "irreversible": self.irreversible,
        }
        if self.payload is not None:
            out["payload"] = self.payload
        return out

    def format_text(self) -> str:
        lines = [
            f"[DRY-RUN] 未执行真实写入：{self.summary}",
            f"  操作: {self.action}",
            f"  目标: {self.target}",
            f"  请求: {self.method} {self.url}",
        ]
        if self.irreversible:
            lines.append("  风险: 不可逆操作，请核对目标后使用 --yes 执行。")
        if self.payload is not None:
            lines.append(f"  参数: {self.payload}")
        return "\n".join(lines)


def guard_write(
    plan: WritePlan,
    *,
    dry_run: bool,
    yes: bool,
    interactive_prompt: bool = False,
) -> dict[str, Any] | None:
    """Enforce --dry-run / --yes safety guard before executing a mutation.

    Returns:
        - A preview dict when `dry_run=True` (caller should return immediately
          without performing the mutation).
        - `None` when confirmed (caller may proceed with the real mutation).

    Raises:
        WriteConfirmationError (exit code 2) when neither `dry_run` nor `yes`
        is set (and interactive confirmation is not granted).
    """
    if dry_run:
        return plan.to_dict()

    if yes:
        return None

    if interactive_prompt and sys.stdin.isatty() and sys.stderr.isatty():
        prompt = (
            f"即将执行写操作：{plan.summary}\n"
            f"目标：{plan.target} ({plan.method} {plan.url})\n"
            "输入 yes 确认执行，其他任意键取消："
        )
        print(prompt, end="", file=sys.stderr, flush=True)
        try:
            answer = input().strip().lower()
        except EOFError:
            answer = ""
        if answer == "yes":
            return None

    raise WriteConfirmationError(
        f"写操作被安全护栏拦截：{plan.summary}",
        hint="先用 --dry-run 预览目标与请求摘要，确认无误后显式加上 --yes 执行。",
        details={
            "action": plan.action,
            "target": plan.target,
            "method": plan.method,
            "url": plan.url,
            "irreversible": plan.irreversible,
        },
    )
