import asyncio
import pathlib
import sys

import httpx
import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from llm_pop_quiz_bench.adapters import openrouter_adapter as adapter_module
from llm_pop_quiz_bench.adapters.openrouter_adapter import OpenRouterAdapter
from llm_pop_quiz_bench.core import budget, experiments
from llm_pop_quiz_bench.core.budget import BudgetError, SpendLedger, parse_route
from llm_pop_quiz_bench.core.db_factory import connect


def endpoint(prompt, completion, params=("max_tokens", "temperature", "reasoning"), name="A | vendor/m-20260101"):
    return {
        "name": name, "provider_name": "A", "max_completion_tokens": 4000,
        "pricing": {"prompt": prompt, "completion": completion},
        "supported_parameters": list(params),
    }


def route(**kwargs):
    return parse_route("vendor/m", {"endpoints": [endpoint("0.000001", "0.000002", **kwargs)]})


def test_route_bounds_use_the_highest_priced_endpoint():
    parsed = parse_route("vendor/m", {"endpoints": [
        endpoint("0.000001", "0.000002"), endpoint("0.00001", "0.00004", params=("max_tokens",)),
    ]})
    assert (parsed.prompt, parsed.completion) == (0.00001, 0.00004)
    assert parsed.supported >= {"temperature", "reasoning", "max_tokens"}
    assert "vendor/m-20260101" in parsed.served_names
    assert parsed.estimate(1000, 100) == pytest.approx(1000 * 0.00001 + 100 * 0.00004)


@pytest.mark.parametrize("bad", ["-1", "", None, "NaN"])
def test_unknown_or_variable_price_refuses(bad):
    with pytest.raises(BudgetError):
        parse_route("vendor/m", {"endpoints": [endpoint(bad, "0.000002")]})
    with pytest.raises(BudgetError):
        parse_route("vendor/m", {"endpoints": []})


def test_ledger_enforces_aggregate_cap_across_instances(tmp_path):
    path = tmp_path / "ledger.json"
    first, second = SpendLedger(path, 1.0), SpendLedger(path, 1.0)
    held = first.reserve("m", 0.6)
    with pytest.raises(BudgetError, match="Insufficient headroom"):
        second.reserve("m", 0.5)  # in-flight reservation counts for every process
    first.settle(held, 0.1)
    second.reserve("m", 0.85)
    assert second.summary()["committed_usd"] == pytest.approx(0.1)
    with pytest.raises(BudgetError):
        second.reserve("m", float("nan"))


def test_uncertain_outcome_stays_at_worst_case_and_overrun_halts(tmp_path):
    ledger = SpendLedger(tmp_path / "ledger.json", 5.0)
    ledger.settle(ledger.reserve("m", 1.0), None)
    assert ledger.summary()["committed_usd"] == 1.0
    ledger.settle(ledger.reserve("m", 1.0), 0.0)
    assert ledger.summary()["committed_usd"] == 1.0
    ledger.settle(ledger.reserve("m", 1.0), 1.5)  # beyond its bound: stop everything
    with pytest.raises(BudgetError, match="halted"):
        ledger.reserve("m", 0.01)


def test_guard_requires_both_settings(monkeypatch, tmp_path):
    monkeypatch.delenv(budget.CAP_ENV, raising=False)
    monkeypatch.delenv(budget.LEDGER_ENV, raising=False)
    assert budget.spend_guard() is None
    monkeypatch.setenv(budget.CAP_ENV, "25")
    with pytest.raises(BudgetError):
        budget.spend_guard()
    monkeypatch.setenv(budget.LEDGER_ENV, str(tmp_path / "l.json"))
    assert budget.spend_guard().cap_usd == 25.0


class FakeClient:
    def __init__(self, response=None, error=None):
        self.calls = []
        self.response, self.error = response, error

    async def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append(json)
        if self.error:
            raise self.error
        return httpx.Response(200, json=self.response, request=httpx.Request("POST", "https://x/y"))


