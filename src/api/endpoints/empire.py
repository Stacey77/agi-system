"""Empire commercial MVP endpoints (/api/v1/empire).

Operator routes sit behind the app's existing API-key / JWT middleware.
Client routes additionally require ``X-Tenant-Key``, the key issued once at
onboarding.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from src.empire import PLANS, EmpireService
from src.empire.service import EmpireError, NotFound

router = APIRouter(prefix="/api/v1/empire", tags=["empire"])
pages = APIRouter(tags=["empire"], include_in_schema=False)

_WEB = Path(__file__).resolve().parents[2] / "empire" / "web"


def _page(name: str) -> HTMLResponse:
    return HTMLResponse((_WEB / name).read_text(encoding="utf-8"))


@pages.get("/empire")
def landing_page() -> HTMLResponse:
    return _page("landing.html")


@pages.get("/empire/portal")
def portal_page() -> HTMLResponse:
    return _page("portal.html")


@pages.get("/empire/console")
def console_page() -> HTMLResponse:
    return _page("console.html")


def _svc(request: Request) -> EmpireService:
    svc = getattr(request.app.state, "empire", None)
    if svc is None:
        svc = request.app.state.empire = EmpireService()
    return svc


def _raise(exc: Exception) -> HTTPException:
    if isinstance(exc, NotFound):
        return HTTPException(404, str(exc.args[0]))
    return HTTPException(422, str(exc))


class OnboardRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    email: str = Field(max_length=254)
    plan: str = "pilot"
    notes: str = Field(default="", max_length=500)


class UsageRequest(BaseModel):
    metric: str
    qty: int = Field(1, ge=1, le=10_000)


class PlanRequest(BaseModel):
    plan: str


@router.get("/plans")
def plans() -> list[dict[str, Any]]:
    return [
        {
            "key": p.key,
            "name": p.name,
            "base_usd": p.base_usd,
            "recurring": p.recurring,
            "included": p.included,
            "overage_usd": p.overage_usd,
        }
        for p in PLANS.values()
    ]


# ---- operator -----------------------------------------------------------
@router.post("/clients", status_code=201)
def onboard(body: OnboardRequest, request: Request) -> dict[str, Any]:
    try:
        client, key = _svc(request).onboard(
            body.name, body.email, body.plan, body.notes
        )
    except EmpireError as exc:
        raise _raise(exc) from exc
    return {"client": client.public(), "client_key": key}


@router.get("/clients")
def list_clients(request: Request) -> list[dict[str, Any]]:
    return [c.public() for c in _svc(request).clients.values()]


@router.post("/clients/{client_id}/usage", status_code=202)
def record_usage(
    client_id: str, body: UsageRequest, request: Request
) -> dict[str, Any]:
    try:
        _svc(request).record_usage(client_id, body.metric, body.qty)
    except (EmpireError, NotFound) as exc:
        raise _raise(exc) from exc
    return {"ok": True}


@router.put("/clients/{client_id}/plan")
def change_plan(client_id: str, body: PlanRequest, request: Request) -> dict[str, Any]:
    try:
        return _svc(request).set_plan(client_id, body.plan).public()
    except (EmpireError, NotFound) as exc:
        raise _raise(exc) from exc


@router.get("/clients/{client_id}/invoice")
def invoice(client_id: str, request: Request) -> dict[str, Any]:
    try:
        return _svc(request).invoice(client_id)
    except NotFound as exc:
        raise _raise(exc) from exc


@router.get("/audit")
def audit(request: Request) -> dict[str, Any]:
    ok, bad = _svc(request).audit.verify()
    return {
        "chain_ok": ok,
        "first_bad_seq": bad,
        "events": len(_svc(request).audit.events),
    }


# ---- client portal ------------------------------------------------------
def _client(request: Request, key: str | None):
    client = _svc(request).client_for_key(key or "")
    if client is None:
        raise HTTPException(401, "invalid or missing X-Tenant-Key")
    return client


@router.get("/portal/me")
def portal_me(
    request: Request, x_tenant_key: str | None = Header(default=None)
) -> dict[str, Any]:
    client = _client(request, x_tenant_key)
    return {"client": client.public(), "invoice": _svc(request).invoice(client.id)}


@router.post("/portal/usage", status_code=202)
def portal_usage(
    body: UsageRequest,
    request: Request,
    x_tenant_key: str | None = Header(default=None),
) -> dict[str, Any]:
    client = _client(request, x_tenant_key)
    try:
        _svc(request).record_usage(client.id, body.metric, body.qty)
    except EmpireError as exc:
        raise _raise(exc) from exc
    return {"ok": True}
