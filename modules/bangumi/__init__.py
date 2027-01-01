"""每日新番放送时间表查询与定时推送模块。"""

from collections.abc import Awaitable, Callable
from typing import Any

from core.alive import Alive
from core.builtins.bot import Bot
from core.builtins.message.chain import MessageChain, PlatformMessageChain
from core.builtins.message.elements import ImageElement
from core.builtins.message.internal import I18NContext
from core.builtins.session.info import FetchedSessionInfo
from core.component import module
from core.config.core import CoreConfig
from core.i18n import Locale
from core.logger import Logger
from core.scheduler import CronTrigger
from core.utils.timezone import core_now

from .api import (
    build_day_message,
    build_weekly_message,
    fetch_calendar,
    is_weekly_arg,
    parse_weekday_arg,
)
from .config import BangumiConfig
from .render import is_webrender_available, render_day_image, render_weekly_image

DEFAULT_PUSH_CRONTAB = "0 7 * * *"
DEFAULT_WEEKLY_PUSH_CRONTAB = "0 7 * * MON"


def _build_cron_trigger(raw_expr: str | None, default_expr: str, field_name: str) -> CronTrigger:
    expr = (raw_expr or "").strip() or default_expr
    try:
        return CronTrigger.from_crontab(expr)
    except ValueError:
        Logger.warning(f"Invalid bangumi {field_name} {expr!r}, fallback to {default_expr!r}.")
        return CronTrigger.from_crontab(default_expr)


async def _load_push_context():
    sessions = await Bot.get_enabled_this_module("bangumi")
    if not sessions:
        return None, None
    try:
        calendar = await fetch_calendar()
    except Exception:
        if CoreConfig.debug:
            Logger.exception("Failed to fetch bangumi calendar for scheduled push.")
        else:
            Logger.warning("Failed to fetch bangumi calendar for scheduled push.")
        return None, None
    return sessions, calendar


def _configured_max_items() -> int:
    raw = BangumiConfig.max_items_per_day
    return raw if isinstance(raw, int) and not isinstance(raw, bool) else 0


async def _post_schedule_message(
    sessions: list[FetchedSessionInfo],
    text_chain: MessageChain,
    render_images: Callable[[Locale, bool], Awaitable[list[ImageElement] | None]],
) -> None:
    if not is_webrender_available():
        await Bot.post_message("bangumi", text_chain, session_list=sessions)
        return

    image_cache: dict[tuple[str, bool], list[ImageElement] | None] = {}
    for group in await Bot.group_sessions_by_channel(sessions):
        live_hops = [hop for hop in group if Alive.is_alive(hop.client_name)]
        if not live_hops:
            continue
        head = live_hops[0]
        if not head.support_image:
            await Bot.post_message("bangumi", text_chain, session_list=group)
            continue

        cache_key = (head.locale.locale, bool(head.dark_mode))
        if cache_key not in image_cache:
            image_cache[cache_key] = await render_images(head.locale, bool(head.dark_mode))
        images = image_cache[cache_key]
        if images:
            # 仅对队首所在平台形态派发图片，跨平台回退跳点仍回落至文本链。
            message: MessageChain | PlatformMessageChain = PlatformMessageChain.assign(
                {head.target_from: MessageChain.assign(images), "default": text_chain}
            )
            await Bot.post_message("bangumi", message, session_list=group)
        else:
            await Bot.post_message("bangumi", text_chain, session_list=group)


def _build_day_renderer(
    calendar: list[dict[str, Any]],
    weekday_id: int,
    *,
    is_today: bool,
    max_items: int,
) -> Callable[[Locale, bool], Awaitable[list[ImageElement] | None]]:
    async def _render(locale: Locale, dark_mode: bool) -> list[ImageElement] | None:
        return await render_day_image(
            calendar,
            weekday_id,
            locale=locale,
            is_today=is_today,
            max_items=max_items,
            dark_mode=dark_mode,
        )

    return _render


def _build_weekly_renderer(
    calendar: list[dict[str, Any]],
    *,
    max_items: int,
) -> Callable[[Locale, bool], Awaitable[list[ImageElement] | None]]:
    async def _render(locale: Locale, dark_mode: bool) -> list[ImageElement] | None:
        return await render_weekly_image(
            calendar,
            locale=locale,
            max_items=max_items,
            dark_mode=dark_mode,
        )

    return _render


