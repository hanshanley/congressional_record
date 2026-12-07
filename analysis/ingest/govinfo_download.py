"""Download recovery for scheduled updates, separate from audited ingest policy."""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import List

from analysis.ingest import govinfo_bulk

LOG = logging.getLogger(__name__)
_RETRY_DELAYS = (15, 30, 60)


def run_bulk_with_retries(
    pkg_list: List[str],
    bulk_dir: Path,
    out_dir: Path,
    workers: int = 12,
) -> int:
    """Retry failed downloads, but never suppress missing turns or parse errors.

    Curl's own retries do not cover every GovInfo edge response: an HTTP 200
    error page, for example, exits successfully but fails ZIP validation. The
    audited ingester records these as download failures and publishes nothing.
    Retry its atomic batch rather than changing the historical ingest policy.
    """
    for attempt in range(len(_RETRY_DELAYS) + 1):
        try:
            return govinfo_bulk.run_bulk(pkg_list, bulk_dir, out_dir, workers=workers)
        except RuntimeError as exc:
            if attempt == len(_RETRY_DELAYS):
                raise
            try:
                report = json.loads(
                    (out_dir / "coverage" / "govinfo_bulk_latest.json").read_text()
                )
            except (OSError, ValueError):
                raise exc
            failures = report.get("failed_or_empty_packages", [])
            if (
                report.get("published") or not failures
                or report.get("successful_packages", 0) + len(failures)
                != report.get("requested_packages")
                or any(result["status"] != "download_failed" for result in failures)
            ):
                raise
            delay = _RETRY_DELAYS[attempt]
            LOG.warning(
                "GovInfo downloads failed for %s; retrying batch in %s seconds "
                "(attempt %d/%d): %s",
                ", ".join(result["package_id"] for result in failures),
                delay, attempt + 2, len(_RETRY_DELAYS) + 1, exc,
            )
            time.sleep(delay)
