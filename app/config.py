import os

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://qd:qd@localhost:5432/qd")
PAYSWIFT_BASE_URL = os.getenv("PAYSWIFT_BASE_URL", "http://localhost:8081").rstrip("/")
DATA_DIR = os.getenv("DATA_DIR", os.path.join(os.path.dirname(__file__), "..", "data"))

# --- LLM (optional). Any OpenAI-compatible chat-completions endpoint works (Groq, Gemini, OpenAI...).
# With no key the agent runs fully on its deterministic rules.
LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.groq.com/openai/v1").rstrip("/")
LLM_MODEL = os.getenv("LLM_MODEL", "llama-3.3-70b-versatile")
LLM_TIMEOUT_S = float(os.getenv("LLM_TIMEOUT_S", "3.5"))

# --- Finance policy (from the Finance note)
AUTO_PAY_LIMIT = int(os.getenv("AUTO_PAY_LIMIT", "200"))     # rupees per dispute
WINDOW_DAYS = int(os.getenv("WINDOW_DAYS", "7"))              # policy.md: last 7 days

# --- Timing: the vendor retries after ~10s, so we answer well inside that.
REQUEST_BUDGET_S = float(os.getenv("REQUEST_BUDGET_S", "8.0"))
PAYSWIFT_MIN_GAP_S = float(os.getenv("PAYSWIFT_MIN_GAP_S", "1.0"))   # sandbox blocks ~>2 req/s for 60s
PAYSWIFT_BLOCK_S = float(os.getenv("PAYSWIFT_BLOCK_S", "65"))

OPS_TOKEN = os.getenv("OPS_TOKEN", "")   # if set, approve/reject/resolve require header X-Ops-Token
