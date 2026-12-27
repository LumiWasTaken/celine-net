-- FTS5 index over intercom subject and text for global search (server/celine/search.py)
CREATE VIRTUAL TABLE intercom_fts USING fts5(
  subject,
  text,
  content='intercom',
  content_rowid='id',
  tokenize='unicode61'
);

CREATE TRIGGER intercom_ai AFTER INSERT ON intercom BEGIN
  INSERT INTO intercom_fts(rowid, subject, text)
  VALUES (new.id, coalesce(new.subject, ''), new.text);
END;

CREATE TRIGGER intercom_ad AFTER DELETE ON intercom BEGIN
  INSERT INTO intercom_fts(intercom_fts, rowid, subject, text)
  VALUES ('delete', old.id, coalesce(old.subject, ''), old.text);
END;

CREATE TRIGGER intercom_au AFTER UPDATE ON intercom BEGIN
  INSERT INTO intercom_fts(intercom_fts, rowid, subject, text)
  VALUES ('delete', old.id, coalesce(old.subject, ''), old.text);
  INSERT INTO intercom_fts(rowid, subject, text)
  VALUES (new.id, coalesce(new.subject, ''), new.text);
END;

INSERT INTO intercom_fts(intercom_fts) VALUES('rebuild');
