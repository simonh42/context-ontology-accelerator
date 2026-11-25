# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Where the generated SQL runs: the target database, read-only.

The checker runs the SQL COA's Tier-2 writer generates against the real data,
so an update is judged on real results. Use a read-only login: the SQL firewall
already refuses anything but a single read, and the database login is the
second line of defence.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import boto3
import yaml
from coa_serve.clients.base import QueryResult
from pydantic import BaseModel, ConfigDict, Field


class RdsDataTarget(BaseModel):
    """An Aurora database reached through the RDS Data API (no network path needed)."""

    model_config = ConfigDict(extra="forbid")

    type: str = Field(pattern="^rds-data$")
    cluster_arn: str
    secret_arn: str
    database: str
    region: str = "us-east-1"


class PlatformTarget(BaseModel):
    """Inside a COA deployment: COA's own executor and sources registry.

    The SQL runs exactly as Tier 2 runs it (direct JDBC for a single database
    source, Athena otherwise), routed by the ``data_source_id`` the R2RML names.
    Table names come from the environment the deployment sets on the task
    (``DATA_SOURCES_TABLE``, ``NAMESPACES_TABLE``, the Athena settings).
    """

    model_config = ConfigDict(extra="forbid")

    type: str = Field(pattern="^platform$")
    namespace: str
    region: str = "us-east-1"


class Target(BaseModel):
    """The database the gold set is answered from (``target.yaml``)."""

    model_config = ConfigDict(extra="forbid")

    dialect: str = "postgresql"
    executor: RdsDataTarget | PlatformTarget

    @property
    def region(self) -> str:
        """The region of the executor."""
        return self.executor.region

    @property
    def namespace(self) -> str | None:
        """The real namespace, when the executor resolves sources by namespace."""
        return self.executor.namespace if isinstance(self.executor, PlatformTarget) else None


def build_executor(target: Target) -> Any:
    """The serve ``QueryExecutor`` for a target."""
    if isinstance(target.executor, PlatformTarget):
        return PlatformExecutor(target)
    return RdsDataExecutor(target)


class PlatformExecutor:
    """COA's composite executor (JDBC / Athena / Redshift routing), as the serve layer builds it."""

    def __init__(self, target: Target) -> None:
        """Build the sources registry and the composite executor from the task environment."""
        import os

        from coa_serve.clients.athena import AthenaQueryExecutor
        from coa_serve.clients.composite_executor import CompositeQueryExecutor
        from coa_serve.clients.source_db import SourceDBQueryExecutor
        from coa_serve.clients.sources_registry import SourcesRegistry
        from coa_serve.tier2.cedar_authorizer import RealCedarAuthorizer
        from coa_serve.tier2.sql_firewall import SQLFirewall

        region = target.region
        table = os.environ["DATA_SOURCES_TABLE"]
        self.sources_registry = SourcesRegistry(
            table_name=table, namespaces_table=os.environ.get("NAMESPACES_TABLE", ""), region=region
        )
        self._inner = CompositeQueryExecutor(
            athena_executor=AthenaQueryExecutor(region=region, sources_registry=self.sources_registry),
            source_db_executor=SourceDBQueryExecutor(
                data_sources_table=table, region=region, sources_registry=self.sources_registry
            ),
            firewall=SQLFirewall(cedar_authorizer=RealCedarAuthorizer(allow_without_roles=True)),
            sources_registry=self.sources_registry,
        )

    def __getattr__(self, name: str) -> Any:
        """Delegate ``execute``, ``resolve_target_dialect`` and the rest to the composite executor."""
        return getattr(self._inner, name)


def load_target(path: str | Path) -> Target:
    """Parse ``target.yaml``."""
    return Target.model_validate(yaml.safe_load(Path(path).read_text(encoding="utf-8")))


class RdsDataExecutor:
    """A serve ``QueryExecutor`` that runs SQL through the RDS Data API."""

    def __init__(self, target: Target, session: boto3.Session | None = None) -> None:
        """Bind the target and an ``rds-data`` client (from ``session``, else the default chain)."""
        self._target = target
        self._client = (session or boto3.Session()).client("rds-data", region_name=target.executor.region)

    async def resolve_target_dialect(self, namespace: str, data_source_id: str = "") -> str:
        """The dialect the SQL writer should write."""
        return self._target.dialect

    async def execute(
        self,
        sql: str,
        *,
        namespace: str,
        data_source_id: str,
        params: dict[str, Any] | None = None,
        max_rows: int = 1000,
        timeout_seconds: int = 10,
    ) -> QueryResult:
        """Run one statement and return its rows."""
        start = time.perf_counter()
        response = await asyncio.to_thread(self._run, sql)
        records = json.loads(response.get("formattedRecords") or "[]")
        columns = [c.get("label") or c.get("name", "") for c in response.get("columnMetadata", [])]
        if not columns and records:
            columns = list(records[0].keys())
        rows = [{c: r.get(c) for c in columns} for r in records]
        truncated = len(rows) > max_rows
        rows = rows[:max_rows]
        return QueryResult(
            rows=rows,
            columns=columns,
            row_count=len(rows),
            truncated=truncated,
            duration_ms=int((time.perf_counter() - start) * 1000),
            engine="jdbc",
        )

    def _run(self, sql: str) -> dict[str, Any]:
        t = self._target.executor
        assert isinstance(t, RdsDataTarget)  # noqa: S101 — build_executor routes only rds-data here
        for attempt in range(40):
            try:
                return self._client.execute_statement(
                    resourceArn=t.cluster_arn,
                    secretArn=t.secret_arn,
                    database=t.database,
                    sql=sql,
                    includeResultMetadata=True,
                    formatRecordsAs="JSON",
                )
            except self._client.exceptions.DatabaseResumingException:
                # Serverless v2 resuming from auto-pause takes ~15 s.
                time.sleep(5 if attempt < 39 else 0)
        raise RuntimeError("database did not resume from auto-pause")

    async def health_check(self) -> dict[str, Any]:
        """Run ``SELECT 1``."""
        try:
            await asyncio.to_thread(self._run, "SELECT 1")
            return {"status": "healthy"}
        except Exception as e:  # noqa: BLE001
            return {"status": "unhealthy", "error": type(e).__name__}
