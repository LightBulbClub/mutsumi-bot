from pathlib import Path

import orjson

from core.builtins.bot import Bot
from core.builtins.message.internal import I18NContext, Plain
from core.component import module

# 3DS 型号数据随仓库分发、运行时只读，位于 assets/data。
data_path = Path(__file__).parent / "assets" / "data"

_records: list[dict] | None = None


def _load_records() -> list[dict]:
    """一次性载入随仓库分发的型号数据；文件运行时只读，无需每次命令重新解析。"""
    global _records
    if _records is None:
        records = []
        for file in data_path.glob("*.json"):
            records.extend(orjson.loads(file.read_text(encoding="utf-8")))
        _records = records
    return _records


threedsdb = module("3dsdb", desc="{I18N:threedsdb.help.desc}", developers=["OasisAkari"])


@threedsdb.command("<keywords> {{I18N:threedsdb.help.command}}")
async def _(msg: Bot.MessageSession, keywords: str):
    message_str = []
    i = 0
    if keywords.isdigit():
        for item in _load_records():
            if i >= 10:
                break
            if keywords in item.get("TitleID", ""):
                message_str += [f"{k}: {v}" for k, v in item.items()]
                message_str.append("\n")
                i += 1

    else:
        lowered = keywords.lower()
        for item in _load_records():
            if i >= 10:
                break
            if lowered in item.get("Name", "").lower():
                message_str += [f"{k}: {v}" for k, v in item.items()]
                message_str.append("\n")
                i += 1
    if message_str:
        await msg.finish(
            [
                Plain("\n".join(message_str)),
                *([I18NContext("threedsdb.message.limited_results")] if i >= 10 else []),
            ]
        )
    else:
        await msg.finish(I18NContext("threedsdb.message.no_results"))
