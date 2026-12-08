"""Import FatSecret food diary data via the Platform API (or CSV fallback)."""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from io import StringIO
from pathlib import Path
from typing import Any

from fatsecret import Fatsecret

from importers.db import bulk_insert_ignore, connect, init_schema, start_import
from importers.paths import DB_PATH, FATSECRET_CREDENTIALS_PATH

logger = logging.getLogger(__name__)

# All nutrient fields returned by food_entries.get.v2 (plus common CSV aliases).
DIARY_NUTRIENT_FIELDS = (
    "calories",
    "carbohydrate",
    "protein",
    "fat",
    "saturated_fat",
    "polyunsaturated_fat",
    "monounsaturated_fat",
    "trans_fat",
    "fiber",
    "sugar",
    "sodium",
    "cholesterol",
    "potassium",
    "vitamin_a",
    "vitamin_c",
    "calcium",
    "iron",
)

FOOD_ENTRY_COLUMNS = [
    "import_id",
    "food_entry_id",
    "entry_date",
    "meal",
    "food_id",
    "serving_id",
    "number_of_units",
    "food_entry_name",
    "food_entry_description",
    *DIARY_NUTRIENT_FIELDS,
]

DATE_COLUMNS = ("date", "diary_date", "entry_date")
MEAL_COLUMNS = ("meal", "meal_type")
FOOD_NAME_COLUMNS = (
    "food",
    "food_entry_name",
    "food_name",
    "food_entry_description",
    "description",
)
FOOD_ENTRY_ID_COLUMNS = ("food_entry_id", "entry_id")

# Nutrient key → (CSV aliases, optional HealthKit type, unit)
NUTRIENT_COLUMNS: dict[str, tuple[tuple[str, ...], str | None, str]] = {
    "calories": (
        ("calories", "energy", "energy_kcal", "kcal", "calorie"),
        "HKQuantityTypeIdentifierDietaryEnergyConsumed",
        "kcal",
    ),
    "carbohydrate": (
        ("carbohydrate", "carbohydrates", "carbs", "carb"),
        "HKQuantityTypeIdentifierDietaryCarbohydrates",
        "g",
    ),
    "protein": (("protein",), "HKQuantityTypeIdentifierDietaryProtein", "g"),
    "fat": (("fat", "total_fat", "fat_total"), "HKQuantityTypeIdentifierDietaryFatTotal", "g"),
    "saturated_fat": (("saturated_fat", "saturatedfat"), None, "g"),
    "polyunsaturated_fat": (("polyunsaturated_fat",), None, "g"),
    "monounsaturated_fat": (("monounsaturated_fat",), None, "g"),
    "trans_fat": (("trans_fat", "transfat"), None, "g"),
    "fiber": (("fiber", "fibre"), "HKQuantityTypeIdentifierDietaryFiber", "g"),
    "sugar": (("sugar", "sugars"), "HKQuantityTypeIdentifierDietarySugar", "g"),
    "sodium": (("sodium",), "HKQuantityTypeIdentifierDietarySodium", "mg"),
    "cholesterol": (("cholesterol",), "HKQuantityTypeIdentifierDietaryCholesterol", "mg"),
    "potassium": (("potassium",), None, "mg"),
    "vitamin_a": (("vitamin_a", "vitamina"), None, "µg"),
    "vitamin_c": (("vitamin_c", "vitaminc"), None, "mg"),
    "calcium": (("calcium",), None, "mg"),
    "iron": (("iron",), None, "mg"),
}

DATE_FORMATS = (
    "%Y-%m-%d",
    "%d.%m.%Y",
    "%d/%m/%Y",
    "%m/%d/%Y",
    "%d-%m-%Y",
    "%Y/%m/%d",
)

API_REQUEST_DELAY_SECONDS = 0.25


@dataclass(frozen=True)
class FatSecretCredentials:
    consumer_key: str
    consumer_secret: str
    session_token: tuple[str, str] | None = None
    pending_request_token: tuple[str, str] | None = None
    authorize_url: str | None = None


