import asyncio
import time

import orjson

from core.builtins.message.internal import I18NContext, Plain
from core.constants.exceptions import ExternalException
from core.logger import Logger
from core.utils.http import post_url, get_url
from core.utils.image import cb64imglst
from core.utils.web_render import web_render, ElementScreenshotOptions

elements = ["div[class^='MuiContainer-root']"]

spx_cache: dict = {}
SPX_CACHE_TTL = 3600
SPX_CACHE_RETRY = 60
_spx_next_refresh = 0.0
_spx_lock = asyncio.Lock()


async def _refresh_spx_cache() -> None:
    """按间隔刷新翻译词库；并发请求共享同一次刷新，失败后短暂退避。"""
    global _spx_next_refresh
    now = time.monotonic()
    if now < _spx_next_refresh:
        return
    async with _spx_lock:
        now = time.monotonic()
        if now < _spx_next_refresh:
            return
        try:
            get_spx = await get_url(
                "https://spxx-db.teahouse.team/crowdin/zh-CN/zh_CN.json", 200, attempt=1, timeout=10
            )
            data = orjson.loads(get_spx) if get_spx else None
            if not isinstance(data, dict):
                raise ValueError("Invalid translation cache payload")
            # 解析成功后再替换，避免损坏的响应先清空现有缓存。
            spx_cache.clear()
            spx_cache.update(data)
            _spx_next_refresh = time.monotonic() + SPX_CACHE_TTL
        except Exception:
            Logger.exception("[Bugtracker] Failed to refresh translation cache: ")
            _spx_next_refresh = time.monotonic() + SPX_CACHE_RETRY


async def make_screenshot(page_link):
    elements_ = elements.copy()
    Logger.info("[WebRender] Generating element screenshot...")
    try:
        imgs = await web_render.element_screenshot(ElementScreenshotOptions(url=page_link, element=elements_))
        if imgs:
            return cb64imglst(imgs, bot_img=True)
        return False
    except Exception:
        Logger.exception("[WebRender] Generation Failed.")
        return False


async def bugtracker_get(msg, mojira_id: str):
    data = {}
    id_ = mojira_id.upper()

    try:
        get_json = await post_url(
            "https://bugs.mojang.com/api/jql-search-post",
            orjson.dumps(
                {
                    "advanced": True,
                    "project": id_.split("-", 1)[0],
                    "search": f"key = {id_}",
                    "maxResults": 1,
                }
            ),
            201,
            headers={"Content-Type": "application/json"},
        )
        issues = orjson.loads(get_json).get("issues", [])
        # 项目或漏洞不存在时接口返回空列表，须就地转为提示，否则空值会流入下方的字段解析。
        if not issues:
            return I18NContext("bugtracker.message.get_failed"), None
        load_json = issues[0]
    except ExternalException as e:
        if str(e).startswith("500"):
            return I18NContext("bugtracker.message.error.server"), None
        raise e
    except Exception as e:
        raise e
    if msg.session_info.locale.locale == "zh_cn":
        await _refresh_spx_cache()
    if id_ in spx_cache and msg.session_info.locale.locale == "zh_cn":
        data["translation"] = spx_cache[id_]
    errmsg = ""
    if get_json:
        if "errorMessages" in load_json:
            for msgs in load_json["errorMessages"]:
                errmsg += "\n" + msgs
        else:
            if "key" in load_json:
                data["title"] = f"[{load_json['key']}] "
            if "fields" in load_json:
                fields = load_json["fields"]
                if "summary" in fields:
                    data["title"] = (
                        data["title"]
                        + fields["summary"]
                        + (f" (spx: {data['translation']})" if data.get("translation", False) else "")
                    )
                if "issuetype" in fields:
                    data["type"] = fields["issuetype"]["name"]
                if "status" in fields:
                    data["status"] = fields["status"]["name"]
                if "project" in fields:
                    data["project"] = fields["project"]["name"]
                if "resolution" in fields:
                    data["resolution"] = fields["resolution"]["name"] if fields["resolution"] else "Unresolved"
                # 须判非空而非仅判键在：未关联版本的漏洞该字段为空列表，
                # 空列表上取首尾元素会抛 IndexError
                if fields.get("versions"):
                    versions = fields["versions"]
                    verlist = []
                    for item in versions[:]:
                        verlist.append(item["name"])
                    if verlist[0] == verlist[-1]:
                        data["version"] = "Version: " + verlist[0]
                    else:
                        data["version"] = "Versions: " + verlist[0] + " ~ " + verlist[-1]
                data["link"] = f"https://bugs.mojang.com/browse/{id_.split('-', 1)[0]}/issues/" + id_
                if "customfield_12200" in fields:
                    if fields["customfield_12200"]:
                        data["priority"] = "Mojang Priority: " + fields["customfield_12200"]["value"]
                if "priority" in fields:
                    if fields["priority"]:
                        data["priority"] = "Priority: " + fields["priority"]["name"]
                if "fixVersions" in fields:
                    if data["status"] == "Resolved":
                        if fields["fixVersions"]:
                            data["fixversion"] = fields["fixVersions"][0]["name"]
    issue_link = None
    msglist = []
    if errmsg:
        msglist.append(errmsg)
    else:
        if title := data.get("title", ""):
            msglist.append(title)
        if type_ := data.get("type", ""):
            type_ = "Type: " + type_
            if status_ := data.get("status", False):
                if status_ in ["Open", "Resolved"]:
                    type_ = f"{type_} | Status: {status_}"
            msglist.append(type_)
        if project := data.get("project", ""):
            project = "Project: " + project
            msglist.append(project)
        if status_ := data.get("status", ""):
            if status_ not in ["Open", "Resolved"]:
                status_ = "Status: " + status_
                msglist.append(status_)
        if priority := data.get("priority", False):
            msglist.append(priority)
        if resolution := data.get("resolution", ""):
            resolution = "Resolution: " + resolution
            msglist.append(resolution)
        if fixversion := data.get("fixversion", ""):
            msglist.append("Fixed Version: " + fixversion)
        if version := data.get("version", False):
            msglist.append(version)
        if link := data.get("link", False):
            issue_link = link
    return Plain("\n".join(msglist)), issue_link
