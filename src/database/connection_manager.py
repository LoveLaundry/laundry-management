from typing import Optional

from motor.motor_asyncio import AsyncIOMotorClient

from ..config import settings
from .document_store import AsyncSqlDocumentStore, derive_sql_role_url

ROLE_MAIN = "main"
ROLE_SECONDARY = "secondary"
ROLE_LOCAL = "local"

_clients: dict = {}
_mongo_uris: dict = {}


def _resolve_raw(role: str) -> tuple[str, str]:
    if role == ROLE_MAIN:
        return settings.resolve_main_uri(), settings.resolve_main_db()
    if role == ROLE_SECONDARY:
        return settings.resolve_secondary_uri(), settings.resolve_secondary_db()
    if role == ROLE_LOCAL:
        return settings.resolve_local_uri(), settings.resolve_local_db()
    raise ValueError(f"Unknown role: {role}")


def _resolve(role: str) -> tuple[str, str]:
    uri, db_name = _resolve_raw(role)
    if role.upper() != ROLE_MAIN.upper() and uri == "mongodb://unconfigured":
        main_uri, _ = _resolve_raw(ROLE_MAIN)
        if not main_uri.lower().startswith(("mongodb://", "mongodb+srv://")):
            suffix = "_secondary" if role.upper() == ROLE_SECONDARY.upper() else "_local"
            uri = derive_sql_role_url(main_uri, suffix)
            if db_name and not db_name.endswith(suffix):
                db_name += suffix
    return uri, db_name


def _is_mongo_uri(uri: str) -> bool:
    return uri.lower().startswith(("mongodb://", "mongodb+srv://"))


def _client_for(role: str):
    if role in _clients and _clients[role] is not None:
        return _clients[role]
    uri, _ = _resolve(role)
    if _is_mongo_uri(uri):
        _mongo_uris[role] = uri
        client = AsyncIOMotorClient(uri, serverSelectionTimeoutMS=5000)
    else:
        provider = (getattr(settings, "prisma_provider", None) or "").lower() or None
        client = AsyncSqlDocumentStore(uri, provider)
    _clients[role] = client
    return client


def _db_name_for(role: str) -> str:
    if role == ROLE_MAIN:
        return settings.resolve_main_db()
    if role == ROLE_SECONDARY:
        return settings.resolve_secondary_db()
    if role == ROLE_LOCAL:
        return settings.resolve_local_db()
    raise ValueError(f"Unknown role: {role}")


def get_database(role: str = ROLE_MAIN):
    uri, _ = _resolve(role)
    client = _client_for(role)
    db_name = _db_name_for(role)
    if _is_mongo_uri(uri):
        return client[db_name]
    return client[db_name]


async def ping(role: str = ROLE_MAIN) -> bool:
    try:
        uri, _ = _resolve(role)
        if not _is_mongo_uri(uri):
            return await _client_for(role).ping()
        await get_database(role).command("ping")
        return True
    except Exception:
        return False
