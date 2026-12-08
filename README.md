# mytracker

Personal health statistics from phone apps — import from Apple Health, Garmin, and FatSecret, store in DuckDB, and visualize with Streamlit.

## Project layout

```
mytracker/
├── app/                 # Streamlit app
├── data/                # Local data (ignored by Git)
│   └── health.duckdb    # DuckDB database
├── importers/           # Apple Health, Garmin, FatSecret
├── models/              # DuckDB SQL models
├── notebooks/           # Exploration
├── tests/
├── .gitignore
├── pyproject.toml
└── README.md
```

## Setup

Requires [uv](https://docs.astral.sh/uv/). Install all runtime and dev dependencies:

```bash
uv sync --all-extras
```

This creates `.venv` and installs the project in editable mode. Run commands with `uv run`, or activate the venv:

```bash
source .venv/bin/activate
```

## Run the app

```bash
uv run streamlit run app/main.py
```

## AI analytics

The Analytics section summarizes the last 28 days of nutrition, energy balance, workouts, steps, and body mass, and compares that window with the previous 28 days. Fact cards are calculated locally.

**Write review** sends that summary to OpenAI and shows a short review with suggestions. Food diary rows are not included. The review stays in the browser session.

```bash
export OPENAI_API_KEY=sk-...
export OPENAI_MODEL=gpt-4.1-mini  # optional
uv run streamlit run app/main.py
```

Set `OPENAI_API_KEY` to enable the written review. The fact cards render either way.

## Import Apple Health

Export from the iPhone Health app (Settings → Health → Export All Health Data). Then import the zip or `export.xml`:

```bash
uv run import-apple-health ~/Yandex.Disk.localized/export.zip
uv run import-apple-health ~/Yandex.Disk.localized/export.zip --replace

```

The importer streams `export.xml` and loads these tables:

- `apple_health_records` — metrics such as steps, heart rate, sleep, and FatSecret dietary records
- `apple_health_workouts` — workouts with duration and distance
- `apple_health_activity_summaries` — daily Move / Exercise / Stand rings

Dietary data (carbohydrates, protein, fat, fibre, sodium, calories) is stored as individual rows in `apple_health_records`, same as other Apple Health quantity records.

Re-imports skip duplicate rows. Use `--replace` to wipe existing Apple Health data first.

## Import FatSecret

The preferred path uses the official [`fatsecret`](https://pypi.org/project/fatsecret/) Python client (`Fatsecret` class) and the Platform API.

### 1. Credentials

Copy the example file and fill in your FatSecret API consumer key/secret:

```bash
cp data/fatsecret_credentials.example.json data/fatsecret_credentials.json
```

`data/fatsecret_credentials.json` is gitignored. You can also set:

- `FATSECRET_CONSUMER_KEY`
- `FATSECRET_CONSUMER_SECRET`
- `FATSECRET_SESSION_TOKEN` / `FATSECRET_SESSION_SECRET`

### 2. Authorize once (OAuth PIN)

This is a two-step flow. The PIN is only valid for the request token created in step 1.

```bash
# Step 1: print authorize URL and save a pending request token
uv run import-fatsecret --authorize

# Step 2: open that URL, authorize, then exchange the PIN from that page
uv run import-fatsecret --authorize --pin 1234567
```

After success, `session_token` is saved to `data/fatsecret_credentials.json`. Later imports reuse that token — do not reuse an old PIN, and do not pass `--pin` in the same command that first prints the URL.

### 3. Import diary via API

```bash
uv run import-fatsecret
uv run import-fatsecret --start 2024-01-01 --end 2026-08-09
uv run import-fatsecret --start 2024-01-01 --replace
```

Without `--start`, the last 30 days are imported.

### CSV fallback

You can still import an exported diary CSV:

```bash
uv run import-fatsecret ~/Downloads/fatsecret.csv
uv run import-fatsecret ~/Downloads/fatsecret.csv --replace
```

Rows land in the dedicated `fatsecret_food_entries` table (`models/fatsecret.sql`), one row per diary food entry. The importer stores the full `food_entries.get.v2` nutrient set (macros, fat fractions, fiber/sugar, sodium/cholesterol/potassium, vitamins A/C, calcium, iron). Nutrition charts currently plot the main macros/calories from this table as the `fatsecret` source. Apple Health FatSecret rows are ignored when the native table has data, to avoid double counting.

Only the **food diary** is imported (not weight or exercise diaries). Use `--start` / `--end` to choose the date range (default: last 30 days).

Re-imports skip duplicate rows. Use `--replace` to wipe `fatsecret_food_entries` first.

## Seed manual metrics

Neck, waist, hip, thigh, arm, belly, and weight can be loaded from a public Google Sheet into the `manual_metrics` table. The script also calculates US Army body fat for dates with neck, waist, and hip.

The sheet must be readable without login: Share → General access → Anyone with the link → Viewer.

Expected columns (first row). Only `date` is required; other columns are optional per row:

| date | neck | waist | hip | thigh | arm | belly | weight |
|------|------|-------|-----|-------|-----|-------|--------|
| 10.01.2026 | 31.5 | 70.5 | 96.5 | 58.0 | 28.0 | 82.0 | 54.2 |

Weight is in kg; other measurements are in cm. Dates use `DD.MM.YYYY`. Rows without a date or without any measurement value are skipped. Re-imports upsert by date, so running the script again updates existing dates.

```bash
uv run python scripts/seed_manual_metrics.py
uv run python scripts/seed_manual_metrics.py --csv measurements.csv
uv run python scripts/seed_manual_metrics.py --gid 123456789
```

Use `--sheet-id` to load a different Google Sheet. Use `--csv` to load from a local file instead.

## Database

The DuckDB file lives at `data/health.duckdb` (gitignored). Schema files live in `models/` and are applied automatically on import.
