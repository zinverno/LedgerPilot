CREATE TABLE econ_sources (
 shop TEXT PRIMARY KEY, ledger_path TEXT NOT NULL
) STRICT;
CREATE TABLE econ_accounts (
 shop TEXT NOT NULL REFERENCES econ_sources(shop), customer TEXT NOT NULL,
 threshold_k INTEGER NOT NULL DEFAULT 0 CHECK(threshold_k>=0),
 single_k INTEGER NOT NULL DEFAULT 100000 CHECK(single_k>=0),
 total_k INTEGER NOT NULL DEFAULT 500000 CHECK(total_k>=0),
 autopay INTEGER NOT NULL DEFAULT 0 CHECK(autopay IN(0,1)),
 mandate_payment TEXT, version INTEGER NOT NULL DEFAULT 1,
 PRIMARY KEY(shop,customer)
) STRICT;
CREATE TABLE econ_tasks (
 id TEXT PRIMARY KEY, shop TEXT NOT NULL, customer TEXT NOT NULL, spec TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT 'ready', needed INTEGER NOT NULL DEFAULT 0, last_quote TEXT,
 FOREIGN KEY(shop,customer) REFERENCES econ_accounts(shop,customer)
) STRICT;
CREATE TABLE econ_calls (
 id TEXT PRIMARY KEY, stage TEXT NOT NULL, task TEXT REFERENCES econ_tasks(id),
 shop TEXT, customer TEXT,
 ordinal INTEGER NOT NULL, model TEXT NOT NULL, estimate INTEGER NOT NULL,
 client_hold INTEGER NOT NULL, state TEXT NOT NULL, gen TEXT UNIQUE, exact_rub TEXT,
 result TEXT, valid INTEGER, client_charge INTEGER NOT NULL DEFAULT 0, elapsed_ms INTEGER,
 input_tokens INTEGER, output_tokens INTEGER, reason TEXT, overrun INTEGER NOT NULL DEFAULT 0,
 FOREIGN KEY(shop,customer) REFERENCES econ_accounts(shop,customer),
 UNIQUE(task,ordinal), FOREIGN KEY(stage,id) REFERENCES reservations(shop_id,id)
) STRICT;
CREATE TABLE econ_funding (
 id TEXT PRIMARY KEY, task TEXT NOT NULL REFERENCES econ_tasks(id), version INTEGER NOT NULL,
 kind TEXT NOT NULL, amount_k INTEGER NOT NULL CHECK(amount_k>0), source TEXT,
 state TEXT NOT NULL, created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;
CREATE UNIQUE INDEX one_open_funding ON econ_funding(task) WHERE state IN ('proposed','authorized','linked');
CREATE INDEX economics_tasks_by_account ON econ_tasks(shop,customer);
