"""Authentication / authorisation dependencies (see ``app.deps`` for the
implementation): bearer JWT, role checks, capability checks, forced password
change, 2FA gating, device binding and support-access grants."""
from app.deps import ADMIN_ONLY, APP, ORG, SUPER, Ctx, get_ctx, require, require_pro, roles, tenant_roles  # noqa: F401
