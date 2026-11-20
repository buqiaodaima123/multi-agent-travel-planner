from io import BytesIO

import httpx
import pytest
from PIL import Image

from app.map_images import MapImageService


PARAMS = {"lon": 120.15, "lat": 30.25, "zoom": 12, "width": 320, "height": 240}


def png():
    output = BytesIO()
    Image.new("RGB", (320, 240), "white").save(output, format="PNG")
    return output.getvalue()


def install(client, handler):
    client.app.state.settings.amap_api_key = "server-only-test-key"
    client.app.state.map_images = MapImageService(client.app.state.settings,
                                                 transport=httpx.MockTransport(handler))


def test_map_returns_png_without_exposing_key_and_caches(client):
    calls = []
    content = png()

    def handler(request):
        calls.append(request)
        return httpx.Response(200, content=content, headers={"content-type": "image/png;charset=UTF-8"})

    install(client, handler)
    for _ in range(2):
        response = client.get("/api/map/image", params=PARAMS)
        assert response.status_code == 200
        assert response.content == content
        assert response.headers["content-type"] == "image/png"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert "server-only-test-key" not in str(response.headers)
    assert len(calls) == 1
    assert calls[0].url.host == "restapi.amap.com"
    assert calls[0].url.params["location"] == "120.150000,30.250000"
    assert calls[0].url.params["size"] == "320*240"
    assert calls[0].url.params["key"] == "server-only-test-key"


@pytest.mark.parametrize("field,value", [("lon", 181), ("lat", 86), ("zoom", 18),
                                         ("width", 1025), ("height", 0), ("lat", "nan")])
def test_invalid_viewport_does_not_call_provider(client, field, value):
    def handler(_):
        pytest.fail("invalid viewport reached provider")

    install(client, handler)
    assert client.get("/api/map/image", params={**PARAMS, field: value}).status_code == 422


def test_missing_key_is_explicit(client):
    response = client.get("/api/map/image", params=PARAMS)
    assert response.status_code == 409
    assert "AMAP_API_KEY" in response.json()["error"]["message"]


def test_provider_json_is_failure_even_when_http_status_is_ok(client):
    install(client, lambda _: httpx.Response(200, json={"status": "0", "info": "INVALID_USER_KEY"}))
    response = client.get("/api/map/image", params=PARAMS)
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "map_provider_error"


def test_timeout_is_redacted_and_retry_can_recover(client):
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ReadTimeout("failure at " + str(request.url), request=request)
        return httpx.Response(200, content=png(), headers={"content-type": "image/png"})

    install(client, handler)
    response = client.get("/api/map/image", params=PARAMS)
    assert response.status_code == 504
    assert response.json()["error"]["code"] == "map_timeout"
    assert "server-only-test-key" not in response.text
    assert client.get("/api/map/image", params=PARAMS).status_code == 200


def test_provider_http_error_does_not_echo_upstream_url(client):
    install(client, lambda _: httpx.Response(403))
    response = client.get("/api/map/image", params=PARAMS)
    assert response.status_code == 502
    assert "server-only-test-key" not in response.text
    assert "restapi.amap.com" not in response.text


def test_oversized_image_is_rejected(client):
    install(client, lambda _: httpx.Response(200, content=b"x" * (MapImageService.MAX_BYTES + 1),
                                            headers={"content-type": "image/png"}))
    response = client.get("/api/map/image", params=PARAMS)
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "map_invalid_image"
