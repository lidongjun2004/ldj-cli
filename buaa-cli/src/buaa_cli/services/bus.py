"""Read-only BUAA inter-campus shuttle bus timetable (Shahe <-> Xueyuanlu).

Strictly read-only schedule lookup and next-departure calculator; never performs
ticket scalping or automated booking.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from buaa_cli.errors import InvalidArgumentError
from buaa_cli.formatting import CST

# Standard Shahe <-> Xueyuanlu inter-campus shuttle timetable reference (weekday & weekend).
# Users may also override or refresh via official logistics announcements.
STANDARD_TIMETABLE: dict[str, dict[str, list[str]]] = {
    "shahe-to-xueyuanlu": {
        "weekday": [
            "06:50", "07:10", "07:30", "08:00", "08:30", "09:00", "09:30",
            "10:15", "11:00", "11:45", "12:30", "13:15", "14:00", "14:45",
            "15:30", "16:15", "17:00", "17:45", "18:30", "19:30", "20:30",
            "21:30", "22:10",
        ],
        "weekend": [
            "07:30", "08:30", "09:30", "10:30", "11:30", "12:30", "13:30",
            "14:30", "15:30", "16:30", "17:30", "18:30", "19:30", "20:30",
            "21:30",
        ],
    },
    "xueyuanlu-to-shahe": {
        "weekday": [
            "06:50", "07:10", "07:30", "08:00", "08:30", "09:00", "09:30",
            "10:15", "11:00", "11:45", "12:30", "13:15", "14:00", "14:45",
            "15:30", "16:15", "17:00", "17:45", "18:30", "19:30", "20:30",
            "21:30", "22:10",
        ],
        "weekend": [
            "07:30", "08:30", "09:30", "10:30", "11:30", "12:30", "13:30",
            "14:30", "15:30", "16:30", "17:30", "18:30", "19:30", "20:30",
            "21:30",
        ],
    },
}

ROUTE_ALIASES: dict[str, str] = {
    "s2x": "shahe-to-xueyuanlu",
    "shahe": "shahe-to-xueyuanlu",
    "shahe-to-xueyuanlu": "shahe-to-xueyuanlu",
    "x2s": "xueyuanlu-to-shahe",
    "xueyuanlu": "xueyuanlu-to-shahe",
    "xueyuanlu-to-shahe": "xueyuanlu-to-shahe",
}

ROUTE_LABELS: dict[str, str] = {
    "shahe-to-xueyuanlu": "沙河校区 -> 学院路校区",
    "xueyuanlu-to-shahe": "学院路校区 -> 沙河校区",
}

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


@dataclass(slots=True)
class BusQueryResult:
    route: str
    route_label: str
    day_type: str
    after_time: str | None
    all_departures: list[str]
    upcoming: list[dict[str, Any]]
    source: str = "builtin_reference_timetable"

    def to_dict(self) -> dict[str, Any]:
        return {
            "route": self.route,
            "route_label": self.route_label,
            "day_type": self.day_type,
            "after": self.after_time,
            "total_departures": len(self.all_departures),
            "departures": self.all_departures,
            "upcoming": self.upcoming,
            "source": self.source,
            "note": "参考常规通勤班次表；节假日/考试周以北航后勤保障处及智慧校车小程序当日通知为准。",
        }


def _to_minutes(hhmm: str) -> int:
    m = _TIME_RE.match(hhmm.strip())
    if not m:
        raise InvalidArgumentError(f"时间格式无效（应为 HH:MM）：{hhmm}")
    return int(m.group(1)) * 60 + int(m.group(2))


def query_bus_schedule(
    *,
    route: str = "shahe-to-xueyuanlu",
    day_type: str | None = None,
    after: str | None = None,
    limit: int = 5,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Query shuttle bus departures and next upcoming buses."""
    canonical = ROUTE_ALIASES.get(route.strip().lower())
    if not canonical:
        raise InvalidArgumentError(
            f"不支持的校车方向：{route}",
            hint="可选：shahe-to-xueyuanlu (s2x) 或 xueyuanlu-to-shahe (x2s)。",
        )

    dt = (now or datetime.now(CST)).astimezone(CST)
    if day_type is None or day_type == "auto":
        effective_day = "weekend" if dt.weekday() >= 5 else "weekday"
    elif day_type in ("weekday", "weekend"):
        effective_day = day_type
    else:
        raise InvalidArgumentError(f"无效日期类型：{day_type}（可选 auto/weekday/weekend）")

    departures = list(STANDARD_TIMETABLE[canonical][effective_day])
    ref_time = after or dt.strftime("%H:%M")
    ref_min = _to_minutes(ref_time)

    upcoming: list[dict[str, Any]] = []
    for dep in departures:
        dep_min = _to_minutes(dep)
        if dep_min >= ref_min:
            upcoming.append(
                {
                    "time": dep,
                    "wait_minutes": dep_min - ref_min,
                }
            )
            if len(upcoming) >= max(limit, 1):
                break

    return BusQueryResult(
        route=canonical,
        route_label=ROUTE_LABELS[canonical],
        day_type=effective_day,
        after_time=ref_time,
        all_departures=departures,
        upcoming=upcoming,
    ).to_dict()
