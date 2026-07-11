from __future__ import annotations

import asyncio
import logging
import os
import random
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from starlette.middleware.cors import CORSMiddleware

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / ".env")

# Logging
from utils.logger import configure_logging  # noqa: E402

configure_logging()
logger = logging.getLogger("otarisk")

# Routers / services
from api.routes import api_router  # noqa: E402
from utils.db import close_db, init_db  # noqa: E402
from utils.seed import seed_if_empty, backfill_scoring  # noqa: E402
from ml.bootstrap import ensure_models_trained  # noqa: E402

_background_tasks: set[asyncio.Task] = set()


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting OtaRisk backend ...")
    await init_db()
    ensure_models_trained()
    await seed_if_empty()

    # Scoring can take minutes at 100k+ rows — run it in the background so
    # the API starts serving immediately. Unscored transactions show up as
    # "pending" in the meantime; GET /api/health reports progress.
    task = asyncio.create_task(backfill_scoring())
    _background_tasks.add(task)

    def _on_backfill_done(t: asyncio.Task) -> None:
        _background_tasks.discard(t)
        if t.cancelled():
            return
        exc = t.exception()
        if exc is not None:
            logger.error("Prediction backfill crashed: %r", exc, exc_info=exc)

    task.add_done_callback(_on_backfill_done)

    logger.info("OtaRisk backend ready (prediction backfill running in background).")
    yield
    await close_db()
    logger.info("OtaRisk backend shutdown complete.")


app = FastAPI(
    title="OtaRisk Fraud Investigation API",
    description=(
        "Enterprise-grade AI fraud investigation backend. "
        "Combines real XGBoost + Isolation Forest predictions with a simulated "
        "Otari pipeline router, AI budget manager, prompt-injection protection and "
        "LLM reasoning layer."
    ),
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=os.environ.get("CORS_ORIGINS", "*").split(","),
    allow_methods=["*"],
    allow_headers=["*"],
)

# Simulated network / infra latency. Real production traffic never arrives
# instantly (DNS, TLS, load balancer hops, downstream calls), so a fixed
# random delay is added to every request. Set LATENCY_MIN_MS / LATENCY_MAX_MS
# to 0 to disable for load testing.
LATENCY_MIN_MS = int(os.environ.get("LATENCY_MIN_MS", "80"))
LATENCY_MAX_MS = int(os.environ.get("LATENCY_MAX_MS", "260"))


@app.middleware("http")
async def simulated_latency_middleware(request: Request, call_next):
    if LATENCY_MAX_MS > 0 and request.url.path != "/api/health":
        delay_ms = random.uniform(LATENCY_MIN_MS, max(LATENCY_MIN_MS, LATENCY_MAX_MS))
        await asyncio.sleep(delay_ms / 1000)
    return await call_next(request)


app.include_router(api_router)


@app.get("/")
async def root():
    return {
        "service": "OtaRisk Fraud Investigation API",
        "status": "ok",
        "docs": "/docs",
        "api_prefix": "/api",
    }
