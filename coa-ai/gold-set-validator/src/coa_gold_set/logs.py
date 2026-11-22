# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Keep the serve and ontology-engine logs out of the reports on stdout."""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import TextIO


def configure(log_file: Path | None = None, *, verbose: bool = False) -> None:
    """Send structlog and stdlib logging to ``log_file`` (or stderr), never stdout."""
    import structlog

    stream: TextIO = log_file.open("a", encoding="utf-8") if log_file else sys.stderr
    level = logging.INFO if verbose or log_file else logging.WARNING
    logging.basicConfig(stream=stream, level=level, force=True)
    structlog.configure(
        logger_factory=structlog.PrintLoggerFactory(file=stream),
        wrapper_class=structlog.make_filtering_bound_logger(level),
        cache_logger_on_first_use=False,
    )
