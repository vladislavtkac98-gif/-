import os
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
DATABASE_URL = os.getenv("DATABASE_URL", "")
COOLDOWN_SECONDS = int(os.getenv("COOLDOWN_SECONDS", "3600"))
TOP_CACHE_TTL = int(os.getenv("TOP_CACHE_TTL", "60"))
ANTISPAM_SECONDS = float(os.getenv("ANTISPAM_SECONDS", "3"))
