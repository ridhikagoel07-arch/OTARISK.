"""Core investigation pipeline.

This module contains the orchestration steps shared by the live `/predict`
endpoint and the database seeding script, so a historical transaction is
scored with exactly the same logic as a live one: feature engineering ->
XGBoost -> Isolation Forest -> Otari router -> budget/tier -> prompt
sanitization -> LLM reasoning -> final recommendation.

Callers are responsible for persistence; this module only computes.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any

from ml.feature_engineering import build_features, derive_anomalies
from ml.predict_isolation_forest import predict as if_predict
from ml.predict_xgboost import predict as xgb_predict
from services import budget_manager
from services.llm_service import reason as llm_reason
from services.otari_router import select_pipeline
from services.prompt_injection import sanitize


def investigate(raw: dict, customer: dict, history: list[dict], *, charge_budget: bool = True) -> dict[str, Any]:
    """Run the full investigation pipeline for one transaction.

    `raw` must already contain `transaction_id` and an ISO `timestamp`.
    Returns a dict matching `PredictionResponse` plus an `audit_entries` list
    describing each stage, for the caller to persist.

    `charge_budget` controls whether this call deducts from the live,
    process-wide AI budget. Historical backfill (scoring 100k+ seeded
    transactions on startup) should NOT charge the same budget that's meant
    to track *today's* real spend — otherwise the very first backfill run
    permanently exhausts it before any live traffic arrives, and every
    critical-risk transaction (past or future) silently falls back to
    ml_only. Pass `charge_budget=False` for anything that isn't a live
    /predict call.
    """
    started = time.perf_counter()
    audit_entries: list[dict] = [
        {"stage": "transaction_received", "detail": f"Customer={raw.get('customer_id')} amount={raw.get('amount')}"},
    ]

    features = build_features(raw, customer, history)
    anomalies = derive_anomalies(features, raw.get("merchant"))
    audit_entries.append(
        {"stage": "feature_engineering", "detail": f"{len(features)} features computed, {len(anomalies)} anomalies."}
    )

    xgb = xgb_predict(features)
    audit_entries.append(
        {"stage": "xgboost_prediction", "detail": f"prob={xgb['fraud_probability']}% conf={xgb['confidence']}%"}
    )

    iforest = if_predict(features)
    audit_entries.append(
        {"stage": "isolation_forest", "detail": f"score={iforest['anomaly_score']} anomaly={iforest['is_anomaly']}"}
    )

    routing = select_pipeline(
        fraud_probability=xgb["fraud_probability"],
        anomaly_score=iforest["anomaly_score"],
        anomaly_count=len(anomalies),
    )
    audit_entries.append({"stage": "otari_router", "detail": f"pipeline={routing.pipeline_code}: {routing.routing_reason}"})

    tier = budget_manager.select_tier(
        xgb["fraud_probability"], len(anomalies), llm_required=routing.needs_llm
    )
    security = sanitize(raw.get("user_prompt") if routing.needs_llm else None)
    llm_payload = None
    if routing.needs_llm:
        llm_payload = llm_reason(
            transaction=raw,
            features=features.to_dict(),
            fraud_probability=xgb["fraud_probability"],
            anomaly_score=iforest["anomaly_score"],
            anomalies=anomalies,
            tier=tier,
            sanitized_prompt=security["sanitized_prompt"],
        )
        audit_entries.append(
            {"stage": "llm_reasoning", "detail": f"{llm_payload['model']} tier={tier} mock={llm_payload['is_mock']}"}
        )

    cost = budget_manager.charge(tier) if charge_budget else budget_manager.cost_of(tier)
    selected_models = list(routing.selected_models)
    if routing.needs_llm and llm_payload:
        selected_models.append(llm_payload["model"])

    recommendation = (llm_payload or {}).get("recommendation") or routing.recommendation

    processing_ms = int((time.perf_counter() - started) * 1000)
    audit_entries.append({"stage": "decision", "detail": f"{recommendation} in {processing_ms}ms"})

    response = {
        "transaction_id": raw["transaction_id"],
        "fraud_probability": round(xgb["fraud_probability"], 2),
        "confidence": round(xgb["confidence"], 2),
        "anomaly_score": round(iforest["anomaly_score"], 3),
        "pipeline": routing.pipeline_label,
        "pipeline_code": routing.pipeline_code,
        "risk_level": routing.risk_level,
        "selected_models": selected_models,
        "llm_used": routing.needs_llm,
        "routing_reason": routing.routing_reason,
        "estimated_cost": cost,
        "remaining_budget": budget_manager.remaining(),
        "security_status": security["security_status"],
        "recommendation": recommendation,
        "processing_time": f"{processing_ms} ms",
        "processing_time_ms": processing_ms,
        "anomalies": anomalies,
        "llm": llm_payload,
        "prompt_protection": security,
        "timestamp": datetime.now(timezone.utc),
        "features": {k: float(v) for k, v in features.to_dict().items()},
        "audit_entries": audit_entries,
    }
    return response