@dataclass(frozen=True)
class ImportStats:
    records: int
    entries: int
    import_id: int
    elapsed_seconds: float


@dataclass(frozen=True)
class DiaryEntry:
    measured_date: date
    meal: str | None
    food_name: str | None
    food_entry_id: str | None
    nutrients: dict[str, float]
    food_id: str | None = None
    serving_id: str | None = None
    number_of_units: float | None = None
    food_entry_description: str | None = None


def configure_logging(*, verbose: bool = False) -> None:
    root = logging.getLogger("importers")
    if root.handlers:
        return

    handler = logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    )
    root.addHandler(handler)
    root.setLevel(logging.DEBUG if verbose else logging.INFO)


def load_credentials(path: Path = FATSECRET_CREDENTIALS_PATH) -> FatSecretCredentials:
    """Load FatSecret OAuth credentials from JSON and/or environment variables."""
    data: dict[str, Any] = {}
    if path.is_file():
        data = json.loads(path.read_text(encoding="utf-8"))

    consumer_key = os.environ.get("FATSECRET_CONSUMER_KEY") or data.get("consumer_key")
    consumer_secret = os.environ.get("FATSECRET_CONSUMER_SECRET") or data.get(
        "consumer_secret"
    )
    if not consumer_key or not consumer_secret:
        raise FileNotFoundError(
            "FatSecret consumer_key/consumer_secret missing. "
            f"Create {path} from data/fatsecret_credentials.example.json "
            "or set FATSECRET_CONSUMER_KEY / FATSECRET_CONSUMER_SECRET."
        )

    session_token = _session_token_from_env() or _session_token_from_data(
        data.get("session_token")
    )
    pending_request_token = _session_token_from_data(data.get("pending_request_token"))
    authorize_url = data.get("authorize_url")
    return FatSecretCredentials(
        consumer_key=str(consumer_key),
        consumer_secret=str(consumer_secret),
        session_token=session_token,
        pending_request_token=pending_request_token,
        authorize_url=str(authorize_url) if authorize_url else None,
    )


