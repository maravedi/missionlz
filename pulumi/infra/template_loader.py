from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict

PROJECT_ROOT = Path(__file__).resolve().parents[2]
TEMPLATE_PATH = PROJECT_ROOT / "src" / "mlz.json"


@lru_cache(maxsize=1)
def load_template() -> Dict[str, Any]:
    """
    Read the compiled Mission Landing Zone ARM template from disk.
    """
    if not TEMPLATE_PATH.is_file():
        raise FileNotFoundError(f"Unable to locate template at {TEMPLATE_PATH}")
    with TEMPLATE_PATH.open("r", encoding="utf-8") as handle:
        return json.load(handle)
