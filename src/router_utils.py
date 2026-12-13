import asyncio
import logging
from collections import deque
from typing import Optional, Any

from bson import ObjectId
from fastapi import HTTPException

from .crypto_helper import decrypt_dict

logger = logging.getLogger("laundry-management.audit")

# Bounded in-memory fallback for audit entries whose DB write failed. The
# database stays the primary store; flush_pending_audits() retries them.
_AUDIT_FALLBACK_MAX = 1000
_audit_fallback: deque = deque(maxlen=_AUDIT_FALLBACK_MAX)
_audit_fallback_lock = asyncio.Lock()


def parse_object_id(value: str, label: str = "id") -> ObjectId:
    """Parse and validate a string into a MongoDB ObjectId."""
    try:
        return ObjectId(value)
    except Exception:
        raise HTTPException(status_code=400, detail=f"Invalid {label}: {value}")


def serialize(doc: dict, sensitive_fields: list, exclude_fields: Optional[list] = None) -> dict:
    """Decrypt a stored document and convert _id to id. Excludes encryption metadata and search tokens."""
    exclude = exclude_fields or []
    if "encryption_metadata" in doc:
        try:
            decrypted = decrypt_dict(doc, sensitive_fields)
        except (ValueError, KeyError):
            decrypted = {
                k: v
                for k, v in doc.items()
                if k != "encryption_metadata" and not k.endswith("_search")
            }
    else:
        decrypted = {k: v for k, v in doc.items() if not k.endswith("_search")}

    result = {}
    for key, val in decrypted.items():
        if key == "_id":
            result["id"] = str(val)
        elif key not in exclude:
            result[key] = val
    return result


async def log_audit(
    auth_id,
    action: str,
    entity_type: str,
    entity_id: Optional[str],
    details: Optional[dict] = None,
    audit_collection: Any = None,
    laundry_id: Optional[str] = None,
) -> bool:
    """Write an audit trail entry.

    ``auth_id`` may be either the raw actor id (legacy call sites) or the
    FastAPI session dict, from which the actor id and tenant are derived so
    every entry is stamped with the laundry it belongs to.

    Writes the canonical field set (``auth_id``/``entity_type``/``timestamp``)
    plus the legacy aliases (``user_id``/``entity``/``created_at``) that the
    audit readers still key on, so a single write is readable from either
    convention. Returns ``True`` when the write succeeded; a failed write is
    logged (never silently swallowed) and returns ``False``.

    0007 audit-log integrity (mirrors the bill-service writer):
    ``action``/``entity_type`` are trimmed and required — a blank value
    writes nothing and returns ``False`` instead of persisting a row no
    reader can attribute. A present-but-blank ``entity_id`` is likewise
    refused, while an explicit ``None`` is preserved: collection-level
    events (e.g. attendance ``bulk-set``) pass ``None`` deliberately and
    carry their identifying data in ``details``. The actor is trimmed and
    never blank — missing/``None``/whitespace actors are recorded as
    ``system`` (previously ``str(None)`` wrote the literal actor ``"None"``).
    ``laundry_id`` is trimmed and only stamped when non-blank, so tenant
    scoping never keys on a whitespace tenant. Non-dict ``details`` are
    preserved under a ``value`` key rather than stored off-schema.
    """
    from datetime import datetime, timezone

    if isinstance(auth_id, dict):
        session = auth_id
        auth_id = str(session.get("user_id") or session.get("auth_id") or "")
        if laundry_id is None:
            laundry_id = (session.get("laundry_id") or "").strip().lower() or None
    else:
        auth_id = "" if auth_id is None else str(auth_id)
    actor = auth_id.strip() or "system"

    clean_action = str(action or "").strip()
    clean_entity_type = str(entity_type or "").strip()
    if entity_id is None:
        clean_entity_id = None
    else:
        clean_entity_id = str(entity_id).strip()
    if not clean_action or not clean_entity_type or clean_entity_id == "":
        logger.warning(
            "Audit write refused (blank action/entity) action=%r entity_type=%r entity_id=%r",
            action, entity_type, entity_id,
        )
        return False

    clean_laundry_id = str(laundry_id or "").strip() or None
    if details is None:
        clean_details: dict = {}
    elif isinstance(details, dict):
        clean_details = details
    else:
        clean_details = {"value": details}

    if audit_collection is None:
        from .database.main_db import audit_logs_collection

        audit_collection = audit_logs_collection()

    now = datetime.now(timezone.utc)
    entry = {
        # canonical
        "auth_id": actor,
        "action": clean_action,
        "entity_type": clean_entity_type,
        "entity_id": clean_entity_id,
        "details": clean_details,
        "timestamp": now,
        # legacy aliases kept for readers that still key on them
        "user_id": actor,
        "entity": clean_entity_type,
        "created_at": now,
    }
    if clean_laundry_id:
        entry["laundry_id"] = clean_laundry_id
    try:
        await audit_collection.insert_one(entry)
        return True
    except Exception:
        logger.warning(
            "Audit write failed action=%s entity_type=%s entity_id=%s auth_id=%s",
            action, entity_type, entity_id, auth_id, exc_info=True,
        )
        async with _audit_fallback_lock:
            _audit_fallback.append((audit_collection, entry))
        try:
            asyncio.get_running_loop().create_task(_retry_audit_write(audit_collection, entry))
        except RuntimeError:
            pass
        return False


async def _retry_audit_write(audit_collection, entry: dict) -> None:
    await asyncio.sleep(0.5)
    try:
        await audit_collection.insert_one(entry)
    except Exception:
        logger.warning(
            "Audit retry failed action=%s entity_type=%s entity_id=%s",
            entry.get("action"), entry.get("entity_type"), entry.get("entity_id"),
            exc_info=True,
        )
        return
    async with _audit_fallback_lock:
        try:
            _audit_fallback.remove((audit_collection, entry))
        except ValueError:
            pass


async def flush_pending_audits() -> int:
    """Retry buffered audit entries against the DB. Returns entries written."""
    written = 0
    while True:
        async with _audit_fallback_lock:
            if not _audit_fallback:
                return written
            collection, entry = _audit_fallback.popleft()
        try:
            await collection.insert_one(entry)
            written += 1
        except Exception:
            logger.warning(
                "Audit flush failed action=%s entity_type=%s entity_id=%s",
                entry.get("action"), entry.get("entity_type"), entry.get("entity_id"),
                exc_info=True,
            )
            async with _audit_fallback_lock:
                _audit_fallback.append((collection, entry))
            return written