def save_credentials(
    credentials: FatSecretCredentials,
    path: Path = FATSECRET_CREDENTIALS_PATH,
) -> None:
    """Persist FatSecret credentials (including session token) to disk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "consumer_key": credentials.consumer_key,
        "consumer_secret": credentials.consumer_secret,
        "session_token": list(credentials.session_token)
        if credentials.session_token
        else None,
        "pending_request_token": list(credentials.pending_request_token)
        if credentials.pending_request_token
        else None,
        "authorize_url": credentials.authorize_url,
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    logger.info("Saved FatSecret credentials to %s", path)


def _session_token_from_env() -> tuple[str, str] | None:
    token = os.environ.get("FATSECRET_SESSION_TOKEN")
    secret = os.environ.get("FATSECRET_SESSION_SECRET")
    if token and secret:
        return token, secret
    combined = os.environ.get("FATSECRET_SESSION_TOKEN_PAIR")
    if combined and "," in combined:
        left, right = combined.split(",", 1)
        left, right = left.strip(), right.strip()
        if left and right:
            return left, right
    return None


def _session_token_from_data(value: Any) -> tuple[str, str] | None:
    if value is None:
        return None
    if isinstance(value, (list, tuple)) and len(value) == 2:
        return str(value[0]), str(value[1])
    return None


def build_client(credentials: FatSecretCredentials | None = None) -> Fatsecret:
    """Create an authenticated Fatsecret API client."""
    credentials = credentials or load_credentials()
    return Fatsecret(
        credentials.consumer_key,
        credentials.consumer_secret,
        session_token=credentials.session_token,
    )


def authorize_fatsecret(
    *,
    pin: str | int | None = None,
    credentials_path: Path = FATSECRET_CREDENTIALS_PATH,
) -> tuple[str, str] | None:
    """Run the FatSecret OAuth PIN flow in two steps.

    1. Without ``pin``: create a request token, print the authorize URL, and save
       the pending request token so the next step can use the matching PIN.
    2. With ``pin``: exchange that saved request token + PIN for a session token.

    The PIN is one-time and only valid for the request token from step 1.
    """
    credentials = load_credentials(credentials_path)

    if pin is None:
        client = Fatsecret(credentials.consumer_key, credentials.consumer_secret)
        auth_url = client.get_authorize_url()
        if not client.request_token or not client.request_token_secret:
            raise RuntimeError("FatSecret did not return a request token.")

        save_credentials(
            FatSecretCredentials(
                consumer_key=credentials.consumer_key,
                consumer_secret=credentials.consumer_secret,
                session_token=credentials.session_token,
                pending_request_token=(
                    str(client.request_token),
                    str(client.request_token_secret),
                ),
                authorize_url=auth_url,
            ),
            credentials_path,
        )
        print("Open this URL in a browser and authorize the app:")
        print(auth_url)
        print()
        print("Then finish with the PIN from that page:")
        print(f"  uv run import-fatsecret --authorize --pin <PIN>")
        return None

    if credentials.pending_request_token is None:
        raise RuntimeError(
            "No pending FatSecret request token. "
            "Run `uv run import-fatsecret --authorize` first, open the printed URL, "
            "then pass the PIN from that same page."
        )

    client = Fatsecret(credentials.consumer_key, credentials.consumer_secret)
    client.request_token, client.request_token_secret = credentials.pending_request_token

    try:
        session_token = client.authenticate(pin)
    except Exception as exc:
        raise RuntimeError(
            "FatSecret PIN exchange failed. The PIN must come from the authorize URL "
            "printed by the previous `--authorize` run (not an older PIN). "
            "Start again with `uv run import-fatsecret --authorize`."
        ) from exc

    save_credentials(
        FatSecretCredentials(
            consumer_key=credentials.consumer_key,
            consumer_secret=credentials.consumer_secret,
            session_token=session_token,
            pending_request_token=None,
            authorize_url=None,
        ),
        credentials_path,
    )
    print(f"Saved session_token to {credentials_path}")
    return session_token


def _normalize_column(name: object) -> str:
    text = str(name).strip().lower()
    text = text.replace("(g)", "").replace("(mg)", "").replace("(kcal)", "")
    text = re.sub(r"[^\w]+", "_", text)
    return text.strip("_")


def _resolve_column(columns: list[str], aliases: tuple[str, ...]) -> str | None:
    for alias in aliases:
        if alias in columns:
            return alias
    return None


def _detect_delimiter(sample: str) -> str:
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        return dialect.delimiter
    except csv.Error:
        return ";" if sample.count(";") > sample.count(",") else ","


def parse_diary_date(value: object) -> date | None:
    """Parse FatSecret diary date values."""
    if value is None:
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()

    text = str(value).strip()
    if not text:
        return None

    if text.isdigit():
        days = int(text)
        if days > 10_000:
            return date.fromordinal(date(1970, 1, 1).toordinal() + days)

    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def parse_number(value: object) -> float | None:
    """Parse a nutrient number, tolerating European decimal commas."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)

    text = str(value).strip()
    if not text or text.lower() in {"nan", "none", "null", "-"}:
        return None

    text = text.replace(" ", "")
    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        text = text.replace(",", ".")

    try:
        return float(text)
    except ValueError:
        return None


def _nutrients_from_mapping(values: dict[str, Any]) -> dict[str, float]:
    nutrients: dict[str, float] = {}
    for key in NUTRIENT_COLUMNS:
        number = parse_number(values.get(key))
        if number is not None:
            nutrients[key] = number
    return nutrients


