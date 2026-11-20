"""可选 Unsplash 配图：只发送地名，不参与行程生成或事实核验。"""
from collections import OrderedDict
from threading import Lock
from time import monotonic
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx


def attribution_url(url):
    parts = urlsplit(url or "")
    if parts.scheme != "https" or parts.hostname not in {"unsplash.com", "www.unsplash.com"}:
        return None
    params = dict(parse_qsl(parts.query))
    params.update(utm_source="xingjian_travel", utm_medium="referral")
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(params), ""))


def image_url(url):
    parts = urlsplit(url or "")
    return url if parts.scheme == "https" and parts.hostname == "images.unsplash.com" else None


class PhotoService:
    def __init__(self, settings, *, transport=None):
        self.settings = settings
        self.transport = transport
        self._cache = OrderedDict()
        self._lock = Lock()

    def lookup(self, city, place=None):
        if self.settings.offline_demo:
            return {"status": "offline", "photo": None}
        key = self.settings.unsplash_access_key.get_secret_value().strip()
        if not key:
            return {"status": "unconfigured", "photo": None}
        # Unsplash 支持关键词检索；不拿泛化城市照片冒充指定景点。
        query = f"{city} {place}" if place else city
        with self._lock:
            cached = self._cache.get(query)
            if cached and cached[0] > monotonic():
                self._cache.move_to_end(query)
                return cached[1]
        result = {"status": "unavailable", "photo": None}
        try:
            with httpx.Client(timeout=8, transport=self.transport, follow_redirects=False) as client:
                headers = {"Authorization": f"Client-ID {key}", "Accept-Version": "v1"}
                response = client.get("https://api.unsplash.com/search/photos", headers=headers,
                    params={"query": query, "per_page": 1, "orientation": "landscape", "content_filter": "high"})
                response.raise_for_status()
                results = response.json().get("results", [])
                if not results:
                    result = {"status": "empty", "photo": None}
                else:
                    raw = results[0]
                    urls, user, links = raw.get("urls", {}), raw.get("user", {}), raw.get("links", {})
                    thumb, regular = image_url(urls.get("small")), image_url(urls.get("regular"))
                    author_url = attribution_url(user.get("links", {}).get("html"))
                    page_url = attribution_url(links.get("html"))
                    download = urlsplit(links.get("download_location") or "")
                    if (thumb and regular and author_url and page_url and raw.get("id") and user.get("name")
                            and download.scheme == "https" and download.hostname == "api.unsplash.com"
                            and download.path == f"/photos/{raw['id']}/download"):
                        # 自动选入封面/景点卡也属于使用图片，按官方要求登记使用。
                        tracked = client.get(links["download_location"], headers=headers)
                        tracked.raise_for_status()
                        result = {"status": "ready", "photo": {"id": raw["id"], "thumb": thumb,
                            "regular": regular, "alt": raw.get("alt_description") or raw.get("description") or query,
                            "photographer": user["name"], "photographer_url": author_url, "source_url": page_url,
                            "label": place or city, "notice": "Unsplash 检索配图，仅供参考"}}
        except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
            # 可选图片不可用时，规划、核验、导出和文字行程仍按原路径工作。
            pass
        with self._lock:
            self._cache[query] = (monotonic() + (86400 if result["status"] in {"ready", "empty"} else 60), result)
            self._cache.move_to_end(query)
            while len(self._cache) > 256:
                self._cache.popitem(last=False)
        return result
