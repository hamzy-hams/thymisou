PRAGMA foreign_keys = ON;

-- All tables are derived from Markdown files, never a second source of truth.
CREATE TABLE IF NOT EXISTS documents (
    path TEXT PRIMARY KEY,
    digest TEXT NOT NULL,
    record_id TEXT UNIQUE,
    metadata_json TEXT NOT NULL,
    stat_json TEXT NOT NULL DEFAULT '[]',
    scope TEXT NOT NULL DEFAULT 'global',
    kind TEXT NOT NULL DEFAULT 'reference',
    basis TEXT NOT NULL DEFAULT 'reported',
    status TEXT NOT NULL DEFAULT 'active',
    superseded_from TEXT,
    valid_from TEXT,
    valid_until TEXT
);
CREATE INDEX IF NOT EXISTS documents_filter ON documents(status,scope,kind,basis);
CREATE TABLE IF NOT EXISTS index_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS aliases (
    term TEXT NOT NULL,
    document_path TEXT NOT NULL REFERENCES documents(path) ON DELETE CASCADE,
    PRIMARY KEY(term,document_path)
);
CREATE TABLE IF NOT EXISTS provenance (
    document_path TEXT NOT NULL REFERENCES documents(path) ON DELETE CASCADE,
    source TEXT NOT NULL,
    PRIMARY KEY(document_path,source)
);
CREATE INDEX IF NOT EXISTS provenance_source ON provenance(source,document_path);
CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY,
    document_path TEXT NOT NULL REFERENCES documents(path) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    aliases TEXT NOT NULL,
    topic TEXT NOT NULL,
    line_start INTEGER NOT NULL,
    UNIQUE(document_path, ordinal)
);
CREATE INDEX IF NOT EXISTS chunks_document ON chunks(document_path);
CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(
    title, body, aliases, topic,
    content='chunks', content_rowid='id', tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
    INSERT INTO search(rowid, title, body, aliases, topic)
    VALUES(new.id, new.title, new.body, new.aliases, new.topic);
END;
CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
    INSERT INTO search(search, rowid, title, body, aliases, topic)
    VALUES('delete', old.id, old.title, old.body, old.aliases, old.topic);
END;
CREATE TRIGGER IF NOT EXISTS chunks_au AFTER UPDATE ON chunks BEGIN
    INSERT INTO search(search, rowid, title, body, aliases, topic)
    VALUES('delete', old.id, old.title, old.body, old.aliases, old.topic);
    INSERT INTO search(rowid, title, body, aliases, topic)
    VALUES(new.id, new.title, new.body, new.aliases, new.topic);
END;
PRAGMA user_version = 3;
