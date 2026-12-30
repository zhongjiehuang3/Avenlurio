import re
from dataclasses import dataclass

from aiohttp import web


DEFAULT_LANGUAGE = "en-GB"
SUPPORTED_LANGUAGES = {"en-GB", "zh-CN"}
MOBILE_AGENT = re.compile(r"\b(?:Android|iPhone|iPad|iPod|Mobile)\b", re.IGNORECASE)


@dataclass(frozen=True)
class BrowserOptions:
    language: str = DEFAULT_LANGUAGE
    mobile: bool = False

    @classmethod
    def for_client(cls, request, language):
        mobile = request.headers.get("Sec-CH-UA-Mobile") == "?1" or bool(
            MOBILE_AGENT.search(request.headers.get("User-Agent", ""))
        )
        return cls(language, mobile)


def language_from(data):
    if not isinstance(data, dict):
        raise web.HTTPBadRequest()
    if "language" in data:
        language = data["language"]
    else:
        language = DEFAULT_LANGUAGE
    if not isinstance(language, str) or language not in SUPPORTED_LANGUAGES:
        raise web.HTTPBadRequest()
    return language


async def start_options(request):
    if not request.can_read_body:
        return BrowserOptions()
    try:
        data = await request.json()
    except ValueError:
        raise web.HTTPBadRequest() from None
    language = language_from(data)
    if "mobile" in data:
        mobile = data["mobile"]
    else:
        mobile = False
    if not isinstance(mobile, bool):
        raise web.HTTPBadRequest()
    return BrowserOptions(language, mobile)
