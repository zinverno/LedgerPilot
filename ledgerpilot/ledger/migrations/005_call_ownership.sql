-- A task, its client reserve and the provider charge must refer to the same account.
CREATE UNIQUE INDEX task_owner ON econ_tasks(id,shop,customer);
ALTER TABLE econ_calls RENAME TO econ_calls_v4;
CREATE TABLE econ_calls (
 id TEXT PRIMARY KEY, stage TEXT NOT NULL, task TEXT, shop TEXT, customer TEXT,
 ordinal INTEGER NOT NULL, model TEXT NOT NULL, estimate INTEGER NOT NULL CHECK(estimate>0),
 client_hold INTEGER NOT NULL CHECK(client_hold>=0), state TEXT NOT NULL,
 gen TEXT UNIQUE, exact_rub TEXT, result TEXT, valid INTEGER,
 client_charge INTEGER NOT NULL DEFAULT 0 CHECK(client_charge BETWEEN 0 AND client_hold),
 elapsed_ms INTEGER, input_tokens INTEGER, output_tokens INTEGER, reason TEXT,
 overrun INTEGER NOT NULL DEFAULT 0,
 CHECK((shop IS NULL)=(customer IS NULL)),
 CHECK(task IS NULL OR shop IS NOT NULL),
 FOREIGN KEY(shop,customer) REFERENCES econ_accounts(shop,customer),
 FOREIGN KEY(task,shop,customer) REFERENCES econ_tasks(id,shop,customer),
 UNIQUE(task,ordinal), FOREIGN KEY(stage,id) REFERENCES reservations(shop_id,id)
) STRICT;
INSERT INTO econ_calls SELECT * FROM econ_calls_v4;
DROP TABLE econ_calls_v4;
