"""Aggregate spend cap for paid OpenRouter requests.

Enabled by setting ``LLM_SPEND_CAP_USD`` and ``LLM_SPEND_LEDGER_PATH``. Before
*every* paid HTTP request the adapter reserves a conservative worst-case cost
(highest-priced endpoint for the model x prompt bytes + the full completion
allowance). Requests that cannot be priced, or that would exceed the remaining
headroom, are refused before any network call. Settled spend and in-flight
reservations are persisted in one file-locked ledger so several processes
(e.g. a local pilot and a production run) draw on the same cap.

Uncertain outcomes (timeouts, cancellations, 5xx) stay counted at the reserved
worst case. Use ``python -m llm_pop_quiz_bench.core.budget status|reconcile``.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

CAP_ENV = "LLM_SPEND_CAP_USD"
LEDGER_ENV = "LLM_SPEND_LEDGER_PATH"
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
_EPSILON = 1e-9


class BudgetError(RuntimeError):
    """A paid request was refused (or the cap was breached); never retried."""


def _price(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return number


@dataclass(frozen=True)
class Route:
    """Conservative pricing/capability envelope across every endpoint of a model."""

    model: str
    served_names: frozenset[str]
    prompt: float
    completion: float
    request: float
    max_completion_tokens: int | None
    supported: frozenset[str]
    providers: tuple[str, ...]

    def estimate(self, prompt_bytes: int, max_tokens: int) -> float:
        return prompt_bytes * self.prompt + max_tokens * self.completion + self.request


def parse_route(model: str, data: dict[str, Any], prompt_bytes_bound: int = 0) -> Route:
    endpoints = [e for e in (data.get("endpoints") or []) if isinstance(e, dict)]
    if not endpoints:
        raise BudgetError(f"No priced endpoints for {model}; refusing to spend.")
    prompt = completion = request = 0.0
    supported: set[str] | None = None
    names = {model}
    providers: list[str] = []
    max_completion = 0
    for endpoint in endpoints:
        pricing = endpoint.get("pricing") or {}
        tiers = [pricing] + [
            t for t in (pricing.get("overrides") or [])
            if isinstance(t, dict) and (_price(t.get("min_prompt_tokens")) or 0) <= prompt_bytes_bound
        ]
        for tier in tiers:
            p, c = _price(tier.get("prompt")), _price(tier.get("completion"))
            if p is None or c is None:
                raise BudgetError(f"Unknown price for {model} ({endpoint.get('provider_name')}); refusing to spend.")
            reasoning = _price(tier.get("internal_reasoning")) or 0.0
            prompt = max(prompt, p)
            completion = max(completion, c, reasoning)
        fee = _price(pricing.get("request"))
        request = max(request, fee or 0.0)
        params = endpoint.get("supported_parameters")
        if isinstance(params, list):
            supported = (supported or set()) | set(params)
        name = str(endpoint.get("name") or "")
        if "|" in name:
            names.add(name.split("|", 1)[1].strip())
        if endpoint.get("provider_name"):
            providers.append(str(endpoint["provider_name"]))
        max_completion = max(max_completion, int(endpoint.get("max_completion_tokens") or 0))
    return Route(
        model=model,
        served_names=frozenset(names),
        prompt=prompt,
        completion=completion,
        request=request,
        max_completion_tokens=max_completion or None,
        supported=frozenset(supported or ()),
        providers=tuple(sorted(set(providers))),
    )


_routes: dict[str, Route | None] = {}
_routes_lock = threading.Lock()


def fetch_route(model: str, *, strict: bool, prompt_bytes_bound: int = 0) -> Route | None:
    """Public (unauthenticated) per-model endpoint list. Cached per process.

    ``strict`` callers (spend guard on) get BudgetError when unknown; otherwise
    ``None`` is returned and callers fall back to unshaped behaviour.
    """
    with _routes_lock:
        if model in _routes and (_routes[model] is not None or not strict):
            return _routes[model]
    try:
        response = httpx.get(f"{OPENROUTER_BASE_URL}/models/{model}/endpoints", timeout=20)
        response.raise_for_status()
        route = parse_route(model, response.json().get("data") or {}, prompt_bytes_bound)
    except BudgetError:
        if strict:
            raise
        route = None
    except Exception as error:  # noqa: BLE001
        if strict:
            raise BudgetError(f"Cannot determine route cost for {model}: {error}") from error
        route = None
    with _routes_lock:
        _routes[model] = route
    return route


@dataclass(frozen=True)
class Reservation:
    id: str
    model: str
    usd: float


class SpendLedger:
    def __init__(self, path: Path, cap_usd: float) -> None:
        self.path = Path(path)
        self.cap_usd = cap_usd
        self.lock_path = self.path.with_name(self.path.name + ".lock")

    @contextmanager
    def _locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.lock_path, "a+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"cap_usd": self.cap_usd, "committed_usd": 0.0, "reservations": {}, "events": [], "halted": None}
        state = json.loads(self.path.read_text())
        if not isinstance(state.get("reservations"), dict) or _price(state.get("committed_usd")) is None:
            raise BudgetError("Spend ledger is corrupt; refusing to spend.")
        return state

    def _save(self, state: dict[str, Any]) -> None:
        temp = self.path.with_name(self.path.name + f".{os.getpid()}.tmp")
        temp.write_text(json.dumps(state, indent=1))
        os.replace(temp, self.path)

    @staticmethod
    def _reserved(state: dict[str, Any]) -> float:
        return sum(float(r["usd"]) for r in state["reservations"].values())

    def _cap(self, state: dict[str, Any]) -> float:
        return min(self.cap_usd, float(state.get("cap_usd", self.cap_usd)))

    def summary(self) -> dict[str, Any]:
        with self._locked():
            state = self._load()
            cap = self._cap(state)
            reserved = self._reserved(state)
            return {
                "cap_usd": cap,
                "committed_usd": round(state["committed_usd"], 6),
                "reserved_usd": round(reserved, 6),
                "headroom_usd": round(cap - state["committed_usd"] - reserved, 6),
                "in_flight": len(state["reservations"]),
                "requests": len(state["events"]),
                "halted": state.get("halted"),
            }

    def reserve(self, model: str, usd: float) -> Reservation:
        if not math.isfinite(usd) or usd < 0:
            raise BudgetError("Unknown request cost; refusing to spend.")
        with self._locked():
            state = self._load()
            if state.get("halted"):
                raise BudgetError(f"Spend halted: {state['halted']}")
            cap = self._cap(state)
            headroom = cap - state["committed_usd"] - self._reserved(state)
            if usd > headroom + _EPSILON:
                raise BudgetError(
                    f"Insufficient headroom for {model}: worst case ${usd:.4f} > ${headroom:.4f} remaining of ${cap:.2f}."
                )
            reservation = Reservation(uuid.uuid4().hex, model, usd)
            state["cap_usd"] = cap
            state["reservations"][reservation.id] = {
                "usd": usd, "model": model, "pid": os.getpid(), "ts": time.time(),
            }
            self._save(state)
            return reservation

    def settle(self, reservation: Reservation, actual_usd: float | None) -> None:
        """``actual_usd`` None keeps the reserved worst case as spent; 0 releases it."""
        with self._locked():
            state = self._load()
            held = state["reservations"].pop(reservation.id, None)
            if held is None:
                return
            charged = reservation.usd if actual_usd is None else actual_usd
            state["committed_usd"] = float(state["committed_usd"]) + charged
            state["events"].append({
                "ts": time.time(), "model": reservation.model,
                "reserved": round(reservation.usd, 8), "charged": round(charged, 8),
                "estimated": actual_usd is None,
            })
            if charged > reservation.usd + _EPSILON:
                state["halted"] = f"{reservation.model} cost ${charged:.6f} exceeded its reserved bound ${reservation.usd:.6f}"
            self._save(state)

    def reconcile(self) -> dict[str, Any]:
        """Count every orphaned in-flight reservation as spent (e.g. after a crash)."""
        with self._locked():
            state = self._load()
            for rid, held in list(state["reservations"].items()):
                state["committed_usd"] = float(state["committed_usd"]) + float(held["usd"])
                state["events"].append({
                    "ts": time.time(), "model": held["model"], "reserved": held["usd"],
                    "charged": held["usd"], "estimated": True, "reconciled": True,
                })
                del state["reservations"][rid]
            self._save(state)
        return self.summary()


def spend_guard() -> SpendLedger | None:
    """The configured ledger, or None when no cap is configured.

    A cap without a usable ledger path (or an invalid cap) fails closed.
    """
    raw_cap = os.environ.get(CAP_ENV, "").strip()
    raw_path = os.environ.get(LEDGER_ENV, "").strip()
    if not raw_cap and not raw_path:
        return None
    cap = _price(raw_cap)
    if cap is None or not raw_path:
        raise BudgetError(f"{CAP_ENV} and {LEDGER_ENV} must both be set to valid values; refusing to spend.")
    return SpendLedger(Path(raw_path), cap)


def main(argv: list[str]) -> int:
    guard = spend_guard()
    if guard is None or not argv or argv[0] not in {"status", "reconcile"}:
        print(f"usage: {CAP_ENV}=<usd> {LEDGER_ENV}=<path> python -m llm_pop_quiz_bench.core.budget status|reconcile")
        return 2
    print(json.dumps(guard.reconcile() if argv[0] == "reconcile" else guard.summary(), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
