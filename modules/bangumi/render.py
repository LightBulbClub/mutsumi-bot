"""新番放送时间表的 WebRender 图片渲染。"""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from typing import Any

import filetype
from jinja2 import Environment, FileSystemLoader, select_autoescape

from core.builtins.bot import Bot
from core.builtins.message.elements import ImageElement
from core.config.core import CoreConfig
from core.i18n import Locale
from core.logger import Logger
from core.utils.image import cb64imglst
from core.utils.web_render import ElementScreenshotOptions, RawOptions, web_render

from .api import BangumiItem, WEEKLY_DEFAULT_CAP, extract_day_items
from .config import BangumiConfig

_TEMPLATE_DIR = Path(__file__).parent / "templates"
_COVER_FETCH_CONCURRENCY = 8
_COVER_MAX_BYTES = 2 * 1024 * 1024
_env = Environment(
    loader=FileSystemLoader(_TEMPLATE_DIR),
    autoescape=select_autoescape(["html", "xml"]),
    enable_async=True,
)


def is_webrender_available() -> bool:
    """判断当前是否启用且可用 WebRender 图片渲染。"""
    return bool(BangumiConfig.render_image and Bot.Info.web_render_status)


async def _fetch_cover_data_uri(url: str, semaphore: asyncio.Semaphore) -> tuple[str, str]:
    async with semaphore:
        try:
            raw = await web_render.get_raw(RawOptions(url=url))
            data_b64 = raw.get("data")
            if raw.get("status") != 200 or not isinstance(data_b64, str) or not data_b64:
                return url, ""
            data = base64.b64decode(data_b64)
            if len(data) > _COVER_MAX_BYTES:
                return url, ""
            detected = filetype.match(data)
            if detected is None or not detected.mime.startswith("image/"):
                Logger.debug(f"Unsupported bangumi cover type: {url}")
                return url, ""
            return url, f"data:{detected.mime};base64,{data_b64}"
        except Exception:
            Logger.debug(f"Failed to fetch bangumi cover: {url}")
            return url, ""


async def _embed_covers(urls: set[str]) -> dict[str, str]:
    if not urls:
        return {}
    semaphore = asyncio.Semaphore(_COVER_FETCH_CONCURRENCY)
    results = await asyncio.gather(*(_fetch_cover_data_uri(url, semaphore) for url in urls))
    covers = {url: data_uri for url, data_uri in results if data_uri}
    if urls and not covers:
        Logger.warning(f"Failed to fetch all {len(urls)} bangumi cover(s); image will use placeholders.")
    return covers


async def render_day_html(
    calendar: list[dict[str, Any]],
    weekday_id: int,
    *,
    locale: Locale,
    is_today: bool = False,
    max_items: int = 0,
    dark_mode: bool = False,
    inline_covers: bool = False,
) -> str:
    """渲染单日新番放送时间表 HTML。"""
    items, omitted, total = extract_day_items(calendar, weekday_id, max_items=max_items)
    covers = await _embed_covers({item.cover_url for item in items if item.cover_url}) if inline_covers else {}
    header_prefix = "bangumi.message.today" if is_today else "bangumi.message.day"
    card_items = [
        {
            "title": item.title,
            "original_name": item.original_name,
            "cover_url": covers.get(item.cover_url, "") if inline_covers else item.cover_url,
            "air_date_label": locale.t("bangumi.render.air_date", date=item.air_date) if item.air_date else "",
        }
        for item in items
    ]
    return await _env.get_template("schedule.html").render_async(
        mode="day",
        locale_code=locale.locale,
        dark_mode=dark_mode,
        use_font_mirror=CoreConfig.use_font_mirror,
        title=locale.t(f"{header_prefix}.{weekday_id}", count=total),
        badge=locale.t("bangumi.render.total_badge", count=total) if total > 0 else "",
        items=card_items,
        empty_text=locale.t(f"bangumi.message.empty.{weekday_id}"),
        truncated_text=locale.t("bangumi.message.truncated", count=omitted) if omitted > 0 else "",
        footer_source=locale.t("bangumi.render.source"),
    )