bangumi = module(
    "bangumi",
    alias=["bgm", "anime", "xinfan"],
    developers=["cloudw233"],
    desc="{I18N:bangumi.help.desc}",
    doc=True,
    rss=True,
)


async def _fetch_calendar_for_command(msg: Bot.MessageSession):
    try:
        return await fetch_calendar()
    except Exception:
        if CoreConfig.debug:
            Logger.exception("Failed to fetch bangumi calendar.")
        else:
            Logger.warning("Failed to fetch bangumi calendar.")
        await msg.finish(I18NContext("bangumi.error.fetch_failed"))


async def _finish_day_schedule(
    msg: Bot.MessageSession,
    calendar: list[dict[str, Any]],
    weekday_id: int,
    *,
    is_today: bool,
    max_items: int,
) -> None:
    text_chain = build_day_message(calendar, weekday_id, is_today=is_today, max_items=max_items)
    if msg.session_info.support_image and is_webrender_available():
        images = await render_day_image(
            calendar,
            weekday_id,
            locale=msg.session_info.locale,
            is_today=is_today,
            max_items=max_items,
            dark_mode=bool(msg.session_info.dark_mode),
        )
        if images:
            await msg.finish(MessageChain.assign(images))
    await msg.finish(text_chain)


async def _finish_weekly_schedule(
    msg: Bot.MessageSession,
    calendar: list[dict[str, Any]],
    *,
    max_items: int,
) -> None:
    text_chain = build_weekly_message(calendar, max_items=max_items)
    if msg.session_info.support_image and is_webrender_available():
        images = await render_weekly_image(
            calendar,
            locale=msg.session_info.locale,
            max_items=max_items,
            dark_mode=bool(msg.session_info.dark_mode),
        )
        if images:
            await msg.finish(MessageChain.assign(images))
    await msg.finish(text_chain)


@bangumi.command("[<day>] {{I18N:bangumi.help.command}}")
async def _(msg: Bot.MessageSession, day: str | None = None):
    raw_day = day.strip().lower() if isinstance(day, str) else ""
    is_weekly = is_weekly_arg(raw_day)
    is_today = not raw_day or raw_day == "today"

    weekday_id: int | None
    if is_weekly:
        weekday_id = None
    elif is_today:
        weekday_id = msg.session_info.now().isoweekday()
    else:
        weekday_id = parse_weekday_arg(raw_day)
        if weekday_id is None:
            await msg.finish(I18NContext("bangumi.error.invalid_day"))

    calendar = await _fetch_calendar_for_command(msg)
    max_items = _configured_max_items()
    if is_weekly:
        await _finish_weekly_schedule(msg, calendar, max_items=max_items)
        return

    assert weekday_id is not None
    await _finish_day_schedule(msg, calendar, weekday_id, is_today=is_today, max_items=max_items)


@bangumi.command("week {{I18N:bangumi.help.weekly}}", priority=2)
async def _(msg: Bot.MessageSession):
    calendar = await _fetch_calendar_for_command(msg)
    await _finish_weekly_schedule(msg, calendar, max_items=_configured_max_items())


@bangumi.schedule(_build_cron_trigger(BangumiConfig.push_crontab, DEFAULT_PUSH_CRONTAB, "push_crontab"))
async def _():
    sessions, calendar = await _load_push_context()
    if not sessions or calendar is None:
        return

    weekday_id = core_now().isoweekday()
    max_items = _configured_max_items()
    chain = build_day_message(calendar, weekday_id, is_today=True, max_items=max_items)
    await _post_schedule_message(
        sessions,
        chain,
        _build_day_renderer(calendar, weekday_id, is_today=True, max_items=max_items),
    )
    Logger.info(f"Pushed daily bangumi schedule for weekday {weekday_id} to {len(sessions)} session(s).")


@bangumi.schedule(
    _build_cron_trigger(BangumiConfig.weekly_push_crontab, DEFAULT_WEEKLY_PUSH_CRONTAB, "weekly_push_crontab")
)
async def _():
    sessions, calendar = await _load_push_context()
    if not sessions or calendar is None:
        return

    max_items = _configured_max_items()
    chain = build_weekly_message(calendar, max_items=max_items)
    await _post_schedule_message(
        sessions,
        chain,
        _build_weekly_renderer(calendar, max_items=max_items),
    )
    Logger.info(f"Pushed weekly bangumi schedule to {len(sessions)} session(s).")
