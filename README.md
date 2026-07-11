# OtaRisk — Fraud Investigation Platform

A full-stack fraud investigation platform: a FastAPI backend with real
XGBoost + Isolation Forest models, and a React dashboard for reviewing
flagged transactions.

```
otarisk/
├── backend/    FastAPI + MongoDB + ML pipeline — see backend/README.md
└── frontend/   React (CRA/craco) dashboard    — see frontend/README.md
```

## Quick start

**1. Backend** (requires MongoDB running locally, e.g. `mongod` or a Docker
container on `mongodb://localhost:27017`):

```bash
cd backend
pip install -r requirements.txt
uvicorn main:app --reload --port 8000
```

On first boot the backend seeds a set of sample customers and historical
transactions and scores every one of them through the real ML + routing
pipeline, so the dashboard has meaningful data immediately — no manual
seeding step required.

**2. Frontend:**

```bash
cd frontend
yarn install
yarn start
```

The frontend reads its backend URL from `frontend/.env`
(`REACT_APP_BACKEND_URL`, defaults to `http://localhost:8000`).

## What's real vs. simulated

| Component                | Status                                                        |
|---------------------------|----------------------------------------------------------------|
| Feature engineering        | Real — pandas, 12 engineered features                         |
| XGBoost fraud classifier   | Real — trained on synthetic data at first boot                |
| Isolation Forest           | Real — scikit-learn                                            |
| Otari pipeline router      | Simulated — simple threshold rules (see `backend/README.md`)  |
| AI budget manager          | Simulated — in-process counter, resets on restart              |
| Prompt-injection sanitizer | Simulated — pattern-based (regex)                              |
| LLM reasoning              | Real if `OPENAI_API_KEY`/`ANTHROPIC_API_KEY` is set, otherwise a deterministic mock so the UI works offline |

Simulated pieces are isolated behind small, swappable modules under
`backend/services/` — see `backend/README.md` for their contracts.

## Notes

- Requests carry a small simulated network latency (`LATENCY_MIN_MS` /
  `LATENCY_MAX_MS` in `backend/.env`) so the UI's loading states behave the
  way they would against a real deployed service. Set both to `0` to
  disable it.
- Run the backend test suite with `pytest` from `backend/` once the server
  is running locally.
