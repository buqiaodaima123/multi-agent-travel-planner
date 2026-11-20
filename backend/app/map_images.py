"""高德官方静态底图：服务端持有 Web 服务 Key，浏览器只读取同源 PNG。"""

from collections import OrderedDict
from threading import BoundedSemaphore, Lock
from time import monotonic

import httpx

from app.errors import AppError, ConfigurationError


class MapImageService:
    URL = "https://restapi.amap.com/v3/staticmap"
    MAX_BYTES = 6 * 1024 * 1024
    CACHE_BYTES = 16 * 1024 * 1024

    def __init__(self, settings, *, transport=None):
        self.settings = settings
        self.transport = transport
        self._cache = OrderedDict()
        self._cache_bytes = 0
        self._lock = Lock()
        self._slots = BoundedSemaphore(4)

    def image(self, *, lon, lat, zoom, width, height):
        key = self.settings.amap_api_key.strip()
        if not key:
            raise ConfigurationError("地图底图未配置，请在服务端配置 AMAP_API_KEY 后重试")
        location = f"{lon:.6f},{lat:.6f}"
        cache_key = (location, zoom, width, height)
        with self._lock:
            cached = self._cache.get(cache_key)
            if cached and cached[0] > monotonic():
                self._cache.move_to_end(cache_key)
                return cached[1]
        if not self._slots.acquire(blocking=False):
            raise AppError("地图请求较多，请稍后重试", code="map_busy", status_code=429)
        try:
            data = self._fetch({"key": key, "location": location, "zoom": zoom,
                                "size": f"{width}*{height}", "scale": 1})
        finally:
            self._slots.release()
        with self._lock:
            previous = self._cache.pop(cache_key, None)
            if previous:
                self._cache_bytes -= len(previous[1])
            self._cache[cache_key] = (monotonic() + 300, data)
            self._cache_bytes += len(data)
            while len(self._cache) > 64 or self._cache_bytes > self.CACHE_BYTES:
                _, (_, removed) = self._cache.popitem(last=False)
                self._cache_bytes -= len(removed)
        return data

    def _fetch(self, params):
        try:
            with httpx.Client(timeout=8, trust_env=False, transport=self.transport,
                              follow_redirects=False) as client:
                with client.stream("GET", self.URL, params=params) as response:
                    response.raise_for_status()
                    chunks, length = [], 0
                    for chunk in response.iter_bytes():
                        length += len(chunk)
                        if length > self.MAX_BYTES:
                            raise AppError("地图图片超过大小限制", code="map_invalid_image", status_code=502)
                        chunks.append(chunk)
                    data = b"".join(chunks)
                    if not response.headers.get("content-type", "").lower().startswith("image/png") or not data.startswith(b"\x89PNG\r\n\x1a\n"):
                        # 高德鉴权/额度错误也可能返回 HTTP 200 JSON，不能当作图片成功。
                        raise AppError("高德底图暂不可用，请检查地图服务权限或调用额度后重试",
                                       code="map_provider_error", status_code=502)
                    return data
        except httpx.TimeoutException:
            raise AppError("高德底图加载超时，请重试", code="map_timeout", status_code=504) from None
        except httpx.HTTPError:
            # 不回传带有 Key 的上游 URL 或原始异常。
            raise AppError("暂时无法连接高德底图，请稍后重试", code="map_unavailable", status_code=502) from None
