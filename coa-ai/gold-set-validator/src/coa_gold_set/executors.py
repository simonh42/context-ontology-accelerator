# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Where the generated SQL runs: the target database, read-only.

The checker runs the SQL COA's Tier-2 writer generates against the real data,
so a fix is judged on real results. Use a read-only login: the SQL firewall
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


class Target(BaseModel):
    """The database the gold set is answered from (``target.yaml``)."""

    model_config = ConfigDict(extra="forbid")

    dialect: str = "postgresql"
    executor: RdsDataTarget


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
