"""每日新番放送时间表查询与定时推送模块。"""

from core.builtins.bot import Bot
from core.builtins.message.internal import I18NContext
from core.component import module
from core.config.core import CoreConfig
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


bangumi = module(
    "bangumi",
    alias=["bgm", "anime", "xinfan"],
    developers=["AkariBot"],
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
        chain = build_weekly_message(calendar, max_items=max_items)
    else:
        assert weekday_id is not None
        chain = build_day_message(calendar, weekday_id, is_today=is_today, max_items=max_items)
    await msg.finish(chain)


# 独立注册 week 子命令，使帮助文档显式展示每周推送的主动查询入口。
@bangumi.command("week {{I18N:bangumi.help.weekly}}", priority=2)
async def _(msg: Bot.MessageSession):
    calendar = await _fetch_calendar_for_command(msg)
    chain = build_weekly_message(calendar, max_items=_configured_max_items())
    await msg.finish(chain)


@bangumi.schedule(_build_cron_trigger(BangumiConfig.push_crontab, DEFAULT_PUSH_CRONTAB, "push_crontab"))
async def _():
    sessions, calendar = await _load_push_context()
    if not sessions or calendar is None:
        return

    weekday_id = core_now().isoweekday()
    chain = build_day_message(calendar, weekday_id, is_today=True, max_items=_configured_max_items())
    await Bot.post_message("bangumi", chain, session_list=sessions)
    Logger.info(f"Pushed daily bangumi schedule for weekday {weekday_id} to {len(sessions)} session(s).")


@bangumi.schedule(
    _build_cron_trigger(BangumiConfig.weekly_push_crontab, DEFAULT_WEEKLY_PUSH_CRONTAB, "weekly_push_crontab")
)
async def _():
    sessions, calendar = await _load_push_context()
    if not sessions or calendar is None:
        return

    chain = build_weekly_message(calendar, max_items=_configured_max_items())
    await Bot.post_message("bangumi", chain, session_list=sessions)
    Logger.info(f"Pushed weekly bangumi schedule to {len(sessions)} session(s).")
