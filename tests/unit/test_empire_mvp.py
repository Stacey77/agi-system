"""Tests for the Empire commercial MVP (service + HTTP routes)."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.endpoints.empire import pages, router
from src.empire import PLANS, EmpireService
from src.empire.service import EmpireError, NotFound


def _svc() -> EmpireService:
    return EmpireService()


# ---- service -----------------------------------------------------------
def test_onboard_returns_key_once_and_stores_only_hash():
    svc = _svc()
    client, key = svc.onboard("Acme Dental", "ops@acme.test", "pilot")
    assert key.startswith("nk_acme-dental_")
    assert key not in client.key_hash
    assert svc.client_for_key(key).id == client.id
    assert svc.client_for_key("nk_wrong") is None
    assert svc.client_for_key("") is None


def test_onboard_validates_input():
    svc = _svc()
    with pytest.raises(EmpireError):
        svc.onboard("  ", "a@b.co", "pilot")
    with pytest.raises(EmpireError):
        svc.onboard("Acme", "not-an-email", "pilot")
    with pytest.raises(EmpireError):
        svc.onboard("Acme", "a@b.co", "gold")


def test_invoice_base_and_overage_pilot():
    svc = _svc()
    c, _ = svc.onboard("Pilot Co", "a@b.co", "pilot")
    svc.record_usage(c.id, "agent_run", 600)
    inv = svc.invoice(c.id)
    assert inv["status"] == "draft"
    assert inv["lines"][0]["amount_usd"] == 1500.0
    assert inv["lines"][1] == {
        "description": "agent_run overage",
        "qty": 100,
        "unit_usd": 0.05,
        "amount_usd": 5.0,
    }
    assert inv["total_usd"] == 1505.0


def test_retainer_is_monthly_and_plan_change_applies():
    svc = _svc()
    c, _ = svc.onboard("Retain Co", "a@b.co", "pilot")
    svc.set_plan(c.id, "retainer")
    inv = svc.invoice(c.id)
    assert inv["lines"][0]["description"] == "Retainer (monthly)"
    assert inv["total_usd"] == PLANS["retainer"].base_usd


def test_usage_rejects_unknown_metric_and_bad_qty():
    svc = _svc()
    c, _ = svc.onboard("U Co", "a@b.co", "pilot")
    with pytest.raises(EmpireError):
        svc.record_usage(c.id, "gpu_hour", 1)
    with pytest.raises(EmpireError):
        svc.record_usage(c.id, "agent_run", 0)
    with pytest.raises(NotFound):
        svc.record_usage("nobody", "agent_run", 1)


def test_audit_chain_verifies_and_detects_tampering():
    svc = _svc()
    c, _ = svc.onboard("Audit Co", "a@b.co", "pilot")
    svc.record_usage(c.id, "agent_run", 3)
    assert svc.audit.verify() == (True, None)
    svc.audit.events[1]["detail"]["qty"] = 999
    ok, bad = svc.audit.verify()
    assert ok is False and bad == 1


def test_save_and_load_roundtrip(tmp_path):
    svc = _svc()
    c, key = svc.onboard("Persist Co", "a@b.co", "strategy")
    path = tmp_path / "state.json"
    svc.save(path)
    loaded = EmpireService.load(path)
    assert loaded.client_for_key(key).id == c.id
    assert loaded.audit.verify() == (True, None)


# ---- HTTP --------------------------------------------------------------
@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(router)
    app.include_router(pages)
    return TestClient(app)


def test_onboard_then_portal_with_client_key(client):
    r = client.post(
        "/api/v1/empire/clients",
        json={"name": "River Clinic", "email": "it@river.test", "plan": "pilot"},
    )
    assert r.status_code == 201, r.text
    body = r.json()
    key = body["client_key"]
    cid = body["client"]["id"]
    assert "client_key" not in body["client"]

    me = client.get("/api/v1/empire/portal/me", headers={"X-Tenant-Key": key})
    assert me.status_code == 200
    assert me.json()["client"]["id"] == cid
    assert me.json()["invoice"]["total_usd"] == 1500.0


def test_portal_rejects_missing_or_wrong_key(client):
    assert client.get("/api/v1/empire/portal/me").status_code == 401
    assert (
        client.get(
            "/api/v1/empire/portal/me", headers={"X-Tenant-Key": "nk_nope"}
        ).status_code
        == 401
    )


def test_portal_usage_is_scoped_to_the_key_holder(client):
    a = client.post(
        "/api/v1/empire/clients",
        json={"name": "Alpha", "email": "a@a.co", "plan": "pilot"},
    ).json()
    b = client.post(
        "/api/v1/empire/clients",
        json={"name": "Bravo", "email": "b@b.co", "plan": "pilot"},
    ).json()
    r = client.post(
        "/api/v1/empire/portal/usage",
        json={"metric": "agent_run", "qty": 7},
        headers={"X-Tenant-Key": a["client_key"]},
    )
    assert r.status_code == 202
    alpha = client.get(f"/api/v1/empire/clients/{a['client']['id']}/invoice").json()
    bravo = client.get(f"/api/v1/empire/clients/{b['client']['id']}/invoice").json()
    assert alpha["usage"] == {"agent_run": 7}
    assert bravo["usage"] == {}


def test_operator_routes_validate_and_404(client):
    assert (
        client.post(
            "/api/v1/empire/clients",
            json={"name": "X", "email": "bad", "plan": "pilot"},
        ).status_code
        == 422
    )
    assert client.get("/api/v1/empire/clients/nope/invoice").status_code == 404
    assert (
        client.post(
            "/api/v1/empire/clients/nope/usage", json={"metric": "agent_run", "qty": 1}
        ).status_code
        == 404
    )


def test_plans_endpoint_lists_three_tiers(client):
    plans = client.get("/api/v1/empire/plans").json()
    assert [p["key"] for p in plans] == ["strategy", "pilot", "retainer"]


def test_pages_are_served(client):
    for path, marker in [
        ("/empire", "Private AI"),
        ("/empire/portal", "Client portal"),
        ("/empire/console", "Operator console"),
    ]:
        r = client.get(path)
        assert r.status_code == 200
        assert marker in r.text
