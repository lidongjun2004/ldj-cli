"""Public campus & academic notices (`news.buaa.edu.cn` public, `jiaowu.buaa.edu.cn` intranet/WebVPN)."""

from __future__ import annotations

import re
import urllib.parse
from typing import Any

from buaa_cli.crypto import from_webvpn_url
from buaa_cli.errors import ApiError, InvalidArgumentError, VpnRequiredError
from buaa_cli.formatting import strip_html
from buaa_cli.transport import BuaaTransport

NOTICE_SOURCES: dict[str, dict[str, str]] = {
    "news": {
        "name": "北航新闻网",
        "url": "https://news.buaa.edu.cn/zhxw.htm",
        "base": "https://news.buaa.edu.cn/",
        "route": "direct",
    },
    "jiaowu": {
        "name": "教务部公告",
        "url": "https://jiaowu.buaa.edu.cn/xwtz/tzgg/xszq.htm",
        "base": "https://jiaowu.buaa.edu.cn/xwtz/tzgg/",
        "route": "auto",
    },
}

_ANCHOR_RE = re.compile(
    r'<a\s+[^>]*href=["\']([^"\']*info/\d+/\d+\.htm[^"\']*)["\'][^>]*>(.*?)</a>',
    re.I | re.S,
)
_HEADING_RE = re.compile(r"<h[1-5][^>]*>(.*?)</h[1-5]>", re.I | re.S)
_ISO_DATE_RE = re.compile(r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})")
_PURE_DATE_LINE_RE = re.compile(r"^(?:20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?|\d{1,2}\s*20\d{2}\.\d{1,2})$")
_DAY_YM_RE = re.compile(r"(?<!\d)(\d{1,2})\s*(20\d{2})\.(\d{1,2})(?!\d)")


def _extract_date(text: str) -> str:
    m1 = _ISO_DATE_RE.search(text)
    if m1:
        return f"{m1.group(1)}-{int(m1.group(2)):02d}-{int(m1.group(3)):02d}"
    m2 = _DAY_YM_RE.search(text)
    if m2:
        return f"{m2.group(2)}-{int(m2.group(3)):02d}-{int(m2.group(1)):02d}"
    return ""


def parse_notice_list(html: str, *, base_url: str, source: str, limit: int = 20) -> list[dict[str, Any]]:
    """Extract notice title, normalized date and canonical URL from BUAA CMS HTML."""
    items: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    for match in _ANCHOR_RE.finditer(html):
        href = match.group(1).strip()
        inner_html = match.group(2)
        raw_title = strip_html(inner_html)
        if not raw_title or len(raw_title) < 2:
            continue
        full_url = from_webvpn_url(urllib.parse.urljoin(base_url, href))
        if full_url in seen_urls:
            continue
        seen_urls.add(full_url)

        start = max(0, match.start() - 120)
        end = min(len(html), match.end() + 160)
        date_str = _extract_date(raw_title) or _extract_date(html[start:end])

        # Prefer explicit heading inside card anchor (e.g. jiaowu `<h4 class="l2 h4s2">...</h4>`)
        clean_title = ""
        h_match = _HEADING_RE.search(inner_html)
        if h_match:
            candidate = strip_html(h_match.group(1)).strip()
            if candidate and not _PURE_DATE_LINE_RE.match(candidate):
                clean_title = candidate

        if not clean_title:
            # Clean leading `DD YYYY.MM`, pure date lines, and category labels
            lines = [ln.strip() for ln in raw_title.splitlines() if ln.strip()]
            cleaned_lines = []
            for ln in lines:
                if _PURE_DATE_LINE_RE.match(ln):
                    continue
                ln = _DAY_YM_RE.sub("", ln).strip()
                ln = re.sub(r"^(?:综合新闻|通知公告|学术报告)(?:\s+|$)", "", ln).strip()
                if ln and not _PURE_DATE_LINE_RE.match(ln):
                    cleaned_lines.append(ln)
            clean_title = cleaned_lines[0] if cleaned_lines else raw_title

        items.append(
            {
                "title": clean_title or raw_title,
                "date": date_str,
                "url": full_url,
                "source": source,
            }
        )
        if len(items) >= limit:
            break
    return items


def fetch_notices(
    transport: BuaaTransport,
    *,
    source: str = "news",
    limit: int = 20,
) -> dict[str, Any]:
    """Fetch public campus notices (auto-routes jiaowu via WebVPN when off-campus)."""
    if source not in NOTICE_SOURCES:
        raise InvalidArgumentError(f"不支持的公告源：{source}（可选 news / jiaowu）")
    meta = NOTICE_SOURCES[source]
    resp = transport.request("GET", meta["url"], route=meta["route"])
    if resp.status != 200:
        raise ApiError(f"获取 {meta['name']} 失败（HTTP {resp.status}）。")
    if "请在校园网环境下访问" in resp.text:
        if transport.session.has_webvpn_ticket() and resp.route != "webvpn":
            resp = transport.request("GET", meta["url"], route="webvpn")
        else:
            raise VpnRequiredError(
                f"{meta['name']}（{meta['url']}）当前要求校园网环境或 WebVPN 访问。",
                hint="请改用 `--source news` 免登查看北航新闻网，或先 `buaa-cli auth login` 激活 WebVPN。",
            )
    items = parse_notice_list(resp.text, base_url=meta["base"], source=source, limit=max(1, limit))
    return {
        "source": source,
        "source_name": meta["name"],
        "url": meta["url"],
        "count": len(items),
        "items": items,
        "verification": "live-verified",
    }
