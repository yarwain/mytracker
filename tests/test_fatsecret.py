from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from app.config import FATSECRET_SOURCE
from app.database import Database
from app.repositories.nutrition_repository import NutritionRepository
from importers.fatsecret import (
    FatSecretCredentials,
    authorize_fatsecret,
    fetch_diary_entries,
    food_entry_to_diary,
    import_fatsecret,
    import_fatsecret_api,
    load_credentials,
    parse_diary_date,
    parse_fatsecret_csv,
    parse_number,
    save_credentials,
)

FIXTURE = Path(__file__).parent / "fixtures" / "fatsecret_diary.csv"


def test_parse_diary_date_formats() -> None:
    assert parse_diary_date("2024-06-03") == date(2024, 6, 3)
    assert parse_diary_date("03.06.2024") == date(2024, 6, 3)
    assert parse_diary_date("19847") == date(2024, 5, 4)


def test_parse_number_european_decimal() -> None:
    assert parse_number("1.234,56") == pytest.approx(1234.56)
    assert parse_number("12,5") == pytest.approx(12.5)
    assert parse_number("40.04") == pytest.approx(40.04)


def test_parse_fatsecret_csv_food_entries() -> None:
    entries = parse_fatsecret_csv(FIXTURE.read_text(encoding="utf-8"))

    assert len(entries) == 3
    first = entries[0]
    assert first.measured_date == date(2024, 6, 3)
    assert first.meal == "Breakfast"
    assert first.food_name == "Oatmeal"
    assert first.nutrients["calories"] == pytest.approx(520.0)
    assert first.nutrients["carbohydrate"] == pytest.approx(40.04)
    assert first.nutrients["protein"] == pytest.approx(11.17)


def test_parse_fatsecret_csv_daily_summary() -> None:
    csv_text = """date,calories,carbohydrate,protein,fat
2024-06-03,1500,180,90,50
2024-06-04,500,40,20,10
"""
    entries = parse_fatsecret_csv(csv_text)

    assert len(entries) == 2
    assert entries[0].meal is None
    assert entries[0].nutrients["calories"] == 1500.0


def test_food_entry_to_diary_from_api_object() -> None:
    entry = SimpleNamespace(
        date_int=19877,
        meal="Lunch",
        food_entry_name="Salad",
        food_entry_description=None,
        food_entry_id=123,
        food_id=55,
        serving_id=9,
        number_of_units=1,
        calories=450,
        carbohydrate=20.5,
        protein=35,
        fat=22,
        saturated_fat=3,
        polyunsaturated_fat=None,
        monounsaturated_fat=None,
        trans_fat=0.1,
        fiber=3,
        sugar=4,
        sodium=520,
        cholesterol=80,
        potassium=100,
        vitamin_a=12,
        vitamin_c=8,
        calcium=40,
        iron=2,
    )

    diary = food_entry_to_diary(entry, date(2024, 6, 3))

    assert diary is not None
    assert diary.meal == "Lunch"
    assert diary.food_entry_id == "123"
    assert diary.food_id == "55"
    assert diary.nutrients["calories"] == 450.0
    assert diary.nutrients["saturated_fat"] == 3.0
    assert diary.nutrients["vitamin_c"] == 8.0
    assert diary.nutrients["iron"] == 2.0


def test_fetch_diary_entries_uses_fatsecret_client() -> None:
    target_day = date(2024, 6, 3)

    class FakeDiary:
        def __init__(self) -> None:
            self.calls: list[date] = []

        def entries_get_v2(self, date=None, food_entry_id=None):
            self.calls.append(date)
            if date == target_day:
                return [
                    SimpleNamespace(
                        date_int=None,
                        meal="Breakfast",
                        food_entry_name="Oats",
                        food_entry_description=None,
                        food_entry_id=1,
                        food_id=2,
                        serving_id=3,
                        number_of_units=1,
                        calories=300,
                        carbohydrate=40,
                        protein=10,
                        fat=8,
                        saturated_fat=None,
                        polyunsaturated_fat=None,
                        monounsaturated_fat=None,
                        trans_fat=None,
                        fiber=None,
                        sugar=None,
                        sodium=None,
                        cholesterol=None,
                        potassium=None,
                        vitamin_a=None,
                        vitamin_c=None,
                        calcium=None,
                        iron=None,
                    )
                ]
            return []

    class FakeClient:
        def __init__(self) -> None:
            self.diary = FakeDiary()

    client = FakeClient()
    entries = fetch_diary_entries(
        client,  # type: ignore[arg-type]
        date(2024, 6, 3),
        date(2024, 6, 4),
        delay_seconds=0,
    )

    assert client.diary.calls == [date(2024, 6, 3), date(2024, 6, 4)]
    assert len(entries) == 1
    assert entries[0].food_name == "Oats"
    assert entries[0].nutrients["calories"] == 300.0


def test_load_and_save_credentials(tmp_path) -> None:
    path = tmp_path / "fatsecret_credentials.json"
    save_credentials(
        FatSecretCredentials(
            consumer_key="key",
            consumer_secret="secret",
            session_token=("access", "access-secret"),
        ),
        path,
    )

    loaded = load_credentials(path)
    assert loaded.consumer_key == "key"
    assert loaded.consumer_secret == "secret"
    assert loaded.session_token == ("access", "access-secret")