def food_entry_to_diary(entry: Any, fallback_date: date) -> DiaryEntry | None:
    """Convert a Fatsecret FoodEntry (or dict) into a DiaryEntry."""
    if hasattr(entry, "model_dump"):
        data = entry.model_dump()
    elif isinstance(entry, dict):
        data = entry
    else:
        data = {field: getattr(entry, field, None) for field in (
            "date_int",
            "meal",
            "food_entry_name",
            "food_entry_description",
            "food_entry_id",
            "food_id",
            "serving_id",
            "number_of_units",
            *DIARY_NUTRIENT_FIELDS,
        )}

    measured_date = parse_diary_date(data.get("date_int")) or fallback_date
    nutrients = _nutrients_from_mapping(data)
    if not nutrients:
        return None

    food_entry_id = data.get("food_entry_id")
    food_id = data.get("food_id")
    serving_id = data.get("serving_id")
    food_name = data.get("food_entry_name")
    description = data.get("food_entry_description")
    meal = data.get("meal")
    units = parse_number(data.get("number_of_units"))
    return DiaryEntry(
        measured_date=measured_date,
        meal=str(meal).strip() if meal else None,
        food_name=str(food_name).strip() if food_name else None,
        food_entry_id=str(food_entry_id) if food_entry_id is not None else None,
        nutrients=nutrients,
        food_id=str(food_id) if food_id is not None else None,
        serving_id=str(serving_id) if serving_id is not None else None,
        number_of_units=units,
        food_entry_description=str(description).strip() if description else None,
    )


def fetch_diary_entries(
    client: Fatsecret,
    start: date,
    end: date,
    *,
    delay_seconds: float = API_REQUEST_DELAY_SECONDS,
) -> list[DiaryEntry]:
    """Pull food diary entries day-by-day through the Fatsecret client."""
    if end < start:
        raise ValueError(f"end date {end} is before start date {start}")

    entries: list[DiaryEntry] = []
    current = start
    while current <= end:
        raw_entries = client.diary.entries_get_v2(date=current)
        if raw_entries is None:
            raw_entries = []
        if not isinstance(raw_entries, list):
            raw_entries = [raw_entries]

        day_count = 0
        for raw in raw_entries:
            diary_entry = food_entry_to_diary(raw, current)
            if diary_entry is None:
                continue
            entries.append(diary_entry)
            day_count += 1

        logger.info("FatSecret %s: %s food entries", current.isoformat(), day_count)
        current += timedelta(days=1)
        if current <= end and delay_seconds > 0:
            time.sleep(delay_seconds)

    return entries


def parse_fatsecret_csv(text: str) -> list[DiaryEntry]:
    """Parse a FatSecret diary CSV (daily totals or per-food entries)."""
    sample = text[:4096]
    delimiter = _detect_delimiter(sample)
    reader = csv.DictReader(StringIO(text), delimiter=delimiter)
    if reader.fieldnames is None:
        return []

    raw_columns = [_normalize_column(name) for name in reader.fieldnames]
    column_map = {
        raw: original
        for raw, original in zip(raw_columns, reader.fieldnames, strict=True)
        if raw
    }
    columns = list(column_map)

    date_col = _resolve_column(columns, DATE_COLUMNS)
    if date_col is None:
        raise ValueError(
            "FatSecret CSV must include a date column "
            f"(looked for {', '.join(DATE_COLUMNS)})."
        )

    meal_col = _resolve_column(columns, MEAL_COLUMNS)
    food_col = _resolve_column(columns, FOOD_NAME_COLUMNS)
    entry_id_col = _resolve_column(columns, FOOD_ENTRY_ID_COLUMNS)

    nutrient_cols: dict[str, str] = {}
    for key, (aliases, _record_type, _unit) in NUTRIENT_COLUMNS.items():
        resolved = _resolve_column(columns, aliases)
        if resolved is not None:
            nutrient_cols[key] = resolved

    if not nutrient_cols:
        raise ValueError(
            "FatSecret CSV must include nutrition columns such as calories, "
            "carbohydrate, protein, or fat."
        )

    entries: list[DiaryEntry] = []
    for row in reader:
        measured_date = parse_diary_date(row.get(column_map[date_col]))
        if measured_date is None:
            continue

        nutrients: dict[str, float] = {}
        for key, column in nutrient_cols.items():
            number = parse_number(row.get(column_map[column]))
            if number is None:
                continue
            nutrients[key] = number

        if not nutrients:
            continue

        meal = None
        if meal_col is not None:
            raw_meal = row.get(column_map[meal_col])
            if raw_meal is not None and str(raw_meal).strip():
                meal = str(raw_meal).strip()

        food_name = None
        if food_col is not None:
            raw_food = row.get(column_map[food_col])
            if raw_food is not None and str(raw_food).strip():
                food_name = str(raw_food).strip()

        food_entry_id = None
        if entry_id_col is not None:
            raw_id = row.get(column_map[entry_id_col])
            if raw_id is not None and str(raw_id).strip():
                food_entry_id = str(raw_id).strip()

        entries.append(
            DiaryEntry(
                measured_date=measured_date,
                meal=meal,
                food_name=food_name,
                food_entry_id=food_entry_id,
                nutrients=nutrients,
            )
        )

    return entries


