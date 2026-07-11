"""OtaRisk REST API.

All routes are mounted under `/api` so the Kubernetes ingress can route them
to this service. The investigation flow lives in `predict_transaction()` which
orchestrates feature engineering -> XGBoost -> Isolation Forest -> Otari ->
prompt sanitization -> LLM -> budget -> audit -> persistence.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse

from models.schemas import (
    DashboardResponse,
    PipelineCount,
    PredictionResponse,
    TransactionIn,
)
from services import audit_service, budget_manager
from services.pipeline import investigate
from utils.db import get_db

logger = logging.getLogger("otarisk.api")

api_router = APIRouter(prefix="/api")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _fetch_customer(customer_id: str) -> dict:
    db = get_db()
    cust = await db.customers.find_one({"customer_id": customer_id}, {"_id": 0})
    if cust:
        return cust
    # Fallback default profile so unknown customers still work end-to-end.
    return {
        "customer_id": customer_id,
        "name": "Unknown Customer",
        "home_city": "Unknown",
        "home_country": "Unknown",
        "baseline_avg_amount": 150.0,
        "baseline_max_amount": 2000.0,
        "known_devices": [],
        "known_merchants": [],
        "account_age_days": 365,
        "risk_tier": "low",
    }


async def _recent_history(customer_id: str, limit: int = 60) -> list[dict]:
    db = get_db()
    cur = (
        db.transactions.find({"customer_id": customer_id}, {"_id": 0})
        .sort("timestamp", -1)
        .limit(limit)
    )
    return await cur.to_list(limit)


def _new_transaction_id() -> str:
    return "TX-" + uuid.uuid4().hex[:10].upper()


# ---------------------------------------------------------------------------
# /predict — the main investigation orchestrator
# ---------------------------------------------------------------------------


@api_router.post("/predict", response_model=PredictionResponse)
async def predict_transaction(payload: TransactionIn) -> PredictionResponse:
    db = get_db()
    txn_id = payload.transaction_id or _new_transaction_id()

    # 1. Customer + recent history
    customer = await _fetch_customer(payload.customer_id)
    history = await _recent_history(payload.customer_id)

    # 2. Build the raw transaction record and run the shared pipeline
    raw = payload.model_dump()
    raw["transaction_id"] = txn_id
    raw["timestamp"] = (payload.timestamp or datetime.now(timezone.utc)).isoformat()

    result = await asyncio.to_thread(investigate, raw, customer, history)
    audit_entries = result.pop("audit_entries")
    response = PredictionResponse(**result)

    # 3. Persist transaction + prediction + audit
    tx_doc = {
        **raw,
        "city": (raw.get("location") or {}).get("city"),
        "country": (raw.get("location") or {}).get("country"),
        "is_fraud": None,
    }
    tx_doc.pop("location", None)
    tx_doc.pop("user_prompt", None)
    await db.transactions.update_one(
        {"transaction_id": txn_id}, {"$set": tx_doc}, upsert=True
    )
    await db.predictions.update_one(
        {"transaction_id": txn_id},
        {"$set": response.model_dump(mode="json")},
        upsert=True,
    )
    await audit_service.append(txn_id, audit_entries)

    return response


# ---------------------------------------------------------------------------
# /transactions
# ---------------------------------------------------------------------------


@api_router.get("/transactions")
async def list_transactions(
    limit: int = Query(default=100, ge=1, le=500),
    customer_id: Optional[str] = None,
    risk_level: Optional[str] = None,
) -> list[dict]:
    """Return transactions joined with their prediction (if scored yet).

    The join keeps the response shaped for list/table views — each row
    carries both the raw transaction fields and the risk fields
    (fraud_probability, risk_level, pipeline_code, recommendation,
    security_status) a client needs without an extra round trip per row.
    """
    db = get_db()

    if risk_level:
        # Filter at the predictions collection first (indexed on risk_level)
        # so `limit` matching rows actually come back, instead of limiting
        # the transaction query first and filtering the page afterwards
        # (which silently returns fewer than `limit` rows once the
        # collection is large — a real bug in the earlier version of this
        # endpoint).
        pred_q: dict = {"risk_level": risk_level}
        preds = await db.predictions.find(pred_q, {"_id": 0}).sort("timestamp", -1).limit(limit).to_list(limit)
        pred_by_id = {p["transaction_id"]: p for p in preds}
        ids = list(pred_by_id.keys())
        txn_q: dict = {"transaction_id": {"$in": ids}}
        if customer_id:
            txn_q["customer_id"] = customer_id
        txns = await db.transactions.find(txn_q, {"_id": 0}).to_list(len(ids) or 1)
        txns.sort(key=lambda t: t["timestamp"], reverse=True)
    else:
        q: dict = {}
        if customer_id:
            q["customer_id"] = customer_id
        txns = await db.transactions.find(q, {"_id": 0}).sort("timestamp", -1).limit(limit).to_list(limit)
        ids = [t["transaction_id"] for t in txns]
        preds = await db.predictions.find({"transaction_id": {"$in": ids}}, {"_id": 0}).to_list(len(ids) or 1)
        pred_by_id = {p["transaction_id"]: p for p in preds}

    merged: list[dict] = []
    for t in txns:
        pred = pred_by_id.get(t["transaction_id"])
        row = {**t}
        if pred:
            row.update(
                {
                    "fraud_probability": pred["fraud_probability"],
                    "confidence": pred["confidence"],
                    "risk_level": pred["risk_level"],
                    "pipeline_code": pred["pipeline_code"],
                    "recommendation": pred["recommendation"],
                    "security_status": pred["security_status"],
                    "anomalies": pred["anomalies"],
                }
            )
        else:
            row.update(
                {
                    "fraud_probability": None,
                    "confidence": None,
                    "risk_level": "pending",
                    "pipeline_code": None,
                    "recommendation": "Pending Score",
                    "security_status": "Standby",
                    "anomalies": [],
                }
            )
        merged.append(row)
    return merged


@api_router.get("/transactions/{transaction_id}")
async def get_transaction(transaction_id: str) -> dict:
    db = get_db()
    tx = await db.transactions.find_one({"transaction_id": transaction_id}, {"_id": 0})
    if not tx:
        raise HTTPException(status_code=404, detail="Transaction not found")
    return tx


# ---------------------------------------------------------------------------
# /analysis/{id}
# ---------------------------------------------------------------------------


@api_router.get("/analysis/{transaction_id}")
async def get_analysis(transaction_id: str) -> dict:
    db = get_db()
    pred = await db.predictions.find_one({"transaction_id": transaction_id}, {"_id": 0})
    if not pred:
        raise HTTPException(status_code=404, detail="No prediction recorded for this transaction")
    tx = await db.transactions.find_one({"transaction_id": transaction_id}, {"_id": 0})
    audit = await audit_service.for_transaction(transaction_id)
    return {"transaction": tx, "prediction": pred, "audit": audit}


# ---------------------------------------------------------------------------
# /audit
# ---------------------------------------------------------------------------


@api_router.get("/audit")
async def get_audit(
    transaction_id: Optional[str] = None,
    limit: int = Query(default=100, ge=1, le=500),
) -> list[dict]:
    if transaction_id:
        return await audit_service.for_transaction(transaction_id)
    return await audit_service.recent(limit)


# ---------------------------------------------------------------------------
# /dashboard
# ---------------------------------------------------------------------------


@api_router.get("/dashboard", response_model=DashboardResponse)
async def get_dashboard() -> DashboardResponse:
    db = get_db()
    total = await db.transactions.count_documents({})

    # Aggregate server-side rather than pulling every prediction into
    # Python — this is the difference between correct numbers and silent
    # truncation once the collection holds 100k+ documents.
    agg_cursor = db.predictions.aggregate(
        [
            {
                "$group": {
                    "_id": None,
                    "count": {"$sum": 1},
                    "fraud_detected": {"$sum": {"$cond": [{"$eq": ["$pipeline_code", "C"]}, 1, 0]}},
                    "avg_prob": {"$avg": "$fraud_probability"},
                    "avg_latency": {"$avg": "$processing_time_ms"},
                    "llm_invocations": {"$sum": {"$cond": ["$llm_used", 1, 0]}},
                    "total_cost": {"$sum": "$estimated_cost"},
                    "money_saved": {
                        "$sum": {
                            "$cond": [
                                {"$eq": ["$pipeline_code", "C"]},
                                {"$multiply": [{"$divide": ["$fraud_probability", 100]}, 1200]},
                                0,
                            ]
                        }
                    },
                }
            }
        ]
    )
    agg = await agg_cursor.to_list(1)
    stats = agg[0] if agg else {}
    scored = stats.get("count", 0)

    fraud_detected = stats.get("fraud_detected", 0)
    fraud_rate = round(fraud_detected / total * 100, 2) if total else 0.0
    avg_prob = round(stats.get("avg_prob") or 0.0, 2)
    avg_latency = int(stats.get("avg_latency") or 0)
    llm_invocations = stats.get("llm_invocations", 0)
    total_cost = round(stats.get("total_cost") or 0.0, 4)
    money_saved = round(stats.get("money_saved") or 0.0, 2)

    bucket_cursor = db.predictions.aggregate(
        [{"$group": {"_id": "$pipeline_code", "count": {"$sum": 1}}}]
    )
    bucket_rows = await bucket_cursor.to_list(10)
    buckets = {"A": 0, "B": 0, "C": 0}
    for row in bucket_rows:
        if row["_id"] in buckets:
            buckets[row["_id"]] = row["count"]

    distribution = [
        PipelineCount(
            code=code,
            label={"A": "Pipeline 1 · Low", "B": "Pipeline 2 · Medium", "C": "Pipeline 3 · Critical"}[code],
            count=cnt,
            pct=round((cnt / scored * 100) if scored else 0.0, 2),
        )
        for code, cnt in buckets.items()
    ]

    return DashboardResponse(
        total_transactions=total,
        fraud_detected=fraud_detected,
        fraud_rate=fraud_rate,
        avg_fraud_probability=avg_prob,
        avg_latency_ms=avg_latency,
        total_ai_cost=total_cost,
        ai_budget_remaining=budget_manager.remaining(),
        ai_budget_total=budget_manager.total(),
        money_saved=money_saved,
        pipeline_distribution=distribution,
        llm_invocations=llm_invocations,
    )


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------


@api_router.get("/health")
async def health() -> dict:
    from ml.predict_isolation_forest import metadata as if_meta
    from ml.predict_xgboost import metadata as xgb_meta
    from utils.seed import scoring_progress

    return {
        "status": "ok",
        "models": {
            "xgboost": xgb_meta(),
            "isolation_forest": if_meta(),
        },
        "budget": {
            "total": budget_manager.total(),
            "remaining": budget_manager.remaining(),
            "spent": budget_manager.spent(),
        },
        "scoring_backfill": scoring_progress(),
    }


# Generic error wrapper for cleaner client experience
@api_router.get("/_ping")
async def ping() -> JSONResponse:
    return JSONResponse({"pong": True, "timestamp": datetime.now(timezone.utc).isoformat()})
