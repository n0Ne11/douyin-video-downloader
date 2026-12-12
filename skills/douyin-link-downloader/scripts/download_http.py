from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from time import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler

from download_errors import DownloadError


def retry_time(value: str | None) -> int | None:
    if not value:
        return None
    try:
        value = value.strip()
        return int(time()) + int(value) if value.isdecimal() else int(parsedate_to_datetime(value).timestamp())
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def status_error(status: int, retry_after: str | None) -> DownloadError:
    if status == 429:
        return DownloadError("作品页或媒体服务器返回限流，请稍后重试", "rate_limited", retry_time(retry_after))
    if status in {401, 403}:
        return DownloadError(f"作品或媒体请求被拒绝（HTTP {status}）", "access_denied")
    if status in {404, 410}:
        return DownloadError(f"作品或媒体地址不可用（HTTP {status}）", "unavailable")
    if status in {408, 504}:
        return DownloadError(f"页面或媒体请求超时（HTTP {status}）", "network_timeout")
    return DownloadError(f"页面或媒体请求失败（HTTP {status}）", "network_error")


@contextmanager
def request_errors():
    try:
        yield
    except HTTPError as error:
        retry_after = error.headers.get("Retry-After") if error.headers else None
        raise status_error(error.code, retry_after) from error
    except (OSError, HTTPException) as error:
        reason = error.reason if isinstance(error, URLError) else error
        if isinstance(reason, TimeoutError):
            raise DownloadError("页面或媒体请求超时", "network_timeout") from error
        raise DownloadError("页面或媒体连接失败", "network_error") from error


class AllowedRedirects(HTTPRedirectHandler):
    def __init__(self, allow: Callable[[str], bool]):
        self.allow = allow

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not self.allow(newurl):
            raise DownloadError("跳转目标超出了作品或媒体域名范围", "invalid_link")
        return super().redirect_request(req, fp, code, msg, headers, newurl)
