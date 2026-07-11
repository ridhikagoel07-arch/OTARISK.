"""Seed MongoDB with sample customers + a large, risk-stratified transaction history.

Two concerns are kept separate on purpose:

1. `seed_if_empty()` — fast. Bulk-generates and inserts transactions/customers
   if the collections are empty. Returns in seconds even at 100k+ rows.
2. `backfill_scoring()` — slow. Runs every unscored transaction through the
   real investigation pipeline (feature engineering -> XGBoost -> Isolation
   Forest -> router -> budget/LLM). At 100k+ rows this takes real wall-clock
   time, so callers should run it as a background task rather than await it
   during app startup — see `main.py`.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import random
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from services.pipeline import investigate
from utils.db import get_db

logger = logging.getLogger("otarisk.seed")

DATA_DIR = Path(__file__).resolve().parents[1] / "data"

# Total transactions to generate on a fresh database. Override with the
# SEED_TRANSACTION_COUNT env var (e.g. for a quick local smoke test).
SEED_TRANSACTION_COUNT = int(os.environ.get("SEED_TRANSACTION_COUNT", "100000"))

# Risk-tier mix. Percentages are approximate — each tier constructs
# transactions whose *features* (not just labels) genuinely land in that
# XGBoost probability band, rather than assigning a fake label after the
# fact, so the mix that comes out of the real pipeline roughly matches this.
TIER_WEIGHTS = {"low": 0.75, "medium": 0.17, "high": 0.08}

MERCHANTS_LOW = [
    "Amazon", "Netflix", "Uber Eats", "Spotify", "Whole Foods", "Apple Store",
    "Delta Air Lines", "Starbucks", "Target", "Costco", "Shell Gas", "Zara",
]
MERCHANTS_MEDIUM = [
    "Bloomingdale's", "Best Buy", "Steam Games", "Airbnb", "Marriott Hotels",
    "Rolex Boutique", "Sephora", "IKEA",
]
MERCHANTS_HIGH = [
    "Bet365", "DraftKings", "Crypto.com", "Binance", "Coinbase",
    "Western Union", "MoneyGram", "PayPal Transfer", "Wise Transfer",
]
ALL_MERCHANTS = MERCHANTS_LOW + MERCHANTS_MEDIUM + MERCHANTS_HIGH
# Stable merchant_id per merchant name, independent of display-name changes.
MERCHANT_IDS = {m: f"MER-{hashlib.md5(m.encode()).hexdigest()[:8].upper()}" for m in ALL_MERCHANTS}


def _merchant_id(merchant: str) -> str:
    return MERCHANT_IDS.get(merchant, f"MER-{hashlib.md5(merchant.encode()).hexdigest()[:8].upper()}")


DEVICES_KNOWN = [
    "iPhone 15 Pro · iOS 17.4",
    "Pixel 8 · Android 14",
    "MacBook Pro · Safari 17.2",
    "Windows 11 · Chrome 122",
    "Galaxy S24 · Android 14",
]
DEVICES_UNKNOWN = [
    "Unregistered Android · Chrome 120",
    "Linux · Firefox 118 (Tor exit node)",
    "iPhone (Jailbroken) · Safari 15",
    "Unknown Device · curl/8.4",
]
FOREIGN_COUNTRIES = ["Nigeria", "Russia", "Ukraine", "Vietnam", "Romania", "Pakistan"]
NEARBY_COUNTRIES = ["UK", "UAE", "Singapore", "Canada", "Brazil"]

BATCH_SIZE = 5000

# Simple in-process progress tracker, exposed via GET /api/health so the
# frontend (or an operator) can see backfill progress without tailing logs.
_scoring_progress = {"scored": 0, "total": 0, "in_progress": False, "started_at": None}


def scoring_progress() -> dict:
    return dict(_scoring_progress)


async def seed_if_empty() -> None:
    db = get_db()
    customers_count = await db.customers.count_documents({})
    if customers_count == 0:
        await _seed_customers()
    txns_count = await db.transactions.count_documents({})
    if txns_count == 0:
        await _seed_transactions(SEED_TRANSACTION_COUNT)


async def _seed_customers() -> None:
    db = get_db()
    customers_path = DATA_DIR / "customers.json"
    with customers_path.open() as f:
        customers = json.load(f)
    if customers:
        await db.customers.insert_many(customers)
        logger.info("Seeded %d customers.", len(customers))


def _make_row(rng: random.Random, cust: dict, tier: str, base: datetime, span_minutes: int) -> dict:
    """Build one transaction whose fields are designed to genuinely score
    in the given risk tier once run through feature engineering + XGBoost,
    matching the patterns the model was trained on (see ml/dataset.py).
    """
    ts = base + timedelta(minutes=rng.randint(0, span_minutes))

    if tier == "low":
        merchant = rng.choice(cust["known_merchants"] + MERCHANTS_LOW)
        device = rng.choice(cust["known_devices"])
        amount = round(max(2.0, rng.gauss(cust["baseline_avg_amount"], cust["baseline_avg_amount"] * 0.4)), 2)
        country = cust["home_country"]
        city = cust["home_city"]
        hour = rng.randint(7, 22)

    elif tier == "medium":
        merchant = rng.choice(MERCHANTS_MEDIUM + cust["known_merchants"])
        device = rng.choice(cust["known_devices"])
        amount = round(cust["baseline_avg_amount"] * rng.uniform(1.6, 3.2), 2)
        if rng.random() < 0.35:
            country = rng.choice(NEARBY_COUNTRIES)
            city = "Regional Hub"
        else:
            country = cust["home_country"]
            city = cust["home_city"]
        hour = rng.choice([rng.randint(7, 22), rng.randint(0, 23)])

    else:  # high
        merchant = rng.choice(MERCHANTS_HIGH)
        device = rng.choice(DEVICES_UNKNOWN)
        amount = round(max(500.0, rng.gammavariate(2.5, cust["baseline_avg_amount"] * 6)), 2)
        country = rng.choice(FOREIGN_COUNTRIES)
        city = "Unverified Location"
        hour = rng.choice([0, 1, 2, 3, 23])

    ts = ts.replace(hour=hour % 24)

    return {
        "customer_id": cust["customer_id"],
        "amount": amount,
        "currency": "USD",
        "merchant": merchant,
        "merchant_id": _merchant_id(merchant),
        "merchant_category": "High Risk" if tier == "high" else "General",
        "city": city,
        "country": country,
        "device": device,
        "channel": "online",
        "timestamp": ts.isoformat(),
        "risk_tier_seed": tier,  # generation-time label, kept for transparency/debugging
    }


async def _seed_transactions(n_total: int) -> None:
    db = get_db()
    customers = await db.customers.find({}, {"_id": 0}).to_list(1000)
    if not customers:
        return

    rng = random.Random(7)
    base = datetime.now(timezone.utc) - timedelta(days=30)
    span_minutes = 30 * 24 * 60
    tiers = list(TIER_WEIGHTS.keys())
    weights = list(TIER_WEIGHTS.values())

    inserted = 0
    batch: list[dict] = []
    for i in range(n_total):
        cust = rng.choice(customers)
        tier = rng.choices(tiers, weights=weights, k=1)[0]
        row = _make_row(rng, cust, tier, base, span_minutes)
        row["transaction_id"] = f"TX-{100000 + i}"
        batch.append(row)
        if len(batch) >= BATCH_SIZE:
            await db.transactions.insert_many(batch)
            inserted += len(batch)
            logger.info("Seeded %d/%d transactions...", inserted, n_total)
            batch = []
    if batch:
        await db.transactions.insert_many(batch)
        inserted += len(batch)

    logger.info("Seeded %d historical transactions across low/medium/high risk tiers.", inserted)


async def backfill_scoring() -> None:
    """Score every transaction that doesn't have a prediction yet.

    Idempotent and safe to call on every startup: pulls transaction history
    per customer in chronological order (so velocity/merchant features are
    correct), skips anything already scored, and only writes predictions
    for the gap. Designed to run as a background task — see main.py — since
    at 100k+ rows this can take several minutes.
    """
    db = get_db()
    total = await db.transactions.count_documents({})
    if total == 0:
        return

    scored_ids = {
        p["transaction_id"]
        for p in await db.predictions.find({}, {"_id": 0, "transaction_id": 1}).to_list(length=None)
    }
    if len(scored_ids) >= total:
        logger.info("All %d transactions already scored — nothing to backfill.", total)
        return

    _scoring_progress.update(scored=len(scored_ids), total=total, in_progress=True, started_at=time.time())
    logger.info("Backfilling predictions for %d/%d unscored transactions...", total - len(scored_ids), total)

    customers = {c["customer_id"]: c for c in await db.customers.find({}, {"_id": 0}).to_list(1000)}
    fallback_customer = {
        "baseline_avg_amount": 150.0,
        "baseline_max_amount": 2000.0,
        "known_devices": [],
        "known_merchants": [],
        "account_age_days": 365,
        "home_country": "Unknown",
    }

    # Cursor-driven, ordered by customer then time, so per-customer history
    # stays correct and small in memory even across 100k+ rows.
    cursor = (
        db.transactions.find({}, {"_id": 0})
        .sort([("customer_id", 1), ("timestamp", 1)])
        .allow_disk_use(True)
    )

    pred_batch: list[dict] = []
    audit_batch: list[dict] = []
    history: list[dict] = []
    current_customer: str | None = None
    scored_now = 0

    async for row in cursor:
        cust_id = row["customer_id"]
        if cust_id != current_customer:
            current_customer = cust_id
            history = []

        if row["transaction_id"] not in scored_ids:
            customer = customers.get(cust_id, fallback_customer)
            result = await asyncio.to_thread(investigate, dict(row), customer, history, charge_budget=False)
            audit_entries = result.pop("audit_entries")
            pred_batch.append({**result, "timestamp": result["timestamp"].isoformat()})
            audit_batch.extend(
                {**e, "transaction_id": row["transaction_id"], "created_at": row["timestamp"]}
                for e in audit_entries
            )
            scored_now += 1

        history.append(row)
        if len(history) > 60:
            history.pop(0)

        if len(pred_batch) >= BATCH_SIZE:
            await db.predictions.insert_many(pred_batch)
            await db.audit_logs.insert_many(audit_batch)
            _scoring_progress["scored"] = len(scored_ids) + scored_now
            logger.info("Scored %d/%d transactions...", _scoring_progress["scored"], total)
            pred_batch, audit_batch = [], []

    if pred_batch:
        await db.predictions.insert_many(pred_batch)
    if audit_batch:
        await db.audit_logs.insert_many(audit_batch)

    _scoring_progress.update(scored=len(scored_ids) + scored_now, total=total, in_progress=False)
    logger.info(
        "Backfill complete — scored %d new transactions (total %d/%d).",
        scored_now, _scoring_progress["scored"], total,
    )
