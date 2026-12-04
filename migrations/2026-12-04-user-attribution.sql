-- Add optional first-party acquisition attribution column to users table.
-- Populated once at account registration (POST /api/v1/auth/register).
-- Run manually in production BEFORE deploying the landing frontend change.

ALTER TABLE users
ADD COLUMN IF NOT EXISTS attribution JSONB DEFAULT NULL;
