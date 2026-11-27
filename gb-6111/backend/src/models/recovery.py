from sqlalchemy import JSON, BigInteger, Column, ForeignKey, Integer, String, Table

from .base import metadata


recovery_sessions = Table(
    "recovery_sessions",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("code", String(64), unique=True, nullable=False, index=True),
    Column("case_id", ForeignKey("cases.id"), nullable=True, index=True),
    Column("run_id", Integer, nullable=True, index=True),
    Column("title", String(160), nullable=False),
    Column("status", String(24), nullable=False, index=True, default="incomplete"),
    Column("parameter", Integer, nullable=False, default=20),
    Column("manifest", JSON(none_as_null=True), nullable=True),
    Column("state", JSON(none_as_null=True), nullable=True),
    Column("source", JSON(none_as_null=True), nullable=True),
    Column("demo", JSON(none_as_null=True), nullable=True),
    Column("result", JSON(none_as_null=True), nullable=True),
    Column("digest", String(64), nullable=True),
    Column("actor", String(48), nullable=False),
    Column("created_at", BigInteger, nullable=False),
    Column("updated_at", BigInteger, nullable=False),
    Column("restored_at", BigInteger, nullable=True),
)
