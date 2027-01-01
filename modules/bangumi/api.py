"""Bangumi 每日放送 API 请求、解析与消息拼装。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from core.builtins.message.chain import MessageChain
from core.builtins.message.internal import I18NContext, Plain
from core.utils.http import get_url

from .config import BangumiConfig

WEEKLY_DEFAULT_CAP = 10

_WEEKDAY_ALIASES: dict[str, int] = {
    "1": 1,
    "mon": 1,
    "monday": 1,
    "周一": 1,
    "星期一": 1,
    "礼拜一": 1,
    "2": 2,
    "tue": 2,
    "tues": 2,
    "tuesday": 2,
    "周二": 2,
    "星期二": 2,
    "礼拜二": 2,
    "3": 3,
    "wed": 3,
    "wednesday": 3,
    "周三": 3,
    "星期三": 3,
    "礼拜三": 3,
    "4": 4,
    "thu": 4,
    "thur": 4,
    "thurs": 4,
    "thursday": 4,
    "周四": 4,
    "星期四": 4,
    "礼拜四": 4,
    "5": 5,
    "fri": 5,
    "friday": 5,
    "周五": 5,
    "星期五": 5,
    "礼拜五": 5,
    "6": 6,
    "sat": 6,
    "saturday": 6,
    "周六": 6,
    "星期六": 6,
    "礼拜六": 6,
    "7": 7,
    "sun": 7,
    "sunday": 7,
    "周日": 7,
    "周天": 7,
    "星期日": 7,
    "星期天": 7,
    "礼拜日": 7,
    "礼拜天": 7,
}
_WEEKLY_ALIASES = frozenset({"all", "week", "weekly", "本周", "整周", "一周", "周表", "周报"})


def _extract_cover_url(raw_images: Any) -> str:
    if not isinstance(raw_images, dict):
        return ""
    for key in ("common", "medium", "large", "small", "grid"):
        candidate = raw_images.get(key)
        if not isinstance(candidate, str):
            continue
        url = candidate.strip()
        if any(char in url for char in "\"'()\\ \t\r\n"):
            continue
        parsed = urlparse(url)
        hostname = (parsed.hostname or "").lower()
        if parsed.scheme not in {"http", "https"} or not (hostname == "bgm.tv" or hostname.endswith(".bgm.tv")):
            continue
        return parsed._replace(scheme="https").geturl()
    return ""


@dataclass(frozen=True)
class BangumiItem:
    """规范化后的单个放送条目。"""

    subject_id: int
    title: str
    original_name: str
    air_date: str
    url: str
    cover_url: str = ""


def is_weekly_arg(raw: str) -> bool:
    """判断用户输入是否表示获取整周放送时间表。"""
    return raw.strip().lower() in _WEEKLY_ALIASES


def parse_weekday_arg(raw: str) -> int | None:
    """将用户输入的星期标识解析为 1（周一）至 7（周日）。"""
    normalized = raw.strip().lower()
    if not normalized:
        return None
    return _WEEKDAY_ALIASES.get(normalized)


async def fetch_calendar(api_url: str | None = None) -> list[dict[str, Any]]:
    """从 Bangumi calendar 接口拉取每周新番放送数据。"""
    url = api_url or BangumiConfig.api_url
    data = await get_url(
        url,
        status_code=200,
        fmt="json",
        attempt=2,
        logging_err_resp=False,
    )
    if not isinstance(data, list):
        raise ValueError("Bangumi calendar response must be a JSON list.")
    return [entry for entry in data if isinstance(entry, dict)]


def extract_day_items(
    calendar: list[dict[str, Any]],
    weekday_id: int,
    max_items: int = 0,
) -> tuple[list[BangumiItem], int, int]:
    """提取指定星期的条目列表，返回（展示条目, 被省略数量, 原始总数）。"""
    raw_items: list[Any] = []
    for entry in calendar:
        weekday = entry.get("weekday")
        if not isinstance(weekday, dict) or weekday.get("id") != weekday_id:
            continue
        candidate = entry.get("items")
        if isinstance(candidate, list):
            raw_items = candidate
        break

    items: list[BangumiItem] = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        name_cn = raw.get("name_cn") if isinstance(raw.get("name_cn"), str) else ""
        name = raw.get("name") if isinstance(raw.get("name"), str) else ""
        title = name_cn.strip() or name.strip()
        if not title:
            continue
        raw_id = raw.get("id")
        subject_id = raw_id if isinstance(raw_id, int) and not isinstance(raw_id, bool) else 0
        raw_url = raw.get("url") if isinstance(raw.get("url"), str) else ""
        url = raw_url.strip() or (f"https://bgm.tv/subject/{subject_id}" if subject_id > 0 else "")
        air_date = raw.get("air_date").strip() if isinstance(raw.get("air_date"), str) else ""
        items.append(
            BangumiItem(
                subject_id=subject_id,
                title=title,
                original_name=name.strip(),
                air_date=air_date,
                url=url,
                cover_url=_extract_cover_url(raw.get("images")),
            )
        )

    total = len(items)
    if max_items > 0 and total > max_items:
        return items[:max_items], total - max_items, total
    return items, 0, total


def build_day_message(
    calendar: list[dict[str, Any]],
    weekday_id: int,
    *,
    is_today: bool = False,
    max_items: int = 0,
) -> MessageChain:
    """构建单日新番放送时间表消息链。"""
    items, omitted, total = extract_day_items(calendar, weekday_id, max_items=max_items)
    if total == 0:
        return MessageChain.assign([I18NContext(f"bangumi.message.empty.{weekday_id}")])

    header_prefix = "bangumi.message.today" if is_today else "bangumi.message.day"
    elements: list[Any] = [I18NContext(f"{header_prefix}.{weekday_id}", count=total)]

    for index, item in enumerate(items, start=1):
        elements.append(Plain("\n"))
        if item.air_date:
            elements.append(
                I18NContext("bangumi.message.item_with_date", index=index, title=item.title, date=item.air_date)
            )
        else:
            elements.append(I18NContext("bangumi.message.item", index=index, title=item.title))
        if item.url:
            elements.append(Plain(f"\n   {item.url}"))

    if omitted > 0:
        elements.append(Plain("\n"))
        elements.append(I18NContext("bangumi.message.truncated", count=omitted))

    return MessageChain.assign(elements)


def build_weekly_message(
    calendar: list[dict[str, Any]],
    *,
    max_items: int = 0,
) -> MessageChain:
    """构建本周 7 日新番放送概览消息链。"""
    per_day_cap = max_items if max_items > 0 else WEEKLY_DEFAULT_CAP
    elements: list[Any] = [I18NContext("bangumi.message.weekly_header")]

    for weekday_id in range(1, 8):
        items, omitted, total = extract_day_items(calendar, weekday_id, max_items=per_day_cap)
        elements.append(Plain("\n\n"))
        if total == 0:
            elements.append(I18NContext(f"bangumi.message.empty.{weekday_id}"))
            continue
        elements.append(I18NContext(f"bangumi.message.weekly_day.{weekday_id}", count=total))
        elements.append(Plain("\n" + "\n".join(f"- {item.title}" for item in items)))
        if omitted > 0:
            elements.append(Plain("\n"))
            elements.append(I18NContext("bangumi.message.truncated", count=omitted))

    return MessageChain.assign(elements)


__all__ = [
    "BangumiItem",
    "WEEKLY_DEFAULT_CAP",
    "build_day_message",
    "build_weekly_message",
    "extract_day_items",
    "fetch_calendar",
    "is_weekly_arg",
    "parse_weekday_arg",
]
