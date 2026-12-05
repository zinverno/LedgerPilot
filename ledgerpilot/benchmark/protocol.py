"""Frozen inputs, implementations and price snapshot. The oracle is evaluator-only."""

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATA = Path(__file__).with_name("data")


def read(name):
    return json.loads((DATA / (name + ".json")).read_text())


CONFIG = read("strategies")
MODELS = CONFIG["models"]
CATALOG = read("catalog")
CASES = read("scenarios")
CALIBRATION = {
    f"C{i}": {
        "kind": "classify",
        "text": "Calibration: a refund was issued for a cancelled trial.",
        "wallet_k": 50000,
        "group": "Calibration",
    }
    for i in range(1, 4)
}


def hashes():
    paths = sorted(
        p
        for p in (ROOT / "ledgerpilot").rglob("*")
        if p.is_file()
        and p.suffix in {".py", ".sql", ".json"}
        and "web" not in p.parts
        and p.name != "freeze.json"
    )
    paths.extend([ROOT / "docs/schemas/yookassa.json", ROOT / "uv.lock"])
    return {
        str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in paths
    }


def fingerprint(parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def verified():
    manifest = read("freeze")
    if manifest != hashes():
        raise ValueError("Исходники или набор изменились после заморозки")
    return fingerprint(manifest)
