"""Helpers used only by migration 0001 (frozen; later migrations must not
change this file's behaviour)."""
from __future__ import annotations

import json

from alembic import op

ROLES = ("diala_app", "diala_admin", "diala_readonly")
TENANT_EXPR = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"


def create_extensions() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto")
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")


def create_roles_and_grants() -> None:
    for role in ROLES:
        op.execute(f"""
        DO $$ BEGIN
          IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') THEN
            CREATE ROLE {role} NOLOGIN;
          END IF;
        END $$;""")
        # the migrating (master) user switches into these roles with SET LOCAL ROLE
        op.execute(f"""
        DO $$ BEGIN
          IF NOT pg_has_role(current_user, '{role}', 'MEMBER') THEN
            EXECUTE format('GRANT {role} TO %I', current_user);
          END IF;
        END $$;""")
    op.execute("GRANT USAGE ON SCHEMA public TO diala_app, diala_admin, diala_readonly")
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO diala_app, diala_admin")
    op.execute("GRANT SELECT ON ALL TABLES IN SCHEMA public TO diala_readonly")
    op.execute("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO diala_app, diala_admin")
    op.execute("ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES "
               "TO diala_app, diala_admin")
    op.execute("ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO diala_readonly")
    # audit log is append-only for every application role
    op.execute("REVOKE UPDATE, DELETE, TRUNCATE ON audit_log FROM diala_app, diala_admin, diala_readonly")
    # the alembic bookkeeping table is not for application roles
    op.execute("REVOKE ALL ON alembic_version FROM diala_app, diala_admin, diala_readonly")


def enable_rls(tables: list[str]) -> None:
    all_tables = list(tables) + ["tenants"]
    for t in all_tables:
        col = "id" if t == "tenants" else "tenant_id"
        op.execute(f"ALTER TABLE {t} ENABLE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY p_tenant_isolation ON {t} TO diala_app "
                   f"USING ({col} = {TENANT_EXPR}) WITH CHECK ({col} = {TENANT_EXPR})")
        op.execute(f"CREATE POLICY p_admin_all ON {t} TO diala_admin USING (true) WITH CHECK (true)")
        op.execute(f"CREATE POLICY p_readonly_select ON {t} FOR SELECT TO diala_readonly USING (true)")


def disable_rls(tables: list[str]) -> None:
    for t in list(tables) + ["tenants"]:
        for p in ("p_tenant_isolation", "p_admin_all", "p_readonly_select"):
            op.execute(f"DROP POLICY IF EXISTS {p} ON {t}")
        op.execute(f"ALTER TABLE {t} DISABLE ROW LEVEL SECURITY")


def drop_enums(names: list[str]) -> None:
    for n in names:
        op.execute(f"DROP TYPE IF EXISTS {n}")


def _q(v: object) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, (dict, list)):
        return "'" + json.dumps(v).replace("'", "''") + "'::jsonb"
    return "'" + str(v).replace("'", "''") + "'"


PLANS = [
    # prices are placeholders; super admin edits them in /admin/plans
    {"code": "basic", "name": "Basic", "price_per_seat_inr": 499, "min_seats": 3, "trial_days": 14,
     "features": {"ai": False, "reports": True, "alerts": True, "dashboard": True, "recordings": True}},
    {"code": "pro", "name": "Pro", "price_per_seat_inr": 999, "min_seats": 3, "trial_days": 14,
     "features": {"ai": True, "reports": True, "alerts": True, "dashboard": True, "recordings": True}},
]

# Prices per 1M tokens in USD are editable by the super admin; verify against
# Google's current price list before go-live.
AI_MODELS = [
    {"purpose": "call_analysis", "provider": "gemini", "model": "gemini-3.1-flash-lite", "temperature": 0.2,
     "max_tokens": 8192, "thinking_budget": 0, "input_price_per_m_usd": 0.10,
     "audio_input_price_per_m_usd": 0.30, "output_price_per_m_usd": 0.40},
    {"purpose": "call_analysis_deep", "provider": "gemini", "model": "gemini-3.6-flash", "temperature": 0.2,
     "max_tokens": 16384, "thinking_budget": 1024, "input_price_per_m_usd": 0.30,
     "audio_input_price_per_m_usd": 1.00, "output_price_per_m_usd": 2.50},
    {"purpose": "coaching", "provider": "gemini", "model": "gemini-3.6-flash", "temperature": 0.3,
     "max_tokens": 8192, "thinking_budget": 1024, "input_price_per_m_usd": 0.30,
     "audio_input_price_per_m_usd": 1.00, "output_price_per_m_usd": 2.50},
]

