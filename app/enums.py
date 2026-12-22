"""All enumerations (stored as native PostgreSQL enums)."""
from __future__ import annotations

import enum


class S(str, enum.Enum):
    def __str__(self) -> str:  # pragma: no cover
        return self.value


class Plan(S):
    basic = "basic"; pro = "pro"


class TenantStatus(S):
    trial = "trial"; active = "active"; past_due = "past_due"; suspended = "suspended"; closed = "closed"


class SummaryLanguage(S):
    hi = "hi"; hinglish = "hinglish"; en = "en"


class Role(S):
    super_admin = "super_admin"; client_admin = "client_admin"; manager = "manager"; telecaller = "telecaller"


class UserStatus(S):
    active = "active"; deactivated = "deactivated"


class CreatedVia(S):
    import_ = "import"; manual = "manual"; incoming_call = "incoming_call"; outgoing_call = "outgoing_call"
    whatsapp = "whatsapp"; portal = "portal"


class OwnerRole(S):
    owner = "owner"; co_owner = "co_owner"


class Channel(S):
    sim = "sim"; whatsapp = "whatsapp"


class Direction(S):
    outgoing = "outgoing"; incoming = "incoming"; missed = "missed"; rejected = "rejected"; blocked = "blocked"


class RecordingStatus(S):
    not_expected = "not_expected"; pending = "pending"; uploaded = "uploaded"; missing = "missing"
    expired = "expired"; deleted = "deleted"


class AIStatus(S):
    not_eligible = "not_eligible"; queued = "queued"; processing = "processing"; done = "done"
    failed = "failed"; skipped_cap = "skipped_cap"; skipped_no_key = "skipped_no_key"
    skipped_plan = "skipped_plan"


class TranscriptStatus(S):
    none = "none"; available = "available"; requested = "requested"; failed = "failed"


class FollowupType(S):
    call = "call"; whatsapp = "whatsapp"; site_visit = "site_visit"


class FollowupStatus(S):
    due = "due"; done_on_time = "done_on_time"; done_late = "done_late"; overdue = "overdue"; cancelled = "cancelled"


class TargetScope(S):
    user = "user"; team = "team"


class Period(S):
    day = "day"; week = "week"; month = "month"


class SharedDecision(S):
    pending = "pending"; keep = "keep"; handover = "handover"; co_own = "co_own"


class Severity(S):
    red = "red"; yellow = "yellow"


class AlertStatus(S):
    open = "open"; acknowledged = "acknowledged"; resolved = "resolved"


class SubscriptionStatus(S):
    trial = "trial"; active = "active"; due = "due"; overdue = "overdue"; suspended = "suspended"


class PaymentMode(S):
    bank_transfer = "bank_transfer"; upi = "upi"; cheque = "cheque"


class JobStatus(S):
    queued = "queued"; running = "running"; done = "done"; failed = "failed"


class WebhookSource(S):
    meta = "meta"; lead_capture = "lead_capture"


class DeviceStatus(S):
    active = "active"; revoked = "revoked"; pending_approval = "pending_approval"


class RequestStatus(S):
    pending = "pending"; approved = "approved"; rejected = "rejected"


class AssignmentRule(S):
    round_robin = "round_robin"; fixed_user = "fixed_user"; unassigned = "unassigned"


class MediaType(S):
    image = "image"; document = "document"; video = "video"


class ConsentType(S):
    employee_monitoring = "employee_monitoring"


class Colour(S):
    green = "green"; yellow = "yellow"; red = "red"; blue = "blue"; purple = "purple"; grey = "grey"


# ---- WhatsApp (tables only in this build; WHATSAPP_ENABLED=false) --------
class WaDirection(S):
    inbound = "inbound"; outbound = "outbound"


class WaMessageType(S):
    text = "text"; template = "template"; image = "image"; document = "document"; audio = "audio"
    video = "video"; interactive = "interactive"; reaction = "reaction"; location = "location"


class WaMessageStatus(S):
    queued = "queued"; sent = "sent"; delivered = "delivered"; read = "read"; failed = "failed"; received = "received"


class WaRoutingRule(S):
    round_robin = "round_robin"; fixed_user = "fixed_user"; unassigned_queue = "unassigned_queue"


class WaPermissionStatus(S):
    not_requested = "not_requested"; pending = "pending"; granted = "granted"; denied = "denied"; expired = "expired"


class WaVerificationStatus(S):
    pending = "pending"; verified = "verified"; rejected = "rejected"


class WaTemplateStatus(S):
    pending = "pending"; approved = "approved"; rejected = "rejected"; paused = "paused"; disabled = "disabled"


class WaPricingCategory(S):
    marketing = "marketing"; utility = "utility"; authentication = "authentication"; service = "service"
    voice = "voice"
