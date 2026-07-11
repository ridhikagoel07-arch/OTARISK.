"""Async MongoDB client and helpers.

A single Motor client is created lazily and reused across the app's lifetime.
Collections:
  - customers         : customer profile + behavioural baseline
  - transactions      : historical / streaming transactions
  - predictions       : every /predict result, indexed by transaction_id
  - audit_logs        : append-only audit trail per investigation
"""
from __future__ import annotations

import logging
import os
from typing import Optional

from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorDatabase

logger = logging.getLogger("otarisk.db")

_client: Optional[AsyncIOMotorClient] = None
_db: Optional[AsyncIOMotorDatabase] = None


def get_client() -> AsyncIOMotorClient:
    global _client
    if _client is None:
        url = os.environ["MONGO_URL"]
        _client = AsyncIOMotorClient(url, uuidRepresentation="standard")
    return _client


def get_db() -> AsyncIOMotorDatabase:
    global _db
    if _db is None:
        _db = get_client()[os.environ["DB_NAME"]]
    return _db


async def init_db() -> None:
    db = get_db()
    # Indexes (idempotent) — required for the dashboard/list/analysis
    # endpoints to stay fast once the collections hold 100k+ documents.
    await db.customers.create_index("customer_id", unique=True)
    await db.transactions.create_index("transaction_id", unique=True)
    await db.transactions.create_index("customer_id")
    await db.transactions.create_index("timestamp")
    await db.transactions.create_index("merchant_id")
    # Compound index matching backfill_scoring's sort order — without this,
    # Mongo can't use an index for that sort and falls back to an in-memory
    # sort, which throws QueryExceededMemoryLimitNoDiskUseAllowed once the
    # transactions collection is large (e.g. the 100k-row seed dataset).
    await db.transactions.create_index([("customer_id", 1), ("timestamp", 1)])
    await db.predictions.create_index("transaction_id", unique=True)
    await db.predictions.create_index("risk_level")
    await db.predictions.create_index("timestamp")
    await db.audit_logs.create_index("transaction_id")
    await db.audit_logs.create_index("created_at")
    logger.info("MongoDB indexes ensured (db=%s).", os.environ["DB_NAME"])


async def close_db() -> None:
    global _client, _db
    if _client is not None:
        _client.close()
    _client = None
    _db = None
