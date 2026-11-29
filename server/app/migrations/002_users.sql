-- Usernames are compared without regard to case.
UPDATE users SET username = lower(username);
CREATE UNIQUE INDEX users_username_lower ON users (lower(username));
ALTER TABLE users ADD COLUMN last_login timestamptz;
