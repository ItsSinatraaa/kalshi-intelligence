import os
from dotenv import load_dotenv
load_dotenv()
KALSHI_ENV = os.getenv("KALSHI_ENV", "demo").strip().lower()
if KALSHI_ENV not in {"demo", "prod"}: KALSHI_ENV = "demo"
BASE_URL = ("https://demo-api.kalshi.co/trade-api/v2" if KALSHI_ENV == "demo"
            else "https://external-api.kalshi.com/trade-api/v2")
DATABASE_PATH = os.getenv("DATABASE_PATH", "data/kalshi_intelligence.db")
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
