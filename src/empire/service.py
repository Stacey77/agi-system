"""Empire commercial MVP core: onboarding, billing drafts, audit chain.

State is held in memory and can be exported/loaded as JSON. Tenant API keys
are returned once at onboarding and stored only as SHA-256 hashes.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import threading
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

GENESIS = "0" * 64


@dataclass(frozen=True)
class Plan:
    key: str
    name: str
    base_usd: float
    recurring: bool
    included: dict[str, int] = field(default_factory=dict)
    overage_usd: dict[str, float] = field(default_factory=dict)


PLANS: dict[str, Plan] = {
    "strategy": Plan("strategy", "Strategy session", 300.0, False),
    "pilot": Plan(
        "pilot",
        "Pilot",
        1500.0,
        False,
        included={"agent_run": 500, "deployment": 2},
        overage_usd={"agent_run": 0.05, "deployment": 50.0},
    ),
    "retainer": Plan(
        "retainer",
        "Retainer",
        2000.0,
        True,
        included={"agent_run": 5000, "deployment": 10},
        overage_usd={"agent_run": 0.03, "deployment": 40.0},
    ),
}

METRICS = frozenset(k for p in PLANS.values() for k in p.included)


class EmpireError(ValueError):
    """Input or state error that the API maps to 4xx."""


class NotFound(KeyError):
    pass


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "client"


def _digest(
    seq: int,
    at: str,
    action: str,
    tenant: str | None,
    detail: dict[str, Any],
    prev: str,
) -> str:
    body = json.dumps(
        [seq, at, action, tenant, detail, prev], sort_keys=True, default=str
    )
    return hashlib.sha256(body.encode()).hexdigest()


class AuditLog:
    """Append-only, hash-chained log. Stores no client text, only metadata."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def record(
        self,
        action: str,
        tenant_id: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            detail = detail or {}
            prev = self.events[-1]["hash"] if self.events else GENESIS
            seq = len(self.events)
            at = datetime.now(UTC).isoformat()
            ev = {
                "seq": seq,
                "at": at,
                "action": action,
                "tenant_id": tenant_id,
                "detail": detail,
                "prev_hash": prev,
                "hash": _digest(seq, at, action, tenant_id, detail, prev),
            }
            self.events.append(ev)
            return ev

    def verify(self) -> tuple[bool, int | None]:
        prev = GENESIS
        for ev in self.events:
            want = _digest(
                ev["seq"], ev["at"], ev["action"], ev["tenant_id"], ev["detail"], prev
            )
            if ev["prev_hash"] != prev or ev["hash"] != want:
                return False, ev["seq"]
            prev = ev["hash"]
        return True, None

    def for_tenant(self, tenant_id: str) -> list[dict[str, Any]]:
        return [e for e in self.events if e["tenant_id"] == tenant_id]


@dataclass
class Client:
    id: str
    name: str
    email: str
    plan: str
    contact_notes: str
    key_hash: str
    usage: dict[str, int] = field(default_factory=dict)
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "email": self.email,
            "plan": self.plan,
            "created_at": self.created_at,
            "usage": dict(self.usage),
        }


class EmpireService:
    def __init__(self) -> None:
        self.clients: dict[str, Client] = {}
        self.audit = AuditLog()
        self._keys: dict[str, str] = {}  # sha256(key) -> client id

    # ---- onboarding -------------------------------------------------
    def onboard(
        self, name: str, email: str, plan: str, notes: str = ""
    ) -> tuple[Client, str]:
        name = name.strip()
        if not name:
            raise EmpireError("client name is required")
        if "@" not in email:
            raise EmpireError("contact email must be an email address")
        if plan not in PLANS:
            raise EmpireError(f"plan must be one of {sorted(PLANS)}")
        key = f"nk_{_slug(name)}_{secrets.token_urlsafe(24)}"
        key_hash = hashlib.sha256(key.encode()).hexdigest()
        c = Client(
            id=f"cli_{uuid.uuid4().hex[:10]}",
            name=name,
            email=email,
            plan=plan,
            contact_notes=notes[:500],
            key_hash=key_hash,
        )
        self.clients[c.id] = c
        self._keys[key_hash] = c.id
        self.audit.record("client.onboarded", c.id, {"plan": plan})
        return c, key

    def client_for_key(self, key: str) -> Client | None:
        if not key:
            return None
        cid = self._keys.get(hashlib.sha256(key.encode()).hexdigest())
        return self.clients.get(cid) if cid else None

    def get(self, client_id: str) -> Client:
        if client_id not in self.clients:
            raise NotFound(f"unknown client {client_id!r}")
        return self.clients[client_id]

    # ---- usage + billing --------------------------------------------
    def record_usage(self, client_id: str, metric: str, qty: int = 1) -> None:
        if metric not in METRICS:
            raise EmpireError(f"metric must be one of {sorted(METRICS)}")
        if qty < 1 or qty > 10_000:
            raise EmpireError("qty must be between 1 and 10000")
        c = self.get(client_id)
        c.usage[metric] = c.usage.get(metric, 0) + qty
        self.audit.record("usage.recorded", client_id, {"metric": metric, "qty": qty})

    def invoice(self, client_id: str) -> dict[str, Any]:
        c = self.get(client_id)
        plan = PLANS[c.plan]
        lines: list[dict[str, Any]] = [
            {
                "description": f"{plan.name} ({'monthly' if plan.recurring else 'one-time'})",
                "qty": 1,
                "unit_usd": plan.base_usd,
                "amount_usd": plan.base_usd,
            }
        ]
        for metric, used in sorted(c.usage.items()):
            over = max(0, used - plan.included.get(metric, 0))
            rate = plan.overage_usd.get(metric, 0.0)
            if over and rate:
                lines.append(
                    {
                        "description": f"{metric} overage",
                        "qty": over,
                        "unit_usd": rate,
                        "amount_usd": round(over * rate, 2),
                    }
                )
        total = round(sum(line["amount_usd"] for line in lines), 2)
        return {
            "client_id": c.id,
            "plan": plan.key,
            "status": "draft",
            "period": datetime.now(UTC).strftime("%Y-%m"),
            "usage": dict(c.usage),
            "included": plan.included,
            "lines": lines,
            "total_usd": total,
        }

    def set_plan(self, client_id: str, plan: str) -> Client:
        if plan not in PLANS:
            raise EmpireError(f"plan must be one of {sorted(PLANS)}")
        c = self.get(client_id)
        c.plan = plan
        self.audit.record("client.plan_changed", client_id, {"plan": plan})
        return c

    # ---- persistence (operator backup) -------------------------------
    def save(self, path: str | Path) -> None:
        data = {
            "clients": [c.__dict__ for c in self.clients.values()],
            "audit": self.audit.events,
        }
        Path(path).write_text(json.dumps(data, indent=2, default=str))

    @classmethod
    def load(cls, path: str | Path) -> EmpireService:
        svc = cls()
        data = json.loads(Path(path).read_text())
        for raw in data.get("clients", []):
            c = Client(**raw)
            svc.clients[c.id] = c
            svc._keys[c.key_hash] = c.id
        svc.audit.events = data.get("audit", [])
        return svc
