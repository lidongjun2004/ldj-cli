"""Daily morning/evening digest aggregator (`buaa-cli digest`) for L.D.J briefings.

Aggregates read-only snapshots across BUAA subsystems in one call. Each section
is isolated so a single off-campus or unconfigured subsystem degrades to a
warning rather than aborting the entire digest.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from buaa_cli.config import ConfigStore
from buaa_cli.formatting import CST
from buaa_cli.services import (
    academic,
    boya,
    dorm,
    evaluation,
    finance,
    iclass,
    judge,
    portal,
    spoc,
    ygdk,
)
from buaa_cli.transport import BuaaTransport


def run_digest(
    transport: BuaaTransport,
    store: ConfigStore,
    *,
    include_intranet: bool = True,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Collect a unified read-only campus snapshot for daily briefings."""
    transport.require_auth()
    dt = (now or datetime.now(CST)).astimezone(CST)
    today_str = dt.strftime("%Y-%m-%d")
    tomorrow_str = (dt + timedelta(days=1)).strftime("%Y-%m-%d")
    cfg = store.load_config()
    campus = str(cfg.get("campus") or "shahe")

    sections: dict[str, Any] = {}
    warnings: list[str] = []

    def _safe(name: str, fn: Any) -> None:
        try:
            sections[name] = fn()
        except Exception as exc:
            sections[name] = {"available": False, "error": str(exc)}
            warnings.append(f"{name}: {exc}")

    # Schedule today & tomorrow + exams
    _safe("schedule_today", lambda: academic.fetch_schedule(transport, scope="today", target_date=today_str))
    _safe("schedule_tomorrow", lambda: academic.fetch_schedule(transport, scope="today", target_date=tomorrow_str))
    _safe("exams", lambda: academic.fetch_exams(transport))

    # Pending homework (SPOC + optional Judge via WebVPN)
    _safe("spoc_pending", lambda: spoc.fetch_spoc_homework(transport, pending_only=True))
    if include_intranet:
        _safe("judge_pending", lambda: judge.fetch_judge_homework(transport, pending_only=True))

    # Evaluation & Boya & YGDK & iClass read-only reminders
    _safe("evaluation", lambda: evaluation.fetch_evaluation_tasks(transport))
    _safe("boya_mine", lambda: boya.list_my_boya(transport))
    _safe("ygdk", lambda: ygdk.fetch_ygdk_overview(transport))
    if include_intranet:
        _safe("iclass_today", lambda: iclass.fetch_iclass_today(transport))

    # Portal metrics, dormitory electricity & finance new incomes
    _safe("portal", lambda: portal.fetch_portal_metrics(transport))
    dorm_cfg = cfg.get("dorm")
    if isinstance(dorm_cfg, dict) and dorm_cfg.get("meters"):
        dorm_campus_raw = str(dorm_cfg.get("campus") or "")
        dorm_campus = "xueyuanlu" if "学院路" in dorm_campus_raw else ("shahe" if "沙河" in dorm_campus_raw else campus)
        _safe("dorm_electricity", lambda: dorm.query_electricity(transport, store=store, campus=dorm_campus))
    if include_intranet:
        _safe("finance_new_incomes", lambda: finance.fetch_finance_incomes(transport, store=store, only_new=True))

    # High-level alert counters
    alerts: list[str] = []
    if isinstance(sections.get("spoc_pending"), dict) and sections["spoc_pending"].get("pending_count"):
        alerts.append(f"SPOC 待交作业 {sections['spoc_pending']['pending_count']} 项")
    if isinstance(sections.get("evaluation"), dict) and sections["evaluation"].get("pending_count"):
        alerts.append(f"未完成教学评教 {sections['evaluation']['pending_count']} 门")
    if isinstance(sections.get("finance_new_incomes"), dict) and sections["finance_new_incomes"].get("new_count"):
        alerts.append(f"财务新到账收入 {sections['finance_new_incomes']['new_count']} 笔")
    if isinstance(sections.get("dorm_electricity"), dict):
        for m in sections["dorm_electricity"].get("meters") or []:
            if isinstance(m, dict) and m.get("low_power_warning"):
                alerts.append(f"宿舍低电量预警：{m.get('address')} 剩余 {m.get('remain_kwh')} 度")

    return {
        "generated_at": dt.isoformat(timespec="seconds"),
        "today": today_str,
        "tomorrow": tomorrow_str,
        "alerts": alerts,
        "sections": sections,
        "warnings": warnings,
    }
