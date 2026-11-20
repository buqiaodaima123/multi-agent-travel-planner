import os
from pathlib import Path
import sys
import time
from urllib.request import Request, urlopen


def main():
    sys.path.insert(0, str(Path(__file__).parent / "backend"))
    service = sys.argv[1]
    if service == "agent":
        from app.internal_auth import sign_request
        now = str(int(time.time()))
        path = "/api/health"
        signature = sign_request(os.environ["TRAVEL_INTERNAL_SECRET"], "GET", path, now)
        request = Request("http://127.0.0.1:8011"+path, headers={
            "X-Internal-Actor": "local_health", "X-Internal-Timestamp": now, "X-Internal-Signature": signature,
        })
        with urlopen(request, timeout=4) as response:
            return response.status != 200
    if service == "worker":
        return time.time() - Path("/tmp/travel-worker.ready").stat().st_mtime > 15
    return 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        raise SystemExit(1) from None
