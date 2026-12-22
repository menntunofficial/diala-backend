"""Import every model so metadata is complete (Alembic, tests)."""
from app.models_base import Base  # noqa: F401
from app.models_tenancy import *  # noqa: F401,F403
from app.models_leads import *  # noqa: F401,F403
from app.models_calls import *  # noqa: F401,F403
from app.models_work import *  # noqa: F401,F403
from app.models_ops import *  # noqa: F401,F403
from app.models_whatsapp import *  # noqa: F401,F403

from app.models_tenancy import (AppRelease, Consent, Device, DeviceChangeRequest, PaymentReceived,  # noqa: E402,F401
                                PlanConfig, RefreshToken, Subscription, SupportAccessGrant, SupportedDeviceModel,
                                Team, Tenant, User)
from app.models_leads import (CustomField, ExportJob, ImportJob, Lead, LeadCaptureKey, LeadEvent,  # noqa: E402,F401
                              LeadOwner, LeadStatus, MediaLibraryItem, Note, Project, SharedCustomerEvent, Tag)
from app.models_calls import AIModelConfig, Call, CallAIResult, RecordingDiagnostic  # noqa: E402,F401
from app.models_work import (AttendanceDay, Booking, CommissionSlab, Followup, Holiday, Leave,  # noqa: E402,F401
                             SiteVisit, Target)
from app.models_ops import (Alert, AuditLog, BadgeAward, InboxItem, MetricsDailyUser,  # noqa: E402,F401
                            MetricsHourlyTenant, ReportPreference, ReportRun, UsageDailyTenant, WebhookEvent)


def rls_tables() -> list[str]:
    out = []
    for mapper in Base.registry.mappers:
        cls = mapper.class_
        if getattr(cls, "__rls__", False):
            out.append(cls.__tablename__)
    return sorted(set(out))
