-- FatSecret Platform API food diary tables

CREATE SEQUENCE IF NOT EXISTS fatsecret_food_entries_id_seq START 1;

CREATE TABLE IF NOT EXISTS fatsecret_food_entries (
    id INTEGER PRIMARY KEY DEFAULT nextval('fatsecret_food_entries_id_seq'),
    import_id INTEGER NOT NULL,
    food_entry_id VARCHAR,
    entry_date DATE NOT NULL,
    meal VARCHAR,
    food_id VARCHAR,
    serving_id VARCHAR,
    number_of_units DOUBLE,
    food_entry_name VARCHAR,
    food_entry_description VARCHAR,
    calories DOUBLE,
    carbohydrate DOUBLE,
    protein DOUBLE,
    fat DOUBLE,
    saturated_fat DOUBLE,
    polyunsaturated_fat DOUBLE,
    monounsaturated_fat DOUBLE,
    trans_fat DOUBLE,
    fiber DOUBLE,
    sugar DOUBLE,
    sodium DOUBLE,
    cholesterol DOUBLE,
    potassium DOUBLE,
    vitamin_a DOUBLE,
    vitamin_c DOUBLE,
    calcium DOUBLE,
    iron DOUBLE,
    created_at TIMESTAMP DEFAULT current_timestamp
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_fatsecret_food_entries
    ON fatsecret_food_entries (
        coalesce(food_entry_id, ''),
        entry_date,
        coalesce(meal, ''),
        coalesce(food_entry_name, ''),
        coalesce(CAST(calories AS VARCHAR), '')
    );

CREATE INDEX IF NOT EXISTS idx_fatsecret_food_entries_date
    ON fatsecret_food_entries (entry_date);
