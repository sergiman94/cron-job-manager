import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./data/cronjobs.db")
OUTPUT_DIR = Path(os.getenv("OUTPUT_DIR", "./data/outputs"))
TIMEZONE = os.getenv("TIMEZONE", "UTC")

# Ensure directories exist
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
Path("./data").mkdir(parents=True, exist_ok=True)
