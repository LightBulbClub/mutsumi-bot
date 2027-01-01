from core.builtins.config.decorator import on_module_config


@on_module_config("bangumi")
class BangumiConfig:
    api_url: str = "https://api.bgm.tv/calendar"
    push_crontab: str = "0 7 * * *"
    weekly_push_crontab: str = "0 7 * * MON"
    max_items_per_day: int = 0
    render_image: bool = True
