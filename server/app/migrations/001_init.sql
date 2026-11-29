CREATE TABLE settings (
    key   text PRIMARY KEY,
    value text NOT NULL
);

CREATE TABLE users (
    id            serial PRIMARY KEY,
    username      text UNIQUE NOT NULL,
    password_hash text NOT NULL,
    is_admin      boolean NOT NULL DEFAULT true,
    created_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE sessions (
    token_hash text PRIMARY KEY,
    user_id    integer NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at timestamptz NOT NULL
);

-- A node is anything that feeds us AIS: an RTL-SDR agent (HTTPS, keyed)
-- or a dedicated receiver sending raw NMEA over UDP (matched on source IP).
CREATE TABLE nodes (
    id         serial PRIMARY KEY,
    name       text NOT NULL,
    kind       text NOT NULL DEFAULT 'agent' CHECK (kind IN ('agent', 'udp')),
    key_hash   text UNIQUE,
    udp_source text UNIQUE,
    enabled    boolean NOT NULL DEFAULT true,
    lat        double precision,
    lon        double precision,
    created_at timestamptz NOT NULL DEFAULT now(),
    last_seen  timestamptz,
    last_ip    text,
    msg_total  bigint NOT NULL DEFAULT 0,
    status     jsonb NOT NULL DEFAULT '{}'
);

-- Hourly contribution per node: everything heard, how many of those it was
-- the first node to report, and the furthest position heard.
CREATE TABLE node_stats (
    node_id      integer NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    hour         timestamptz NOT NULL,
    msgs         integer NOT NULL DEFAULT 0,
    firsts       integer NOT NULL DEFAULT 0,
    max_range_km real NOT NULL DEFAULT 0,
    PRIMARY KEY (node_id, hour)
);

CREATE TABLE vessels (
    mmsi         bigint PRIMARY KEY,
    kind         text NOT NULL DEFAULT 'vessel',  -- vessel | base | aton | sar
    ais_class    text,                            -- A | B
    name         text,
    callsign     text,
    imo          bigint,
    ship_type    integer,
    to_bow       integer,
    to_stern     integer,
    to_port      integer,
    to_starboard integer,
    draught      real,
    destination  text,
    lat          double precision,
    lon          double precision,
    sog          real,
    cog          real,
    heading      integer,
    nav_status   integer,
    pos_time     timestamptz,
    first_seen   timestamptz NOT NULL DEFAULT now(),
    last_seen    timestamptz NOT NULL DEFAULT now(),
    last_node_id integer REFERENCES nodes(id) ON DELETE SET NULL
);
CREATE INDEX vessels_last_seen ON vessels (last_seen);

CREATE TABLE positions (
    id         bigserial PRIMARY KEY,
    mmsi       bigint NOT NULL,
    ts         timestamptz NOT NULL,
    lat        double precision NOT NULL,
    lon        double precision NOT NULL,
    sog        real,
    cog        real,
    heading    integer,
    nav_status integer,
    node_id    integer REFERENCES nodes(id) ON DELETE SET NULL
);
CREATE INDEX positions_mmsi_ts ON positions (mmsi, ts DESC);
CREATE INDEX positions_ts ON positions (ts);
