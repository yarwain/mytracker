from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
DB_PATH = DATA_DIR / "health.duckdb"
MODELS_DIR = PROJECT_ROOT / "models"
FATSECRET_CREDENTIALS_PATH = DATA_DIR / "fatsecret_credentials.json"
