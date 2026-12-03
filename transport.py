import asyncio
import json
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener


class ApiError(Exception):
    def __init__(self, status, code="", retry_after=0, response_format=None):
        self.status = status
        self.code = code
        self.retry_after = retry_after
        self.response_format = response_format
        super().__init__(f"HTTP {status}")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def fetch(url, params, body, headers, timeout):
    if params:
        url += "?" + urlencode(params)
    headers = {"Accept": "application/json", **(headers or {})}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    try:
        with build_opener(NoRedirect()).open(Request(url, data, headers), timeout=timeout) as response:
            return json.load(response)
    except HTTPError as error:
        with error:
            try:
                payload = json.load(error)
            except (ValueError, OSError):
                payload = None
            response_format = "JSON" if isinstance(payload, dict) else "ответ без JSON-объекта"
            if error.headers.get("cf-mitigated") == "challenge":
                response_format = "Cloudflare требует проверку"
            if not isinstance(payload, dict):
                payload = {}
            parameters = payload.get("parameters")
            retry = ((parameters.get("retry_after") if isinstance(parameters, dict) else None)
                     or error.headers.get("Retry-After")
                     or error.headers.get("X-RateLimit-Reset") or 0)
            try:
                retry = int(retry)
            except (ValueError, TypeError):
                retry = 0
            code = payload.get("code") or payload.get("description") or payload.get("message", "")
            raise ApiError(error.code, code if isinstance(code, str) else "", retry,
                           response_format=response_format) from None
    except (URLError, OSError, ValueError):
        raise ApiError(0) from None


async def request(url, *, params=None, body=None, headers=None, timeout=15):
    return await asyncio.to_thread(fetch, url, params, body, headers, timeout)


class Telegram:
    def __init__(self, token):
        self.url = f"https://api.telegram.org/bot{token}/"

    async def call(self, method, **body):
        response = await request(self.url + method, body=body,
                                 timeout=35 if method == "getUpdates" else 10)
        if not response["ok"]:
            raise ApiError(response["error_code"], response.get("description", ""),
                           response.get("parameters", {}).get("retry_after", 0))
        return response["result"]

    async def send(self, user_id, text, **kwargs):
        return await self.call("sendMessage", chat_id=user_id, text=text, **kwargs)
