"""GET /health (SPEC.md §6.2) against a live server."""

import httpx


def test_health_text(server):
    r = httpx.get(f"{server}/health")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    assert r.text.strip() == "ok"


def test_health_json_via_accept_header(server):
    r = httpx.get(f"{server}/health", headers={"Accept": "application/json"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/json")
    assert r.json() == {"ok": True, "join_key_required": False}


def test_health_json_via_format_param(server):
    r = httpx.get(f"{server}/health", params={"format": "json"})
    assert r.json() == {"ok": True, "join_key_required": False}


def test_health_reports_join_key_required(make_server):
    base = make_server(join_key="sesame")
    assert httpx.get(f"{base}/health?format=json").json() == {"ok": True, "join_key_required": True}
    assert httpx.get(f"{base}/health").text.strip() == "ok"
