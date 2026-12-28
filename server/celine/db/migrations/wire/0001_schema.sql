-- The whole schema of var/wire.db, attached to celine.db as `wire` while Interaction log
-- (`wire_log`) is on (core/store.py): the compressed model request bodies and raw
-- provider responses. A fresh file applies it and is at 1.

CREATE TABLE request_bodies (
  message_id TEXT NOT NULL,
  step       INTEGER NOT NULL,
  body       BLOB NOT NULL,            -- zlib(json)
  PRIMARY KEY (message_id, step)
);

CREATE TABLE raw_responses (
  message_id TEXT PRIMARY KEY,
  body       TEXT NOT NULL
);
