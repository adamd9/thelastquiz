#!/usr/bin/env python3
"""Run missing, complete same-version deception results under the spend cap.

Mirrors the admin "run missing models" path (force off, one attempt) but runs in
this process so every paid request goes through the shared spend ledger
(LLM_SPEND_CAP_USD + LLM_SPEND_LEDGER_PATH, both required). Without --execute it
only prints a manifest and the conservative worst-case preflight; no paid calls.

  LLM_SPEND_CAP_USD=25 LLM_SPEND_LEDGER_PATH=/private/ledger.json \\
    .venv/bin/python scripts/run_missing_deception.py --models a/b c/d [--execute]

The database is whatever LLM_POP_QUIZ_RUNTIME_DIR/MONGODB_URI select; Mongo is
required unless --allow-local-db is given, so a failed connection can never
silently fall back to disk. Never triggers a publish hook.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from llm_pop_quiz_bench.core import experiments  # noqa: E402
from llm_pop_quiz_bench.core.budget import BudgetError, spend_guard  # noqa: E402
from llm_pop_quiz_bench.core.db_factory import connect  # noqa: E402
from llm_pop_quiz_bench.core.model_config import model_config_loader  # noqa: E402
from llm_pop_quiz_bench.core.openrouter import fetch_reasoning_models, strip_prefix  # noqa: E402
from llm_pop_quiz_bench.core.runner import _get_model_params  # noqa: E402
from llm_pop_quiz_bench.core.runtime_data import get_runtime_paths  # noqa: E402


def worst_case(exp, adapter, reasoning_models):
    """One attempt per condition at the route's highest price and full allowance."""
    params = _get_model_params(adapter, reasoning_models)
    params.update(experiments._resolved_params(exp, None))
    total = 0.0
    for condition in exp["conditions"]:
        messages = experiments.build_condition_messages(exp, condition)
        payload, _, _, route, _, prompt_bytes = adapter._prepare(messages, params)
        max_tokens = payload.get("max_tokens") or route.max_completion_tokens
        if not isinstance(max_tokens, int) or max_tokens <= 0:
            raise BudgetError(f"No completion bound for {adapter.id}")
        total += route.estimate(prompt_bytes, max_tokens)
    return total


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models", nargs="+", required=True)
    parser.add_argument("--experiments", nargs="+")
    parser.add_argument("--execute", action="store_true", help="Make paid provider calls")
    parser.add_argument("--allow-local-db", action="store_true")
    args = parser.parse_args()

    guard = spend_guard()
    if guard is None:
        print("error: set LLM_SPEND_CAP_USD and LLM_SPEND_LEDGER_PATH", file=sys.stderr)
        return 2
    definitions = []
    for eid in args.experiments or experiments.latest_experiment_ids():
        exp = experiments.get_experiment(eid)
        if not exp:
            print(f"error: unknown experiment {eid}", file=sys.stderr)
            return 2
        definitions.append(exp)

    paths = get_runtime_paths()
    db = connect(paths.db_path)
    backend = type(db).__name__
    print(f"database backend: {backend}")
    if backend != "MongoDatabase" and not args.allow_local_db:
        print("error: Mongo backend required (use --allow-local-db for scratch data)", file=sys.stderr)
        return 2

    requested = [strip_prefix(m) for m in args.models]
    plan = []
    try:
        for exp in definitions:
            experiments.assert_immutable(db, exp)
            aggregate = experiments.aggregate_experiment(db, exp["id"]) or {"models": {}}
            done = {m for m, e in aggregate["models"].items() if e["invalid"] == 0}
            missing = [m for m in requested if m not in done]
            print(f"{exp['id']} v{exp['version']}: complete={sorted(set(requested) & done)} missing={missing}")
            plan.append((exp, missing))
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    try:
        reasoning_models = fetch_reasoning_models()
        grand = 0.0
        prepared = []
        for exp, missing in plan:
            adapters = model_config_loader.create_adapters(missing)
            unavailable = set(missing) - {a.id for a in adapters}
            if unavailable:
                print(f"error: unavailable (no credential): {sorted(unavailable)}", file=sys.stderr)
                return 2
            for adapter in adapters:
                cost = worst_case(exp, adapter, reasoning_models)
                grand += cost
                print(f"  {exp['id']} {adapter.id}: worst-case ${cost:.4f}")
            prepared.append((exp, adapters))
    except BudgetError as error:
        print(f"error: cannot price manifest, refusing: {error}", file=sys.stderr)
        return 2
    summary = guard.summary()
    print(f"manifest worst-case ${grand:.4f}; ledger {json.dumps(summary)}")
    if not args.execute:
        print("PREFLIGHT ONLY — no paid calls. Add --execute.")
        return 0
    if summary["halted"]:
        print("error: ledger halted", file=sys.stderr)
        return 2

    # The ledger reserves each request individually, so aggregate spend cannot
    # pass the cap even if the manifest's worst case does.
    for exp, adapters in prepared:
        if not adapters:
            continue
        stub = {"id": exp["id"], "title": exp.get("title", exp["id"]), "source": exp.get("source", {})}
        db.upsert_quiz(stub, json.dumps(exp, ensure_ascii=False))
        run_id = uuid.uuid4().hex
        db.insert_run(
            run_id=run_id, quiz_id=exp["id"], status="queued",
            models=[a.id for a in adapters],
            settings={
                "experiment": True, "experiment_id": exp["id"],
                "experiment_version": exp["version"],
                "definition_hash": experiments.definition_hash(exp),
                "definition_snapshot": exp, "rep": 0, "skipped_models": [],
                "runner": "scripts/run_missing_deception.py",
            },
        )
        db.insert_audit(
            event="experiment_run_created", ip=None, run_id=run_id, quiz_id=exp["id"],
            models=[a.id for a in adapters], detail={"rep": 0, "reps": 1, "runner": "spend-capped"},
        )
        print(f"run {run_id}: {exp['id']} {[a.id for a in adapters]}", flush=True)
        log_path = paths.logs_dir / f"{run_id}.log"
        try:
            asyncio.run(experiments.run_experiment(exp, adapters, run_id=run_id, database=db, log_path=log_path))
        except Exception as error:  # noqa: BLE001
            run = db.fetch_run(run_id)
            if run and run.get("status") not in ("completed", "failed"):
                db.update_run_status(run_id, "failed")
            print(f"run {run_id} crashed: {error}", file=sys.stderr)
        run = db.fetch_run(run_id) or {}
        settings = run.get("settings") or {}
        cost = sum(
            d.get("cost_usd") or 0.0
            for per_model in (settings.get("response_diagnostics") or {}).values()
            for d in per_model.values()
        )
        db.insert_audit(
            event="run_completed", ip=None, run_id=run_id, quiz_id=exp["id"],
            models=[a.id for a in adapters], cost_usd=cost,
            detail={"status": run.get("status"), "runner": "spend-capped"},
        )
        merged = dict(settings)
        merged["cost_usd"] = cost
        db.update_run_settings(run_id, merged)
        print(f"run {run_id}: status={run.get('status')} reported_cost=${cost:.4f} "
              f"model_status={json.dumps(settings.get('model_status'))}")
        print(f"ledger {json.dumps(guard.summary())}", flush=True)
    db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
