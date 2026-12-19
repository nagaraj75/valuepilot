"""Persistence for assessment records.

Backends:
- Supabase (PostgREST, server-side) when SUPABASE_SERVICE_ROLE_KEY is set.
- Local JSON files by default outside Vercel (``VALUEPILOT_STORE=file``).
- Disabled no-op store on Vercel without Supabase credentials, with legacy
  publishable/anon keys only, or with ``VALUEPILOT_STORE=none``.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib import error, parse, request

SUPABASE_DEFAULT_URL = "https://agivswajpfdmyifrtyua.supabase.co"
SUPABASE_TABLE_DEFAULT = "valuepilot_assessments"
DEFAULT_DATA_DIR = Path(__file__).resolve().parent.parent / ".valuepilot-data" / "assessments"
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
SUMMARY_FIELDS = (
    "id", "initiative_id", "scenario_id", "disposition", "outcome_state",
    "primary_metric", "confidence", "attribution", "net_value", "roi_pct",
    "composite_score", "hard_gate_failed", "owner", "created_at",
)


class StoreError(RuntimeError):
    """Persistence backend failed; safe to show to the operator."""


def build_record(assessment: dict[str, Any], markdown: str) -> dict[str, Any]:
    decision = assessment.get("decision") or {}
    scenario = assessment.get("scenario") or {}
    return {
        "id": str(uuid.uuid4()),
        "initiative_id": str(assessment.get("initiative_id") or "unknown"),
        "scenario_id": scenario.get("id"),
        "disposition": decision.get("disposition") or "defer",
        "outcome_state": assessment.get("outcome_state"),
        "primary_metric": assessment.get("primary_metric"),
        "confidence": assessment.get("confidence"),
        "attribution": assessment.get("attribution"),
        "net_value": assessment.get("net_value"),
        "roi_pct": assessment.get("roi_pct"),
        "composite_score": assessment.get("composite_score"),
        "hard_gate_failed": bool(assessment.get("hard_gate_failed")),
        "owner": decision.get("accountable_owner"),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "assessment": assessment,
        "markdown": markdown,
    }


class FileStore:
    backend = "file"
    enabled = True
    reason = ""

    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)

    def _path(self, record_id: str) -> Path | None:
        if not _ID_RE.match(record_id):
            return None
        return self.directory / f"{record_id}.json"

    def save(self, record: dict[str, Any]) -> dict[str, Any]:
        path = self._path(str(record["id"]))
        if path is None:
            raise StoreError("invalid record id")
        self.directory.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(record, indent=2, default=str), encoding="utf-8")
        os.replace(tmp, path)
        return record

    def list(self) -> list[dict[str, Any]]:
        if not self.directory.exists():
            return []
        records: list[dict[str, Any]] = []
        for path in self.directory.glob("*.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            records.append({k: data.get(k) for k in SUMMARY_FIELDS})
        records.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
        return records[:100]

    def get(self, record_id: str) -> dict[str, Any] | None:
        path = self._path(record_id)
        if path is None or not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None


class SupabaseStore:
    backend = "supabase"
    enabled = True
    reason = ""

    def __init__(self, url: str, key: str, table: str = SUPABASE_TABLE_DEFAULT) -> None:
        self.url = url.rstrip("/")
        self._key = key
        self.table = table

    def _request(
        self,
        method: str,
        query: str = "",
        body: Any | None = None,
        prefer: str | None = None,
    ) -> Any:
        data = json.dumps(body, default=str).encode("utf-8") if body is not None else None
        headers = {
            "apikey": self._key,
            "Authorization": f"Bearer {self._key}",
            "Content-Type": "application/json",
        }
        if prefer:
            headers["Prefer"] = prefer
        req = request.Request(
            f"{self.url}/rest/v1/{parse.quote(self.table)}{query}",
            data=data,
            headers=headers,
            method=method,
        )
        try:
            with request.urlopen(req, timeout=15) as response:
                raw = response.read()
            return json.loads(raw) if raw else None
        except error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise StoreError(f"Supabase {method} failed ({exc.code}): {detail}") from exc
        except error.URLError as exc:
            raise StoreError(f"Supabase unreachable: {exc.reason}") from exc
        except (TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise StoreError(f"Supabase request failed: {exc}") from exc

    def save(self, record: dict[str, Any]) -> dict[str, Any]:
        self._request("POST", body=record, prefer="return=minimal")
        return record

    def list(self) -> list[dict[str, Any]]:
        query = f"?select={','.join(SUMMARY_FIELDS)}&order=created_at.desc&limit=100"
        data = self._request("GET", query) or []
        return list(data)

    def get(self, record_id: str) -> dict[str, Any] | None:
        query = f"?id=eq.{parse.quote(record_id)}&select=*&limit=1"
        data = self._request("GET", query) or []
        return data[0] if data else None


class NullStore:
    backend = "none"
    enabled = False

    def __init__(self, reason: str = "Persistence is not configured.") -> None:
        self.reason = reason

    def save(self, record: dict[str, Any]) -> dict[str, Any]:
        return record

    def list(self) -> list[dict[str, Any]]:
        return []

    def get(self, record_id: str) -> dict[str, Any] | None:
        return None


def _load_dotenv() -> None:
    """Load project-root .env for local runs; real env vars always win."""
    path = Path(__file__).resolve().parent.parent / ".env"
    if os.getenv("VERCEL") or not path.exists():
        return
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def get_store() -> FileStore | SupabaseStore | NullStore:
    _load_dotenv()
    kind = os.getenv("VALUEPILOT_STORE", "").strip().lower()
    url = (os.getenv("SUPABASE_URL") or SUPABASE_DEFAULT_URL).strip()
    key = (os.getenv("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
    legacy_key = (os.getenv("SUPABASE_ANON_KEY") or os.getenv("SUPABASE_PUBLISHABLE_KEY") or "").strip()
    table = os.getenv("SUPABASE_TABLE", SUPABASE_TABLE_DEFAULT).strip() or SUPABASE_TABLE_DEFAULT

    if kind == "none":
        return NullStore("Persistence disabled with VALUEPILOT_STORE=none.")
    if kind == "supabase":
        if not key:
            return NullStore("VALUEPILOT_STORE=supabase but SUPABASE_SERVICE_ROLE_KEY is not set.")
        return SupabaseStore(url, key, table)
    if kind == "file":
        return FileStore(Path(os.getenv("VALUEPILOT_DATA_DIR", str(DEFAULT_DATA_DIR))))
    if key:
        return SupabaseStore(url, key, table)
    if legacy_key:
        return NullStore(
            "Publishable/anon Supabase keys are not accepted for server persistence. "
            "Lock down RLS and set SUPABASE_SERVICE_ROLE_KEY."
        )
    if os.getenv("VERCEL"):
        return NullStore("Set SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY in Vercel to enable portfolio persistence.")
    return FileStore(Path(os.getenv("VALUEPILOT_DATA_DIR", str(DEFAULT_DATA_DIR))))


def store_info(store: FileStore | SupabaseStore | NullStore) -> dict[str, Any]:
    return {"backend": store.backend, "enabled": store.enabled, "reason": store.reason}
