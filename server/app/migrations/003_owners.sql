-- Node owners: every node can belong to a user, who signs in to manage it.
ALTER TABLE users ADD COLUMN email text;
ALTER TABLE users ADD COLUMN display_name text;
ALTER TABLE users ADD COLUMN public_slug text;
ALTER TABLE users ADD COLUMN public_enabled boolean NOT NULL DEFAULT true;

UPDATE users SET public_slug = trim(both '-' from regexp_replace(lower(username), '[^a-z0-9]+', '-', 'g'));
UPDATE users SET public_slug = 'owner' WHERE public_slug = '';
UPDATE users u SET public_slug = u.public_slug || '-' || u.id
 WHERE EXISTS (SELECT 1 FROM users o WHERE o.public_slug = u.public_slug AND o.id < u.id);
ALTER TABLE users ALTER COLUMN public_slug SET NOT NULL;
CREATE UNIQUE INDEX users_public_slug ON users (public_slug);

ALTER TABLE nodes ADD COLUMN owner_id integer REFERENCES users(id) ON DELETE SET NULL;
CREATE INDEX nodes_owner ON nodes (owner_id);
