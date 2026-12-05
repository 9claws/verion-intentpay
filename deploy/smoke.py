"""Exercise the public API through the actual listening server with payments disabled."""

import json
import sys
from http.cookiejar import CookieJar
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener

ORIGIN = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8000"
STUDIO = "/v1/stores/studio"
CRITERIA = {"budget_minor": 2500000, "needs": [
    {"role": "microphone", "quantity": 2},
    {"role": "interface", "quantity": 1, "min_capacity": 2},
    {"role": "headphones", "quantity": 2},
]}


def call(client, path, *, method="GET", body=None, expect=200, raw=False):
    request = Request(ORIGIN + path, method=method, headers={"Accept": "*/*"})
    if body is not None:
        request.add_header("Content-Type", "application/json")
        request.data = json.dumps(body).encode()
    try:
        response = client.open(request, timeout=15)
    except HTTPError as exc:
        response = exc
    with response:
        if response.status != expect:
            raise RuntimeError(f"{method} {path}: expected HTTP {expect}, got {response.status}")
        content = response.read()
    return content if raw else json.loads(content)


def smoke_client(origin):
    cookies = HTTPCookieProcessor(CookieJar())
    if urlsplit(origin).hostname in {"127.0.0.1", "localhost", "::1"}:
        return build_opener(ProxyHandler({}), cookies)
    return build_opener(cookies)


def main():
    first = smoke_client(ORIGIN)
    other = smoke_client(ORIGIN)
    assert call(first, "/health")["ok"]
    assert b"Verion IntentPay" in call(first, "/", raw=True)
    for path in ("/assets/app.css", "/assets/app.js", "/assets/favicon.svg", "/favicon.ico"):
        assert call(first, path, raw=True), f"Empty asset: {path}"
    workspace = call(first, "/v1/workspace")
    assert workspace["mode"] == "demo"
    assert {item["id"] for item in workspace["stores"]} == {"studio", "brew"}
    if any(item["payments"] for item in workspace["stores"]):
        raise SystemExit("Smoke check requires the public payment switch off")
    call(other, "/v1/workspace")
    assert call(first, "/v1/stores/brew/catalog")
    assert call(first, STUDIO + "/offers/quote", method="POST", body=CRITERIA)["amount_minor"] == 2750000
    intent = call(first, STUDIO + "/intents", method="POST",
                  body={"criteria": CRITERIA, "consent": True}, expect=201)
    path = STUDIO + "/intents/" + intent["id"]
    call(other, path, expect=404)
    assert call(first, STUDIO + "/demo-reprice", method="POST")["reassessed"] >= 1
    current = call(first, path)["offer"]
    assert (current["state"], current["amount_minor"]) == ("ready", 2450000)
    body = {"offer_version": current["version"], "confirmed": True}
    order = call(first, path + "/confirm", method="POST", body=body)
    assert order["state"] == "confirmed"
    assert call(first, path + "/confirm", method="POST", body=body)["id"] == order["id"]
    call(other, STUDIO + "/orders/" + order["id"], expect=404)
    print("OK: HTML/CSS/JS, two stores, session isolation, 27,500 → 24,500 RUB, idempotent confirmation, disabled writes")


if __name__ == "__main__":
    main()
