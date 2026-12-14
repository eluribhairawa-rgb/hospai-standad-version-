-- Add optional gender column to pre_bookings
ALTER TABLE pre_bookings
    ADD COLUMN IF NOT EXISTS gender TEXT;
