CREATE TABLE bench_protocols (
 digest TEXT PRIMARY KEY, version TEXT NOT NULL, config TEXT NOT NULL, catalog TEXT NOT NULL
) STRICT;
CREATE TABLE bench_scenarios (
 freeze TEXT NOT NULL REFERENCES bench_protocols(digest), code TEXT NOT NULL, definition TEXT NOT NULL,
 PRIMARY KEY(freeze,code)
) STRICT;
CREATE TABLE bench_strategies (
 freeze TEXT NOT NULL REFERENCES bench_protocols(digest), name TEXT NOT NULL, model TEXT,
 PRIMARY KEY(freeze,name)
) STRICT;
CREATE TABLE bench_series (
 id TEXT PRIMARY KEY, phase TEXT NOT NULL, state TEXT NOT NULL,
 created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, freeze TEXT NOT NULL REFERENCES bench_protocols(digest), revision TEXT NOT NULL,
 config TEXT NOT NULL, cap INTEGER NOT NULL CHECK(cap>=0), stop INTEGER NOT NULL DEFAULT 0
) STRICT;
CREATE TABLE bench_runs (
 id INTEGER PRIMARY KEY, series TEXT NOT NULL REFERENCES bench_series(id),
 scenario TEXT NOT NULL, strategy TEXT NOT NULL, repetition INTEGER NOT NULL, position INTEGER NOT NULL,
 status TEXT NOT NULL DEFAULT 'NOT RUN', elapsed_ms INTEGER, result TEXT, grade TEXT, error TEXT,
 UNIQUE(series,scenario,strategy,repetition), UNIQUE(series,position)
) STRICT;
CREATE TABLE bench_attempts (
 id TEXT PRIMARY KEY REFERENCES econ_calls(id), run INTEGER NOT NULL REFERENCES bench_runs(id),
 number INTEGER NOT NULL, escalation INTEGER NOT NULL, UNIQUE(run,number)
) STRICT;
