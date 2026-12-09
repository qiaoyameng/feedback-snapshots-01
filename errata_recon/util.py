"""Small helpers shared by the fixtures, tests and the CLI demo."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import shutil
from typing import Any, Dict, Optional

from .model import MovementPermit


def sign_permit(permit: MovementPermit, secret: str) -> MovementPermit:
    """Populate ``permit.signature`` using the same canonical payload as verify."""
    payload = json.dumps(
        permit.canonical_payload(), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    permit.signature = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return permit


def write_json(path: str, payload: Any) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")


def read_json(path: str) -> Any:
    with open(path, "r", encoding="utf-8-sig") as handle:
        return json.load(handle)


def permit_document(permit: MovementPermit) -> Dict[str, Any]:
    return permit.to_dict()


def clone_tree(source: str, destination: str) -> None:
    if os.path.exists(destination):
        shutil.rmtree(destination)
    shutil.copytree(source, destination)
