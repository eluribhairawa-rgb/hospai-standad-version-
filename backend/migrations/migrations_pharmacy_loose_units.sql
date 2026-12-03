-- Track loose tablets/units when breaking a strip during pharmacy dispense
ALTER TABLE pharmacy_inventory ADD COLUMN IF NOT EXISTS loose_units INTEGER NOT NULL DEFAULT 0;