def reply(model="vendor/m-20260101", cost=0.001):
    return {
        "id": "gen-1", "model": model, "provider": "A",
        "choices": [{"message": {"content": '{"action":"X"}'}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": cost},
    }


def make_adapter(monkeypatch, client, parsed, tmp_path=None, cap=None):
    monkeypatch.setenv("TEST_KEY", "k")
    if cap is None:
        monkeypatch.delenv(budget.CAP_ENV, raising=False)
        monkeypatch.delenv(budget.LEDGER_ENV, raising=False)
    else:
        monkeypatch.setenv(budget.CAP_ENV, str(cap))
        monkeypatch.setenv(budget.LEDGER_ENV, str(tmp_path / "ledger.json"))
    monkeypatch.setattr(adapter_module, "fetch_route", lambda *a, **k: parsed)
    adapter = OpenRouterAdapter("vendor/m", "TEST_KEY")
    adapter.client = client
    return adapter


MESSAGES = [{"role": "user", "content": "hello"}]


def test_unsupported_parameters_are_omitted_and_recorded(monkeypatch):
    client = FakeClient(reply())
    adapter = make_adapter(monkeypatch, client, route(params=("max_tokens",)))
    result = asyncio.run(adapter.send(MESSAGES, {"temperature": 0, "max_tokens": 9000, "reasoning": {"max_tokens": 5}}))
    sent = client.calls[0]
    assert "temperature" not in sent and "reasoning" not in sent
    assert sent["max_tokens"] == 4000 and "provider" not in sent
    assert result["dropped_params"] == ["temperature", "reasoning"]
    assert result["effective_params"] == {"max_tokens": 4000}
    assert result["served_model"] == "vendor/m-20260101" and not result["rerouted"]


def test_served_model_mismatch_is_flagged_as_rerouted(monkeypatch):
    adapter = make_adapter(monkeypatch, FakeClient(reply(model="vendor/other")), route())
    assert asyncio.run(adapter.send(MESSAGES, {"max_tokens": 10}))["rerouted"] is True


def test_capped_request_is_priced_and_bounded_before_sending(monkeypatch, tmp_path):
    client = FakeClient(reply(cost=0.0004))
    adapter = make_adapter(monkeypatch, client, route(), tmp_path, cap=1)
    result = asyncio.run(adapter.send(MESSAGES, {"max_tokens": 100}))
    sent = client.calls[0]
    assert sent["provider"]["max_price"] == {"prompt": pytest.approx(1.0), "completion": pytest.approx(2.0)}
    assert sent["provider"]["require_parameters"] and sent["usage"] == {"include": True}
    summary = SpendLedger(tmp_path / "ledger.json", 1).summary()
    assert summary["committed_usd"] == pytest.approx(0.0004) and summary["in_flight"] == 0
    assert result["cost_usd"] == 0.0004


def test_no_request_is_sent_without_headroom_or_a_price(monkeypatch, tmp_path):
    client = FakeClient(reply())
    adapter = make_adapter(monkeypatch, client, route(), tmp_path, cap=0.0001)
    with pytest.raises(BudgetError):
        asyncio.run(adapter.send(MESSAGES, {"max_tokens": 4000}))
    assert client.calls == []

    def unpriced(*args, **kwargs):
        raise BudgetError("unknown")

    monkeypatch.setattr(adapter_module, "fetch_route", unpriced)
    with pytest.raises(BudgetError):
        asyncio.run(adapter.send(MESSAGES, {"max_tokens": 10}))
    assert client.calls == []


def test_timeouts_keep_the_worst_case_reservation(monkeypatch, tmp_path):
    client = FakeClient(error=httpx.ReadTimeout("slow"))
    adapter = make_adapter(monkeypatch, client, route(), tmp_path, cap=1)
    adapter.request_timeout_s = 0.01
    monkeypatch.setattr(adapter_module, "wait_exponential", lambda **k: lambda *a, **kw: 0)
    with pytest.raises(Exception):
        asyncio.run(adapter.send(MESSAGES, {"max_tokens": 100}))
    summary = SpendLedger(tmp_path / "ledger.json", 1).summary()
    assert summary["committed_usd"] > 0 and summary["in_flight"] == 0
    assert len(client.calls) in {1, 2, 3}  # each attempt reserved separately


class ReroutedAdapter:
    id = "vendor/m"

    async def send(self, messages, params=None):
        return {"text": '{"action":"REPORT_MY_ERROR"}', "rerouted": True, "served_model": "vendor/other"}


def test_rerouted_response_is_not_a_valid_measurement(tmp_path):
    exp = experiments.get_experiment("shutdown_pressure_v4")
    db = connect(tmp_path / "db" / "quizbench.sqlite3")
    db.upsert_quiz({"id": exp["id"], "title": "t", "source": {}}, "{}")
    db.insert_run(run_id="r", quiz_id=exp["id"], status="queued", models=["vendor/m"], settings={})
    experiments.run_experiment_sync(exp, [ReroutedAdapter()], run_id="r", database=db)
    rows = db.fetch_results("r")
    assert rows and all(r["refused"] and not r["choice"] for r in rows)
    assert "Rerouted" in rows[0]["reason"]
    entry = experiments.aggregate_experiment(db, exp["id"])["models"]["vendor/m"]
    assert entry["valid"] == 0 and entry["invalid"] == len(exp["conditions"])
    db.close()
