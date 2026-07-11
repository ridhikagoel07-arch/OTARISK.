import axios from "axios";

const BACKEND_URL = process.env.REACT_APP_BACKEND_URL || "http://localhost:8000";

export const api = axios.create({
  baseURL: `${BACKEND_URL}/api`,
  timeout: 15000,
});

// ---------------------------------------------------------------------------
// Adapters — map backend response shapes onto the shape the UI was built
// around, so components read `t.fraudProb`, `t.riskLevel`, etc. regardless
// of whether the data just arrived from Mongo or was scored moments ago.
// ---------------------------------------------------------------------------

export function adaptTransaction(row) {
  return {
    id: row.transaction_id,
    customerId: row.customer_id,
    customerName: row.customer_name || row.customer_id,
    amount: row.amount,
    currency: row.currency || "USD",
    location: {
      city: row.city || "Unknown",
      country: row.country || "Unknown",
      flag: (row.country || "").slice(0, 2).toUpperCase(),
    },
    merchant: row.merchant,
    device: row.device || "Unknown device",
    fraudProb: row.fraud_probability ?? 0,
    confidence: row.confidence ?? 0,
    pipeline: row.pipeline_code || "A",
    action: row.recommendation || "Pending Score",
    status: row.fraud_probability == null ? "Pending" : row.recommendation,
    riskLevel: row.risk_level || "pending",
    timestamp: row.timestamp,
    anomalies: (row.anomalies || []).map((a) => ({
      key: a.key,
      label: a.label,
      desc: a.detail,
      icon: ANOMALY_ICON_MAP[a.key] || "AlertTriangle",
    })),
  };
}

const ANOMALY_ICON_MAP = {
  new_device: "Smartphone",
  location_mismatch: "Globe",
  amount_spike: "TrendingUp",
  risk_merchant: "AlertTriangle",
  night_txn: "Clock",
  velocity: "Zap",
  new_merchant: "Store",
};

export function adaptDashboard(d) {
  return {
    txnToday: d.total_transactions,
    txnDelta: 0,
    fraudDetected: d.fraud_detected,
    fraudDelta: 0,
    aiBudgetUsed: Math.round((d.ai_budget_total - d.ai_budget_remaining) * 1000) / 1000,
    aiBudgetTotal: d.ai_budget_total,
    avgLatency: d.avg_latency_ms,
    latencyDelta: 0,
    llmCalls: d.llm_invocations,
    llmDelta: 0,
    moneySaved: d.money_saved,
    moneySavedDelta: 0,
    fraudRate: d.fraud_rate,
    avgFraudProbability: d.avg_fraud_probability,
    totalAiCost: d.total_ai_cost,
    pipelineDistribution: d.pipeline_distribution.map((p) => ({
      name: `Pipeline ${p.code}`,
      label: p.label.split("· ")[1] || p.label,
      count: p.count,
      pct: p.pct,
      color: p.code === "A" ? "#10B981" : p.code === "B" ? "#F59E0B" : "#EF4444",
    })),
  };
}

export function adaptAuditEntry(entry, idx) {
  const STAGE_META = {
    transaction_received: { type: "received", label: "Transaction received", color: "cyan" },
    feature_engineering: { type: "pipeline", label: "Features computed", color: "cyan" },
    xgboost_prediction: { type: "pipeline", label: "XGBoost scored transaction", color: "purple" },
    isolation_forest: { type: "pipeline", label: "Isolation Forest checked anomaly", color: "purple" },
    otari_router: { type: "pipeline", label: "Otari router selected pipeline", color: "purple" },
    llm_reasoning: { type: "llm", label: "LLM investigation completed", color: "purple" },
    decision: { type: "recommendation", label: "Recommendation generated", color: "amber" },
  };
  const meta = STAGE_META[entry.stage] || { type: "default", label: entry.stage, color: "cyan" };
  return {
    id: `${entry.transaction_id}-${entry.stage}-${idx}`,
    type: meta.type,
    label: meta.label,
    detail: `${entry.transaction_id} · ${entry.detail}`,
    time: timeAgo(entry.created_at),
    color: meta.color,
  };
}

function timeAgo(iso) {
  if (!iso) return "";
  const diffMs = Date.now() - new Date(iso).getTime();
  const s = Math.max(0, Math.round(diffMs / 1000));
  if (s < 60) return `${s}s ago`;
  const m = Math.round(s / 60);
  if (m < 60) return `${m}m ago`;
  const h = Math.round(m / 60);
  if (h < 24) return `${h}h ago`;
  return `${Math.round(h / 24)}d ago`;
}

// ---------------------------------------------------------------------------
// Endpoints
// ---------------------------------------------------------------------------

export async function fetchDashboard() {
  const { data } = await api.get("/dashboard");
  return adaptDashboard(data);
}

export async function fetchTransactions(params = {}) {
  const { data } = await api.get("/transactions", { params });
  return data.map(adaptTransaction);
}

export async function fetchTransactionById(id) {
  const rows = await fetchTransactions({ limit: 500 });
  return rows.find((r) => r.id === id) || null;
}

export async function fetchAnalysis(id) {
  const { data } = await api.get(`/analysis/${id}`);
  const tx = adaptTransaction({
    ...data.transaction,
    fraud_probability: data.prediction.fraud_probability,
    confidence: data.prediction.confidence,
    risk_level: data.prediction.risk_level,
    pipeline_code: data.prediction.pipeline_code,
    recommendation: data.prediction.recommendation,
    anomalies: data.prediction.anomalies,
  });
  return {
    tx,
    prediction: data.prediction,
    audit: data.audit || [],
    llm: data.prediction.llm,
    promptProtection: data.prediction.prompt_protection,
  };
}

export async function fetchRecentActivity(limit = 12) {
  const { data } = await api.get("/audit", { params: { limit } });
  return data.map(adaptAuditEntry);
}

export async function submitTransaction(payload) {
  const { data } = await api.post("/predict", payload);
  return data;
}