def entries_to_food_rows(entries: list[DiaryEntry], import_id: int) -> list[tuple]:
    """Convert diary entries into fatsecret_food_entries tuples."""
    rows: list[tuple] = []
    for entry in entries:
        nutrients = entry.nutrients
        rows.append(
            (
                import_id,
                entry.food_entry_id,
                entry.measured_date,
                entry.meal,
                entry.food_id,
                entry.serving_id,
                entry.number_of_units,
                entry.food_name,
                entry.food_entry_description,
                *(nutrients.get(field) for field in DIARY_NUTRIENT_FIELDS),
            )
        )
    return rows


def _delete_existing_fatsecret(conn) -> None:
    conn.execute("DELETE FROM fatsecret_food_entries")


def _write_entries(
    entries: list[DiaryEntry],
    *,
    db_path: Path,
    source_label: str,
    replace: bool,
    tz_name: str,
) -> ImportStats:
    del tz_name  # Meal timestamps are no longer projected into Apple Health rows.
    if not entries:
        raise ValueError("No FatSecret diary entries to import.")

    started = time.perf_counter()
    conn = connect(db_path)
    try:
        init_schema(conn)
        import_id = start_import(conn, "fatsecret", Path(source_label))
        if replace:
            _delete_existing_fatsecret(conn)
            logger.info("Deleted existing FatSecret food entries before import")

        rows = entries_to_food_rows(entries, import_id)
        bulk_insert_ignore(
            conn,
            "fatsecret_food_entries",
            FOOD_ENTRY_COLUMNS,
            rows,
            dedup_columns=[
                "food_entry_id",
                "entry_date",
                "meal",
                "food_entry_name",
                "calories",
            ],
        )
    finally:
        conn.close()

    elapsed = time.perf_counter() - started
    stats = ImportStats(
        records=len(rows),
        entries=len(entries),
        import_id=import_id,
        elapsed_seconds=elapsed,
    )
    logger.info(
        "Imported FatSecret diary: %s food entries (import_id=%s, %.1fs)",
        f"{stats.entries:,}",
        stats.import_id,
        stats.elapsed_seconds,
    )
    return stats