_TS = r"(?P<ts>\d{8}[_-]?\d{6}|\d{4}-\d{2}-\d{2}[ _-]\d{2}-\d{2}-\d{2})"
_NUM = r"(?P<number>\+?\d{6,15})"
DEVICE_MODELS = [
    {"manufacturer": "Xiaomi", "model": "*", "recording_paths": ["MIUI/sound_recorder/call_rec", "Recordings/Call"],
     "filename_patterns": [rf".*?{_NUM}.*?_{_TS}\.(mp3|m4a|aac|amr)$", rf".*{_TS}.*\.(mp3|m4a|aac|amr)$"],
     "notes": "MIUI/HyperOS dialer: Settings > Call recording > Record automatically"},
    {"manufacturer": "Samsung", "model": "*", "recording_paths": ["Recordings/Call", "Call"],
     "filename_patterns": [rf".*?{_NUM}.*?_{_TS}\.(m4a|amr)$", rf".*_{_TS}\.(m4a|amr)$"],
     "notes": "Samsung Phone app: Settings > Record calls > Auto record"},
    {"manufacturer": "OnePlus", "model": "*",
     "recording_paths": ["Recordings/PhoneRecord", "Music/Recordings/Call Recordings", "Recordings/Call Recordings"],
     "filename_patterns": [rf".*?{_NUM}.*?{_TS}\.(m4a|aac|amr|mp3)$"], "notes": "OxygenOS / ColorOS dialer"},
    {"manufacturer": "Vivo", "model": "*", "recording_paths": ["Record/Call", "Recordings/Call"],
     "filename_patterns": [rf".*?{_NUM}.*?{_TS}\.(m4a|amr|mp3)$"], "notes": "FuntouchOS / OriginOS"},
    {"manufacturer": "OPPO", "model": "*", "recording_paths": ["Music/Recordings/Call Recordings",
                                                              "Recordings/Call Recordings"],
     "filename_patterns": [rf".*?{_NUM}.*?{_TS}\.(m4a|aac|amr|mp3)$"], "notes": "ColorOS"},
    {"manufacturer": "realme", "model": "*", "recording_paths": ["Music/Recordings/Call Recordings",
                                                                "Recordings/Call Recordings"],
     "filename_patterns": [rf".*?{_NUM}.*?{_TS}\.(m4a|aac|amr|mp3)$"], "notes": "realme UI"},
    {"manufacturer": "motorola", "model": "*", "recording_paths": ["Recordings/Call", "Music/Call Recordings"],
     "filename_patterns": [rf".*?{_NUM}.*?{_TS}\.(m4a|amr|wav)$"], "notes": "Google dialer builds keep "
                                                                         "recordings private: unsupported",
     "is_supported": False},
    {"manufacturer": "Google", "model": "*", "recording_paths": [], "filename_patterns": [],
     "notes": "Pixel dialer stores recordings in app-private storage; not supported", "is_supported": False},
]


def seed_reference_data() -> None:
    for p in PLANS:
        op.execute(
            "INSERT INTO plans (code, name, price_per_seat_inr, min_seats, trial_days, features, active) VALUES "
            f"({_q(p['code'])}, {_q(p['name'])}, {p['price_per_seat_inr']}, {p['min_seats']}, {p['trial_days']}, "
            f"{_q(p['features'])}, true) ON CONFLICT (code) DO NOTHING")
    for m in AI_MODELS:
        op.execute(
            "INSERT INTO ai_model_config (purpose, provider, model, temperature, max_tokens, thinking_budget, "
            "input_price_per_m_usd, audio_input_price_per_m_usd, output_price_per_m_usd, enabled) VALUES ("
            + ", ".join(_q(m[k]) for k in ("purpose", "provider", "model", "temperature", "max_tokens",
                                            "thinking_budget", "input_price_per_m_usd",
                                            "audio_input_price_per_m_usd", "output_price_per_m_usd"))
            + ", true) ON CONFLICT (purpose) DO NOTHING")
    for d in DEVICE_MODELS:
        op.execute(
            "INSERT INTO supported_device_models (manufacturer, model, recording_paths, filename_patterns, notes, "
            f"is_supported) VALUES ({_q(d['manufacturer'])}, {_q(d['model'])}, {_q(d['recording_paths'])}, "
            f"{_q(d['filename_patterns'])}, {_q(d['notes'])}, {_q(d.get('is_supported', True))}) "
            "ON CONFLICT (manufacturer, model) DO NOTHING")