def test_authorize_fatsecret_two_step_saves_session_token(tmp_path, monkeypatch) -> None:
    path = tmp_path / "fatsecret_credentials.json"
    save_credentials(
        FatSecretCredentials(consumer_key="key", consumer_secret="secret"),
        path,
    )

    class FakeFatsecret:
        def __init__(self, consumer_key, consumer_secret, session_token=None):
            self.consumer_key = consumer_key
            self.consumer_secret = consumer_secret
            self.request_token = None
            self.request_token_secret = None

        def get_authorize_url(self):
            self.request_token = "req"
            self.request_token_secret = "req-secret"
            return "https://example.test/authorize"

        def authenticate(self, verifier):
            assert verifier == "1282852"
            assert self.request_token == "req"
            assert self.request_token_secret == "req-secret"
            return ("tok", "sec")

    monkeypatch.setattr("importers.fatsecret.Fatsecret", FakeFatsecret)

    assert authorize_fatsecret(credentials_path=path) is None
    pending = load_credentials(path)
    assert pending.pending_request_token == ("req", "req-secret")
    assert pending.authorize_url == "https://example.test/authorize"

    token = authorize_fatsecret(pin="1282852", credentials_path=path)
    assert token == ("tok", "sec")
    loaded = load_credentials(path)
    assert loaded.session_token == ("tok", "sec")
    assert loaded.pending_request_token is None


def test_authorize_fatsecret_pin_without_pending_request_token_fails(tmp_path) -> None:
    path = tmp_path / "fatsecret_credentials.json"
    save_credentials(
        FatSecretCredentials(consumer_key="key", consumer_secret="secret"),
        path,
    )

    with pytest.raises(RuntimeError, match="No pending FatSecret request token"):
        authorize_fatsecret(pin="1282852", credentials_path=path)


def test_import_fatsecret_writes_native_food_entries(tmp_path) -> None:
    db_path = tmp_path / "health.duckdb"
    stats = import_fatsecret(FIXTURE, db_path)

    assert stats.entries == 3
    assert stats.records == 3

    database = Database(db_path)
    food_rows = database.query("SELECT * FROM fatsecret_food_entries ORDER BY entry_date, meal")
    assert len(food_rows) == 3
    assert food_rows.iloc[0]["food_entry_name"] == "Oatmeal"
    assert food_rows.iloc[0]["calories"] == pytest.approx(520.0)

    apple_rows = database.query(
        """
        SELECT COUNT(*) AS n
        FROM apple_health_records
        WHERE lower(coalesce(source_name, '')) = lower(?)
        """,
        [FATSECRET_SOURCE],
    ).iloc[0]["n"]
    assert apple_rows == 0

    repository = NutritionRepository(database)
    assert repository.list_sources() == [FATSECRET_SOURCE]
    breakdown = repository.load_macro_calorie_breakdown()
    assert len(breakdown) == 1
    assert pd.Timestamp(breakdown.iloc[0]["date"]).date() == date(2024, 6, 3)
    assert breakdown.iloc[0]["calories"] == pytest.approx(1200.0)
    assert breakdown.iloc[0]["carbohydrates"] == pytest.approx(60.54)


def test_import_fatsecret_api_uses_client(tmp_path) -> None:
    db_path = tmp_path / "health.duckdb"

    class FakeDiary:
        def entries_get_v2(self, date=None, food_entry_id=None):
            return [
                SimpleNamespace(
                    date_int=None,
                    meal="Dinner",
                    food_entry_name="Pasta",
                    food_entry_description="1 bowl pasta",
                    food_entry_id=9,
                    food_id=100,
                    serving_id=200,
                    number_of_units=1,
                    calories=1200,
                    carbohydrate=110,
                    protein=40,
                    fat=35,
                    saturated_fat=10,
                    polyunsaturated_fat=None,
                    monounsaturated_fat=None,
                    trans_fat=None,
                    fiber=6,
                    sugar=8,
                    sodium=900,
                    cholesterol=40,
                    potassium=None,
                    vitamin_a=None,
                    vitamin_c=20,
                    calcium=50,
                    iron=3,
                )
            ]

    class FakeClient:
        diary = FakeDiary()

    stats = import_fatsecret_api(
        start=date(2024, 6, 3),
        end=date(2024, 6, 3),
        db_path=db_path,
        client=FakeClient(),  # type: ignore[arg-type]
    )

    assert stats.entries == 1
    rows = Database(db_path).query("SELECT * FROM fatsecret_food_entries")
    assert len(rows) == 1
    assert rows.iloc[0]["food_entry_id"] == "9"
    assert rows.iloc[0]["food_entry_description"] == "1 bowl pasta"
    assert rows.iloc[0]["vitamin_c"] == pytest.approx(20.0)
    assert rows.iloc[0]["iron"] == pytest.approx(3.0)

    breakdown = NutritionRepository(Database(db_path)).load_macro_calorie_breakdown()
    assert len(breakdown) == 1
    assert breakdown.iloc[0]["calories"] == pytest.approx(1200.0)


def test_import_fatsecret_replace_clears_previous_rows(tmp_path) -> None:
    db_path = tmp_path / "health.duckdb"
    import_fatsecret(FIXTURE, db_path)
    stats = import_fatsecret(FIXTURE, db_path, replace=True)

    count = Database(db_path).query(
        "SELECT COUNT(*) AS n FROM fatsecret_food_entries"
    ).iloc[0]["n"]

    assert stats.entries == 3
    assert count == stats.records
