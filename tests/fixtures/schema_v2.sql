
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
PRAGMA busy_timeout=10000;
CREATE TABLE IF NOT EXISTS groups (
 chat_id INTEGER PRIMARY KEY, title TEXT NOT NULL DEFAULT '', active INTEGER NOT NULL DEFAULT 1,
 enabled INTEGER NOT NULL DEFAULT 0, delay_seconds INTEGER NOT NULL DEFAULT 420,
 media TEXT NOT NULL, news_enabled INTEGER NOT NULL DEFAULT 0, games_enabled INTEGER NOT NULL DEFAULT 1, reports INTEGER NOT NULL DEFAULT 1,
 control_id INTEGER, control_thread INTEGER, version INTEGER NOT NULL DEFAULT 1, updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS bindings (user_id INTEGER, chat_id INTEGER REFERENCES groups(chat_id) ON DELETE CASCADE, PRIMARY KEY(user_id,chat_id));
CREATE TABLE IF NOT EXISTS selections (user_id INTEGER PRIMARY KEY, chat_id INTEGER REFERENCES groups(chat_id) ON DELETE CASCADE, selected_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS pending (
 chat_id INTEGER REFERENCES groups(chat_id) ON DELETE CASCADE, message_id INTEGER, media_type TEXT,
 created_at REAL, due_at REAL, attempts INTEGER NOT NULL DEFAULT 0, next_attempt REAL NOT NULL DEFAULT 0,
 thread_id INTEGER, kind TEXT NOT NULL DEFAULT 'media', PRIMARY KEY(chat_id,message_id)
);
CREATE INDEX IF NOT EXISTS pending_due ON pending(due_at,next_attempt);
CREATE TABLE IF NOT EXISTS audit (
 id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER, message_id INTEGER, media_type TEXT,
 status TEXT, detail TEXT, created_at REAL, reported INTEGER NOT NULL DEFAULT 0, thread_id INTEGER,
 UNIQUE(chat_id,message_id)
);
CREATE INDEX IF NOT EXISTS audit_reports ON audit(reported,created_at);
CREATE TABLE IF NOT EXISTS errors (
 id INTEGER PRIMARY KEY AUTOINCREMENT, fingerprint TEXT UNIQUE, category TEXT, detail TEXT,
 chat_id INTEGER, occurrences INTEGER NOT NULL DEFAULT 1, first_at REAL, last_at REAL, resolved INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS games (
 id TEXT PRIMARY KEY, chat_id INTEGER, message_id INTEGER, data TEXT, expires_at REAL
);
CREATE TABLE IF NOT EXISTS news_state (
 chat_id INTEGER PRIMARY KEY, message_id INTEGER, article_key TEXT, pinned INTEGER NOT NULL DEFAULT 0,
 pin_wanted INTEGER NOT NULL DEFAULT 0, sent_at REAL
);
CREATE TABLE IF NOT EXISTS news_seen (
 chat_id INTEGER, article_key TEXT, seen_at REAL, PRIMARY KEY(chat_id,article_key)
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
PRAGMA user_version=2;
