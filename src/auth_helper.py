"""JWT auth helpers for Laundry Management.

The shared token core (secret loading, ``verify_token``, bearer scheme) lives
in ``ll_common.auth``; this module keeps the laundry-management-specific
role/capability dependencies.
"""
from fastapi import HTTPException, Security, status

from .ll_common import auth as _impl

JWT_SECRET = _impl.JWT_SECRET
JWT_ALGORITHM = _impl.JWT_ALGORITHM
security = _impl.security
verify_token = _impl.verify_token


def __getattr__(name: str):
    return getattr(_impl, name)


def get_current_user(credentials=Security(security)) -> dict:
    token = credentials.credentials
    payload = verify_token(token)
    # Client portal tokens are scoped to client endpoints only. They must never
    # be accepted on staff/resource endpoints.
    if payload.get("token_kind") == "client" or isinstance(payload.get("client_scope"), dict):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Client session tokens are not valid for staff endpoints",
        )
    return payload


ROLE_CAPABILITIES = {
    "ADMIN": [
        "management:read", "management:write",
        "customer:read", "customer:write",
        "item:read", "item:write",
        "transaction:read", "transaction:write",
        "expense:read", "expense:write",
        "employee:read", "employee:write",
        "salary:read", "salary:write",
        "payment:read", "payment:write",
        "report:read", "report:write", "dashboard:read", "import:write",
    ],
    "MANAGER": [
        "management:read", "management:write",
        "customer:read", "customer:write",
        "item:read", "item:write",
        "transaction:read", "transaction:write",
        "expense:read", "expense:write",
        "employee:read", "employee:write",
        "salary:read", "salary:write",
        "payment:read", "payment:write",
        "report:read", "report:write", "dashboard:read", "import:write",
    ],
    # The counter role: takes orders, records payments, sees the day's takings.
    #
    # It deliberately has no payroll, HR, expense or reporting access. Those
    # were readable by every STAFF token, so one compromised cashier account
    # exposed every employee's salary, the full expense ledger and company-wide
    # revenue. Anyone who can raise a payslip or a staff record needs MANAGER.
    "STAFF": [
        "management:read",
        "customer:read", "customer:write",
        "item:read",
        "transaction:read", "transaction:write",
        "payment:read",
        "dashboard:read",
    ],
    # Platform operators hold a global token with no laundry membership
    # snapshot. Historically they were denied every ADMIN endpoint, which
    # forced support work through per-laundry impersonation. Granting the
    # full ADMIN capability set keeps behaviour symmetric with the
    # user-service role model without widening any single endpoint.
    "PLATFORM_ADMIN": [
        "management:read", "management:write",
        "customer:read", "customer:write",
        "item:read", "item:write",
        "transaction:read", "transaction:write",
        "expense:read", "expense:write",
        "employee:read", "employee:write",
        "salary:read", "salary:write",
        "payment:read", "payment:write",
        "report:read", "report:write", "dashboard:read", "import:write",
    ],
}

# Platform administrators hold every capability: support-entry sessions must
# be able to operate inside the entered laundry. Narrower roles are unchanged.
ROLE_CAPABILITIES["PLATFORM_ADMIN"] = list(ROLE_CAPABILITIES["ADMIN"])


def require_capability(capability: str):
    """FastAPI dependency to validate fine-grained capabilities."""
    def dependency(current_user: dict = Security(get_current_user)):
        role = str(current_user.get("role") or "").upper()
        capabilities = ROLE_CAPABILITIES.get(role, [])
        if capability not in capabilities:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Role '{role}' is not authorized to perform this action (missing {capability})",
            )
        return current_user

    return dependency
