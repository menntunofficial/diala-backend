"""Checkpoint 2: schema, migrations, RLS, seeds, CLIs."""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from app.database import raw_session, tenant_session
from app.models_all import Base, rls_tables
from tests.conftest import make_tenant


async def test_downgrade_upgrade_round_trip():
    from app.cli.migrate import run
    assert run(["downgrade", "base"]) == 0
    async with raw_session() as db:
        n = (await db.execute(text("select count(*) from pg_tables where schemaname='public'"))).scalar()
        enums = (await db.execute(text("select count(*) from pg_type where typtype='e'"))).scalar()
    assert n == 1 and enums == 0  # only alembic_version remains
    assert run(["upgrade", "head"]) == 0
    from app.database import dispose_engine
    await dispose_engine()  # pooled connections cached the old enum type ids
    async with raw_session() as db:
        n = (await db.execute(text("select count(*) from pg_tables where schemaname='public'"))).scalar()
        pol = (await db.execute(text("select count(*) from pg_policies"))).scalar()
    assert n == len(Base.metadata.tables) + 1
    assert pol == (len(rls_tables()) + 1) * 3


async def test_every_tenant_table_has_rls_and_index():
    async with raw_session() as db:
        rows = (await db.execute(text(
            "select relname, relrowsecurity from pg_class where relkind='r' and relnamespace='public'::regnamespace"
        ))).all()
        idx = (await db.execute(text("select tablename, indexdef from pg_indexes where schemaname='public'"))).all()
    rls = dict(rows)
    for t in rls_tables():
        assert rls[t] is True, t
        assert any(r[0] == t and "tenant_id" in r[1] for r in idx), f"{t} has no tenant_id index"


async def test_rls_raw_sql_under_app_role():
    a = await make_tenant("A")
    b = await make_tenant("B")
    async with raw_session() as db:
        await db.execute(text("insert into projects(tenant_id,name) values (:a,'PA'),(:b,'PB')"), {"a": a, "b": b})
    async with raw_session() as db:
        await db.execute(text("set local role diala_app"))
        await db.execute(text("select set_config('app.tenant_id', :t, true)"), {"t": str(a)})
        names = (await db.execute(text("select name from projects"))).scalars().all()
        tenants = (await db.execute(text("select id from tenants"))).scalars().all()
        tags_b = (await db.execute(text("select count(*) from tags where tenant_id=:b"), {"b": b})).scalar()
    assert names == ["PA"] and tenants == [a] and tags_b == 0
    # cross-tenant write blocked
    with pytest.raises(Exception) as e:
        async with raw_session() as db:
            await db.execute(text("set local role diala_app"))
            await db.execute(text("select set_config('app.tenant_id', :t, true)"), {"t": str(a)})
            await db.execute(text("insert into projects(tenant_id,name) values (:b,'x')"), {"b": b})
    assert "row-level security" in str(e.value)
    # update of another tenant's row silently affects nothing
    async with raw_session() as db:
        await db.execute(text("set local role diala_app"))
        await db.execute(text("select set_config('app.tenant_id', :t, true)"), {"t": str(a)})
        res = await db.execute(text("update projects set name='pwn' where tenant_id=:b"), {"b": b})
        assert res.rowcount == 0


async def test_tenant_session_isolation_orm():
    from sqlalchemy import select
    from app.models_leads import Tag
    a = await make_tenant("A")
    b = await make_tenant("B")
    async with tenant_session(a) as db:
        rows = (await db.execute(select(Tag.tenant_id).distinct())).scalars().all()
    assert rows == [a]
    async with tenant_session(b) as db:
        # even an explicit filter on tenant A returns nothing
        n = len((await db.execute(select(Tag).where(Tag.tenant_id == a))).scalars().all())
    assert n == 0


async def test_audit_log_append_only():
    a = await make_tenant("A")
    async with raw_session() as db:
        await db.execute(text("insert into audit_log(id, tenant_id, action) values (gen_random_uuid(), :a, 'x')"),
                         {"a": a})
    with pytest.raises(Exception) as e:
        async with raw_session() as db:
            await db.execute(text("set local role diala_admin"))
            await db.execute(text("delete from audit_log"))
    assert "permission denied" in str(e.value)
    with pytest.raises(Exception):
        async with raw_session() as db:
            await db.execute(text("set local role diala_app"))
            await db.execute(text("select set_config('app.tenant_id', :t, true)"), {"t": str(a)})
            await db.execute(text("update audit_log set action='y'"))


async def test_system_tags_seeded_per_tenant():
    a = await make_tenant("A")
    async with raw_session() as db:
        cats = dict((await db.execute(text(
            "select category, count(*) from tags where tenant_id=:a and system group by category"), {"a": a})).all())
        st = (await db.execute(text("select count(*) from lead_statuses where tenant_id=:a"), {"a": a})).scalar()
    assert cats["call_result"] == 10 and cats["lost_reason"] == 6 and cats["source"] == 11 and st == 9


async def test_reference_seeds_and_cli():
    from app.cli.seed_reference_data import seed
    out = await seed()
    assert out["plans"] == 2
    async with raw_session() as db:
        models = dict((await db.execute(text("select purpose, model from ai_model_config"))).all())
    assert models["call_analysis"] == "gemini-3.1-flash-lite"
    assert models["call_analysis_deep"] == "gemini-3.6-flash" and models["coaching"] == "gemini-3.6-flash"


async def test_create_super_admin_cli():
    from app.cli.create_super_admin import create
    import os
    created, temp = await create(os.environ["SUPER_ADMIN_EMAIL"], "Root", os.environ["SUPER_ADMIN_INITIAL_PASSWORD"],
                                 None)
    assert created and temp is None
    again, _ = await create(os.environ["SUPER_ADMIN_EMAIL"], "Root", "x", None)
    assert again is False
    created2, temp2 = await create(f"ops-{uuid.uuid4().hex[:6]}@menntun.in", "Ops", None, None)
    assert created2 and temp2 and len(temp2) >= 12
    async with raw_session() as db:
        row = (await db.execute(text("select must_change_password, tenant_id from users where email=:e"),
                                {"e": os.environ["SUPER_ADMIN_EMAIL"].lower()})).one()
    assert row == (True, None)


async def test_whatsapp_tables_exist_but_unused():
    async with raw_session() as db:
        tabs = set((await db.execute(text("select tablename from pg_tables where schemaname='public'"))).scalars())
    for t in ("whatsapp_accounts", "whatsapp_numbers", "whatsapp_templates", "whatsapp_messages",
              "whatsapp_conversations_window", "whatsapp_calls", "wa_call_permissions", "wa_call_rate_card",
              "wa_usage_ledger", "wa_rate_card"):
        assert t in tabs
