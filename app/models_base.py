from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, Enum as SAEnum, ForeignKey, MetaData, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, declared_attr, mapped_column

NAMING = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)
    type_annotation_map = {dict[str, Any]: JSONB, list[Any]: JSONB}


def pg_enum(cls: type[enum.Enum], name: str | None = None) -> SAEnum:
    return SAEnum(cls, name=name or cls.__name__.lower(), values_callable=lambda e: [m.value for m in e],
                  native_enum=True, validate_strings=True)


class IdMixin:
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4,
                                          server_default=text("gen_random_uuid()"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(),
                                                 onupdate=func.now(), nullable=False)


class TenantMixin(IdMixin):
    """Tenant-owned table: RLS policy is created for every subclass."""
    __rls__ = True

    @declared_attr
    def tenant_id(cls) -> Mapped[uuid.UUID]:  # noqa: N805
        return mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"),
                             nullable=False, index=True)


def fk(target: str, *, nullable: bool = True, ondelete: str | None = "SET NULL", index: bool = True,
       use_alter: bool = False) -> Any:
    return mapped_column(UUID(as_uuid=True), ForeignKey(target, ondelete=ondelete, use_alter=use_alter),
                         nullable=nullable, index=index)


def tstz(nullable: bool = True, index: bool = False) -> Any:
    return mapped_column(DateTime(timezone=True), nullable=nullable, index=index)


def jsonb(default: Any = None, nullable: bool = False) -> Any:
    if default is None:
        default = dict
    sd = "'[]'::jsonb" if default is list else "'{}'::jsonb"
    return mapped_column(JSONB, default=default, server_default=text(sd), nullable=nullable)
