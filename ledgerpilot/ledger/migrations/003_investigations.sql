CREATE TABLE integrity_cases (
 id INTEGER PRIMARY KEY, shop_id TEXT NOT NULL, order_id TEXT NOT NULL, kind TEXT NOT NULL,
 severity TEXT NOT NULL, certainty TEXT NOT NULL, impact INTEGER NOT NULL,
 status TEXT NOT NULL, revision INTEGER NOT NULL, digest TEXT NOT NULL,
 UNIQUE(shop_id,order_id,kind), UNIQUE(shop_id,id),
 FOREIGN KEY(shop_id,order_id) REFERENCES orders(shop_id,id)
) STRICT;

CREATE TABLE investigation_runs (
 id INTEGER PRIMARY KEY, shop_id TEXT NOT NULL, case_id INTEGER NOT NULL,
 revision INTEGER NOT NULL, model TEXT NOT NULL, status TEXT NOT NULL,
 started TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, finished TEXT,
 UNIQUE(shop_id,case_id,id), FOREIGN KEY(shop_id,case_id) REFERENCES integrity_cases(shop_id,id)
) STRICT;

CREATE TABLE case_evidence (
 id INTEGER PRIMARY KEY, shop_id TEXT NOT NULL, case_id INTEGER NOT NULL, revision INTEGER NOT NULL,
 run_id INTEGER, source TEXT NOT NULL, data TEXT NOT NULL, created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 FOREIGN KEY(shop_id,case_id) REFERENCES integrity_cases(shop_id,id),
 FOREIGN KEY(shop_id,case_id,run_id) REFERENCES investigation_runs(shop_id,case_id,id)
) STRICT;

CREATE TABLE proposed_actions (
 id INTEGER PRIMARY KEY, shop_id TEXT NOT NULL, case_id INTEGER NOT NULL, revision INTEGER NOT NULL,
 kind TEXT NOT NULL, digest TEXT NOT NULL, amount INTEGER NOT NULL, currency TEXT NOT NULL CHECK(currency='RUB'),
 citations TEXT NOT NULL, state TEXT NOT NULL, UNIQUE(shop_id,id),
 FOREIGN KEY(shop_id,case_id) REFERENCES integrity_cases(shop_id,id)
) STRICT;

CREATE TABLE action_approvals (
 shop_id TEXT NOT NULL, action_id INTEGER NOT NULL, digest TEXT NOT NULL, decision TEXT NOT NULL,
 actor TEXT NOT NULL, created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(shop_id,action_id),
 FOREIGN KEY(shop_id,action_id) REFERENCES proposed_actions(shop_id,id)
) STRICT;

CREATE TABLE model_calls (
 id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES investigation_runs(id),
 model TEXT NOT NULL, generation_id TEXT, prompt_tokens INTEGER, completion_tokens INTEGER,
 cost_nanorub INTEGER, reserved_nanorub INTEGER NOT NULL, latency_ms INTEGER, status TEXT NOT NULL
) STRICT;

CREATE TABLE integrity_clock (
 shop_id TEXT NOT NULL, payment_id TEXT NOT NULL, first_seen INTEGER NOT NULL, PRIMARY KEY(shop_id,payment_id)
) STRICT;
CREATE TABLE pilot_orders (
 shop_id TEXT NOT NULL, order_id TEXT NOT NULL, PRIMARY KEY(shop_id,order_id),
 FOREIGN KEY(shop_id,order_id) REFERENCES orders(shop_id,id)
) STRICT;

ALTER TABLE model_calls ADD COLUMN exact_cost_rub TEXT;
ALTER TABLE model_calls ADD COLUMN budget_key TEXT;
