import requests
from .config import DISCORD_WEBHOOK_URL

def notify(message):
    if not DISCORD_WEBHOOK_URL: return False, "Discord webhook is not configured."
    r=requests.post(DISCORD_WEBHOOK_URL,json={"content":message[:1900]},timeout=15)
    r.raise_for_status()
    return True, "Notification sent."
