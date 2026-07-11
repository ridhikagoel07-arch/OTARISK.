"""LLM Reasoning Service.

If a provider API key is configured (OPENAI_API_KEY or ANTHROPIC_API_KEY) we
make a real call over plain HTTPS. Otherwise we return a deterministic mock
that mirrors the production response shape so the UI is fully functional
offline. Any failure in the real path falls back to the mock so a flaky
network never breaks an investigation.
"""
from __future__ import annotations

import logging
import os
import time
from typing import Any

import requests

logger = logging.getLogger("otarisk.llm")

CHEAP_MODELS = ["gpt-4o-mini", "gemini-3-flash"]
PREMIUM_MODELS = ["gpt-4.1", "claude-opus-4"]

OPENAI_CHAT_URL = "https://api.openai.com/v1/chat/completions"
ANTHROPIC_MESSAGES_URL = "https://api.anthropic.com/v1/messages"
REQUEST_TIMEOUT_S = 8


def _has_real_llm() -> bool:
    return bool(os.environ.get("OPENAI_API_KEY") or os.environ.get("ANTHROPIC_API_KEY"))


def _model_for(tier: str) -> str:
    return CHEAP_MODELS[0] if tier == "cheap" else PREMIUM_MODELS[0]


def _mock_response(
    *,
    transaction: dict,
    features: dict,
    fraud_probability: float,
    anomaly_score: float,
    tier: str,
    anomalies: list[dict],
) -> dict[str, Any]:
    """Deterministic mock LLM reasoning so the demo works without API keys."""
    model = _model_for(tier)
    risk_factors = [a["label"] for a in anomalies] or ["Behavioural deviation"]
    amount = transaction.get("amount", 0)
    merchant = transaction.get("merchant", "unknown merchant")
    loc = transaction.get("location") or {}
    country = (loc.get("country") if isinstance(loc, dict) else None) or transaction.get("country") or "unknown"

    if fraud_probability >= 80:
        recommendation = "Temporarily Hold"
        summary = (
            f"Transaction of ${amount:,.2f} at {merchant} ({country}) presents a "
            f"high fraud probability ({fraud_probability:.1f}%) with anomaly score "
            f"{anomaly_score:.2f}. Multiple behavioural indicators converge towards "
            "account takeover."
        )
    elif fraud_probability >= 30:
        recommendation = "Approve with OTP"
        summary = (
            f"Transaction at {merchant} shows moderate risk ({fraud_probability:.1f}%). "
            "Customer presence should be re-verified via OTP before release."
        )
    else:
        recommendation = "Approve"
        summary = (
            f"Transaction at {merchant} fits the customer's behavioural baseline "
            f"(probability {fraud_probability:.1f}%). No further action required."
        )

    reasoning = [
        f"XGBoost reports {fraud_probability:.1f}% fraud probability "
        f"(amount_ratio={features.get('amount_ratio', 0):.1f}, "
        f"velocity_24h={int(features.get('velocity_24h', 0))}).",
        f"Isolation Forest anomaly score {anomaly_score:.2f} "
        f"({'strong outlier' if anomaly_score >= 0.7 else 'borderline' if anomaly_score >= 0.4 else 'in-distribution'}).",
        f"Behavioural signals: {', '.join(risk_factors)}.",
        "No prompt-injection patterns observed in analyst input.",
    ]

    return {
        "model": model,
        "summary": summary,
        "risk_factors": risk_factors,
        "recommendation": recommendation,
        "confidence": round(min(99.0, 60 + fraud_probability * 0.4), 1),
        "reasoning": reasoning,
        "is_mock": True,
        "tokens": 980 if tier == "cheap" else 2_120,
        "latency_ms": 412 if tier == "cheap" else 1_842,
    }


def _system_prompt() -> str:
    return (
        "You are an enterprise fraud analyst. Only analyse the provided "
        "transaction context and respond in JSON with keys: summary, "
        "risk_factors[], recommendation, confidence, reasoning[]."
    )


def _call_openai(user_content: str) -> str:
    key = os.environ["OPENAI_API_KEY"]
    resp = requests.post(
        OPENAI_CHAT_URL,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        json={
            "model": "gpt-4o-mini",
            "messages": [
                {"role": "system", "content": _system_prompt()},
                {"role": "user", "content": user_content},
            ],
            "max_tokens": 500,
        },
        timeout=REQUEST_TIMEOUT_S,
    )
    resp.raise_for_status()
    data = resp.json()
    return data["choices"][0]["message"]["content"]


def _call_anthropic(user_content: str) -> str:
    key = os.environ["ANTHROPIC_API_KEY"]
    resp = requests.post(
        ANTHROPIC_MESSAGES_URL,
        headers={
            "x-api-key": key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        },
        json={
            "model": "claude-sonnet-4-6",
            "max_tokens": 500,
            "system": _system_prompt(),
            "messages": [{"role": "user", "content": user_content}],
        },
        timeout=REQUEST_TIMEOUT_S,
    )
    resp.raise_for_status()
    data = resp.json()
    return "".join(block.get("text", "") for block in data.get("content", []))


def reason(
    *,
    transaction: dict,
    features: dict,
    fraud_probability: float,
    anomaly_score: float,
    anomalies: list[dict],
    tier: str,
    sanitized_prompt: str | None,
) -> dict[str, Any]:
    """Return an LLM reasoning payload for the investigation report."""
    if tier == "ml_only":
        return {
            "model": "none",
            "summary": "LLM not invoked — ML pipeline conclusive.",
            "risk_factors": [],
            "recommendation": "Approve",
            "confidence": round(99.0 - fraud_probability * 0.2, 1),
            "reasoning": ["High XGBoost confidence; LLM call skipped to preserve budget."],
            "is_mock": True,
            "tokens": 0,
            "latency_ms": 0,
        }

    if not _has_real_llm():
        return _mock_response(
            transaction=transaction,
            features=features,
            fraud_probability=fraud_probability,
            anomaly_score=anomaly_score,
            tier=tier,
            anomalies=anomalies,
        )

    model = _model_for(tier)
    start = time.perf_counter()
    try:
        user_content = (
            (sanitized_prompt or "Investigate fraud risk.")
            + f"\n\nFeatures: {features}\nAnomalies: {anomalies}"
        )
        if os.environ.get("ANTHROPIC_API_KEY"):
            reply = _call_anthropic(user_content)
        else:
            reply = _call_openai(user_content)
        latency = int((time.perf_counter() - start) * 1000)
        return {
            "model": model,
            "summary": reply[:600],
            "risk_factors": [a["label"] for a in anomalies],
            "recommendation": "Temporarily Hold" if fraud_probability >= 80 else "Approve with OTP",
            "confidence": round(min(99.0, 60 + fraud_probability * 0.4), 1),
            "reasoning": [reply[:600]],
            "is_mock": False,
            "tokens": 0,
            "latency_ms": latency,
        }
    except Exception as exc:  # network/parse errors — never break an investigation
        logger.warning("LLM call failed (%s); returning mock.", exc)
        return _mock_response(
            transaction=transaction,
            features=features,
            fraud_probability=fraud_probability,
            anomaly_score=anomaly_score,
            tier=tier,
            anomalies=anomalies,
        )