async def render_weekly_html(
    calendar: list[dict[str, Any]],
    *,
    locale: Locale,
    max_items: int = 0,
    dark_mode: bool = False,
    inline_covers: bool = False,
) -> str:
    """渲染本周 7 日新番放送时间表 HTML。"""
    per_day_cap = max_items if max_items > 0 else WEEKLY_DEFAULT_CAP
    raw_days: list[tuple[int, list[BangumiItem], int, int]] = []
    cover_urls: set[str] = set()
    grand_total = 0

    for weekday_id in range(1, 8):
        items, omitted, total = extract_day_items(calendar, weekday_id, max_items=per_day_cap)
        grand_total += total
        raw_days.append((weekday_id, items, omitted, total))
        cover_urls.update(item.cover_url for item in items if item.cover_url)

    covers = await _embed_covers(cover_urls) if inline_covers else {}
    days: list[dict[str, Any]] = []
    for weekday_id, items, omitted, total in raw_days:
        days.append(
            {
                "header": locale.t(f"bangumi.message.weekly_day.{weekday_id}", count=total),
                "items": [
                    {
                        "title": item.title,
                        "cover_url": covers.get(item.cover_url, "") if inline_covers else item.cover_url,
                    }
                    for item in items
                ],
                "empty_text": locale.t(f"bangumi.message.empty.{weekday_id}"),
                "truncated_text": locale.t("bangumi.message.truncated", count=omitted) if omitted > 0 else "",
            }
        )

    return await _env.get_template("schedule.html").render_async(
        mode="weekly",
        locale_code=locale.locale,
        dark_mode=dark_mode,
        use_font_mirror=CoreConfig.use_font_mirror,
        title=locale.t("bangumi.message.weekly_header"),
        badge=locale.t("bangumi.render.total_badge", count=grand_total) if grand_total > 0 else "",
        days=days,
        footer_source=locale.t("bangumi.render.source"),
    )


async def _screenshot_html(html_content: str, *, dark_mode: bool) -> list[ImageElement] | None:
    try:
        images = await web_render.element_screenshot(
            ElementScreenshotOptions(
                content=html_content,
                element=[".botbox"],
                dark_mode=dark_mode,
                counttime=False,
                output_type="png",
                width=1800,
                height=1280,
            )
        )
        if not images:
            Logger.warning("[WebRender] Bangumi schedule screenshot returned empty output.")
            return None
        return cb64imglst(images, bot_img=True)
    except Exception:
        if CoreConfig.debug:
            Logger.exception("[WebRender] Failed to render bangumi schedule image.")
        else:
            Logger.warning("[WebRender] Failed to render bangumi schedule image, falling back to text.")
        return None


async def render_day_image(
    calendar: list[dict[str, Any]],
    weekday_id: int,
    *,
    locale: Locale,
    is_today: bool = False,
    max_items: int = 0,
    dark_mode: bool = False,
) -> list[ImageElement] | None:
    """在 WebRender 可用时将单日新番放送表合成为图片；否则返回 None。"""
    if not is_webrender_available():
        return None
    html_content = await render_day_html(
        calendar,
        weekday_id,
        locale=locale,
        is_today=is_today,
        max_items=max_items,
        dark_mode=dark_mode,
        inline_covers=True,
    )
    return await _screenshot_html(html_content, dark_mode=dark_mode)


async def render_weekly_image(
    calendar: list[dict[str, Any]],
    *,
    locale: Locale,
    max_items: int = 0,
    dark_mode: bool = False,
) -> list[ImageElement] | None:
    """在 WebRender 可用时将每周新番放送表合成为图片；否则返回 None。"""
    if not is_webrender_available():
        return None
    html_content = await render_weekly_html(
        calendar,
        locale=locale,
        max_items=max_items,
        dark_mode=dark_mode,
        inline_covers=True,
    )
    return await _screenshot_html(html_content, dark_mode=dark_mode)


__all__ = [
    "is_webrender_available",
    "render_day_html",
    "render_day_image",
    "render_weekly_html",
    "render_weekly_image",
]
