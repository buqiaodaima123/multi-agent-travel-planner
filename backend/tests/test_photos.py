"""真实 API 形状、署名和旅行内景点绑定。"""
import httpx

from app.config import Settings
from app.photos import PhotoService
from tests.helpers import FULL_REQ


def photo_payload():
    return {"results": [{"id": "abc", "alt_description": "西湖湖畔", "urls": {
        "small": "https://images.unsplash.com/photo-test?w=400",
        "regular": "https://images.unsplash.com/photo-test?w=1200"},
        "user": {"name": "测试摄影师", "links": {"html": "https://unsplash.com/@test"}},
        "links": {"html": "https://unsplash.com/photos/abc",
                  "download_location": "https://api.unsplash.com/photos/abc/download"}}]}


def test_photo_search_is_attributed_hotlinked_and_tracked(tmp_path):
    calls = []
    def handler(request):
        calls.append(request)
        assert request.headers["Authorization"] == "Client-ID test-key"
        if request.url.path == "/search/photos":
            assert request.url.params["query"] == "杭州 西湖"
            return httpx.Response(200, json=photo_payload())
        assert request.url.path == "/photos/abc/download"
        return httpx.Response(200, json={"url": "https://images.unsplash.com/photo-test"})
    settings = Settings(_env_file=None, offline_demo=False, unsplash_access_key="test-key", data_dir=tmp_path)
    photos = PhotoService(settings, transport=httpx.MockTransport(handler))
    result = photos.lookup("杭州", "西湖")
    assert result["status"] == "ready"
    photo = result["photo"]
    assert photo["thumb"].startswith("https://images.unsplash.com/")
    assert photo["source_url"].endswith("utm_source=xingjian_travel&utm_medium=referral")
    assert "utm_source=xingjian_travel" in photo["photographer_url"]
    assert len(calls) == 2
    assert photos.lookup("杭州", "西湖") == result
    assert len(calls) == 2


def test_photo_empty_and_bad_image_fall_back_to_text(tmp_path):
    settings = Settings(_env_file=None, offline_demo=False, unsplash_access_key="test-key", data_dir=tmp_path)
    empty = PhotoService(settings, transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"results": []})))
    assert empty.lookup("杭州")["status"] == "empty"
    bad = photo_payload()
    bad["results"][0]["urls"]["small"] = "https://other.example/photo"
    invalid = PhotoService(settings, transport=httpx.MockTransport(lambda _: httpx.Response(200, json=bad)))
    assert invalid.lookup("杭州")["status"] == "unavailable"
    assert invalid.lookup("杭州")["photo"] is None


def test_photo_api_only_uses_current_trip_sights(client, monkeypatch):
    view = client.post("/api/trips", json={"requirements": FULL_REQ}).json()
    trip_id = view["trip"]["id"]
    endpoint = f"/api/trips/{trip_id}/photos"
    assert client.get(endpoint).status_code == 422
    view = client.post(f"/api/trips/{trip_id}/respond", json={"action": "confirm"}).json()
    item = next(item for day in view["draft"]["days"] for item in day["items"] if item["type"] == "sight")
    result = client.get(endpoint, params={"item_id": item["id"]})
    assert result.status_code == 200
    assert result.json() == {"status": "offline", "photo": None}
    assert client.get(endpoint, params={"item_id": "not-a-sight"}).status_code == 404