def import_fatsecret_api(
    *,
    start: date,
    end: date | None = None,
    db_path: Path = DB_PATH,
    replace: bool = False,
    tz_name: str = "Europe/Berlin",
    credentials_path: Path = FATSECRET_CREDENTIALS_PATH,
    client: Fatsecret | None = None,
    log: bool = False,
    verbose: bool = False,
) -> ImportStats:
    """Import diary entries from the FatSecret Platform API."""
    if log:
        configure_logging(verbose=verbose)

    end = end or date.today()
    if client is None:
        credentials = load_credentials(credentials_path)
        if credentials.session_token is None:
            raise RuntimeError(
                "FatSecret session_token missing. "
                "Run: uv run import-fatsecret --authorize"
            )
        client = build_client(credentials)

    entries = fetch_diary_entries(client, start, end)
    return _write_entries(
        entries,
        db_path=db_path,
        source_label=f"fatsecret-api:{start.isoformat()}:{end.isoformat()}",
        replace=replace,
        tz_name=tz_name,
    )


def import_fatsecret(
    export_path: Path,
    db_path: Path = DB_PATH,
    *,
    replace: bool = False,
    tz_name: str = "Europe/Berlin",
    log: bool = False,
    verbose: bool = False,
) -> ImportStats:
    """Load a FatSecret diary CSV into apple_health_records."""
    if log:
        configure_logging(verbose=verbose)

    export_path = export_path.expanduser().resolve()
    if not export_path.is_file():
        raise FileNotFoundError(f"FatSecret export not found: {export_path}")

    entries = parse_fatsecret_csv(export_path.read_text(encoding="utf-8-sig"))
    return _write_entries(
        entries,
        db_path=db_path,
        source_label=str(export_path),
        replace=replace,
        tz_name=tz_name,
    )


def _parse_cli_date(value: str) -> date:
    parsed = parse_diary_date(value)
    if parsed is None:
        raise argparse.ArgumentTypeError(f"Invalid date: {value}")
    return parsed


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Import FatSecret food diary data into DuckDB via API or CSV",
    )
    parser.add_argument(
        "export_path",
        type=Path,
        nargs="?",
        default=None,
        help="Optional CSV export path (API import is used when omitted)",
    )
    parser.add_argument(
        "--authorize",
        action="store_true",
        help="Run OAuth PIN flow and save session_token to credentials file",
    )
    parser.add_argument(
        "--pin",
        default=None,
        help="PIN from FatSecret authorize page (used with --authorize)",
    )
    parser.add_argument(
        "--start",
        type=_parse_cli_date,
        default=None,
        help="API import start date (YYYY-MM-DD). Default: 30 days ago",
    )
    parser.add_argument(
        "--end",
        type=_parse_cli_date,
        default=None,
        help="API import end date (YYYY-MM-DD). Default: today",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=DB_PATH,
        help=f"DuckDB file path (default: {DB_PATH})",
    )
    parser.add_argument(
        "--credentials",
        type=Path,
        default=FATSECRET_CREDENTIALS_PATH,
        help=f"Credentials JSON path (default: {FATSECRET_CREDENTIALS_PATH})",
    )
    parser.add_argument(
        "--replace",
        action="store_true",
        help="Delete existing FatSecret rows before importing",
    )
    parser.add_argument(
        "--tz",
        default="Europe/Berlin",
        help="Timezone used for meal timestamps (default: Europe/Berlin)",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug logging",
    )
    args = parser.parse_args()
    configure_logging(verbose=args.verbose)

    if args.authorize:
        authorize_fatsecret(pin=args.pin, credentials_path=args.credentials)
        return

    if args.export_path is not None:
        stats = import_fatsecret(
            args.export_path,
            args.db,
            replace=args.replace,
            tz_name=args.tz,
            log=True,
            verbose=args.verbose,
        )
    else:
        start = args.start or (date.today() - timedelta(days=30))
        stats = import_fatsecret_api(
            start=start,
            end=args.end,
            db_path=args.db,
            replace=args.replace,
            tz_name=args.tz,
            credentials_path=args.credentials,
            log=True,
            verbose=args.verbose,
        )

    print(
        "Imported FatSecret data: "
        f"{stats.entries:,} food entries into fatsecret_food_entries "
        f"(import_id={stats.import_id}, {stats.elapsed_seconds:.1f}s)"
    )


if __name__ == "__main__":
    main()
