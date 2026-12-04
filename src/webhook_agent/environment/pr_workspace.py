"""PR Head Workspace Context Manager.

Downloads the repository tarball for a PR head SHA, safely extracts it into an
ephemeral sandboxed environment, and cleans up on exit.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import tarfile
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import IO, Any

import httpx

from webhook_agent.constants import ENABLE_PR_WORKSPACE
from webhook_agent.environment.base import BaseEnvironment
from webhook_agent.environment.context import ephemeral_environment

logger = logging.getLogger("webhook_agent.environment.pr_workspace")

MAX_DOWNLOAD_BYTES = 100 * 1024 * 1024  # 100 MB
MAX_FILES = 20_000
MAX_EXTRACTED_BYTES = 200 * 1024 * 1024  # 200 MB


def _fetch_archive_url(gh: Any, repo_full_name: str, head_sha: str) -> str:
    """Fetch the GitHub tarball archive URL synchronously (intended for asyncio.to_thread)."""
    repo = gh.get_repo(repo_full_name)
    return str(repo.get_archive_link("tarball", ref=head_sha) or "")


def _extract_tar_archive(temp_archive: IO[bytes], dest_root: Path) -> tuple[int, int]:
    """Validate and extract a downloaded tarball into ``dest_root`` synchronously."""
    file_count = 0
    extracted_bytes = 0
    with tarfile.open(fileobj=temp_archive, mode="r:*") as tar:
        members: list[tarfile.TarInfo] = []
        for m in tar.getmembers():
            if m.issym() or m.islnk():
                continue
            parts = Path(m.name).parts
            if len(parts) <= 1 or ".." in parts or Path(m.name).is_absolute():
                continue
            m.name = str(Path(*parts[1:]))
            if m.isfile():
                file_count += 1
                extracted_bytes += m.size
            members.append(m)
            if len(members) > MAX_FILES:
                raise ValueError(
                    f"Archive exceeded max file count limit of {MAX_FILES} (found {len(members)} members)"
                )
            if extracted_bytes > MAX_EXTRACTED_BYTES:
                raise ValueError(
                    f"Archive exceeded max extracted size limit of 200 MB (total {extracted_bytes} bytes)"
                )

        tar.extractall(path=dest_root, members=members, filter="data")
    return file_count, extracted_bytes


@contextlib.asynccontextmanager
async def pr_workspace(
    gh: Any,
    repo_full_name: str,
    head_sha: str,
) -> AsyncIterator[BaseEnvironment | None]:
    """Download PR head tarball, extract into ephemeral sandbox, and yield environment.

    Safeguards:
    - Env kill switch ENABLE_PR_WORKSPACE (default 1). If 0, yields None without error.
    - Caps archive download stream at 100 MB.
    - Strips the single top-level directory from the archive.
    - Drops/rejects symlink and hardlink members.
    - Caps extracted contents at 20,000 files and 200 MB.
    - Uses tarfile filter="data".
    - Never raises on setup/download failure; logs warning and yields None.
    - Cleans up ephemeral files upon exit.
    """
    logger.debug(
        "🔍 [pr_workspace] Entry: repo=%s, head_sha=%s, gh is None=%s",
        repo_full_name,
        head_sha[:7] if head_sha else "N/A",
        gh is None,
    )
    enable_val = os.environ.get("ENABLE_PR_WORKSPACE", ENABLE_PR_WORKSPACE)
    enable = str(enable_val).strip().lower()
    if enable in ("0", "false", "no", "off"):
        logger.info("PR workspace disabled via ENABLE_PR_WORKSPACE=0")
        yield None
        return

    if not gh or not repo_full_name or not head_sha:
        logger.info("Skipping PR workspace setup: missing head SHA or PR context")
        yield None
        return

    logger.info("Beginning PR workspace download and setup for %s@%s", repo_full_name, head_sha)
    logger.debug(
        "🔍 [pr_workspace] ENABLE_PR_WORKSPACE=%s, proceeding with download",
        enable,
    )

    archive_url = ""
    try:
        archive_url = await asyncio.to_thread(_fetch_archive_url, gh, repo_full_name, head_sha)
    except Exception as link_err:
        logger.warning(
            "Could not obtain archive download link for %s@%s: %s",
            repo_full_name,
            head_sha,
            link_err,
        )

    if not archive_url:
        yield None
        return

    short_sha = head_sha[:7] if head_sha else "ephemeral"
    sandbox_prefix = f"hannibal-sandbox-{short_sha}-"
    logger.debug(
        "🔍 [pr_workspace] Creating ephemeral environment with prefix: %s",
        sandbox_prefix,
    )
    async with ephemeral_environment(prefix=sandbox_prefix) as env:
        logger.debug(
            "🔍 [pr_workspace] Ephemeral environment created at: %s",
            env.root,
        )
        extraction_ok = False
        file_count = 0
        extracted_bytes = 0

        with tempfile.TemporaryFile(mode="w+b") as temp_archive:
            archive_ready = False
            try:
                downloaded = 0
                async with httpx.AsyncClient(follow_redirects=True, timeout=60.0) as client:
                    async with client.stream("GET", archive_url) as response:
                        if response.status_code != 200:
                            logger.warning(
                                "Archive download failed with HTTP %d for %s@%s",
                                response.status_code,
                                repo_full_name,
                                head_sha,
                            )
                        else:
                            async for chunk in response.aiter_bytes():
                                downloaded += len(chunk)
                                if downloaded > MAX_DOWNLOAD_BYTES:
                                    logger.warning(
                                        "Archive for %s@%s exceeded 100 MB download cap (downloaded %d bytes); aborting workspace setup",
                                        repo_full_name,
                                        head_sha,
                                        downloaded,
                                    )
                                    break
                                temp_archive.write(chunk)
                            else:
                                temp_archive.seek(0)
                                archive_ready = True
                                logger.debug(
                                    "🔍 [pr_workspace] Archive downloaded successfully: %d bytes",
                                    downloaded,
                                )
            except Exception as fetch_err:
                logger.warning(
                    "PR workspace download failed for %s@%s: %s",
                    repo_full_name,
                    head_sha,
                    fetch_err,
                )

            if archive_ready:
                try:
                    file_count, extracted_bytes = await asyncio.to_thread(
                        _extract_tar_archive, temp_archive, env.root
                    )
                    extraction_ok = True
                    logger.debug(
                        "🔍 [pr_workspace] Extraction successful: %d files, %d bytes",
                        file_count,
                        extracted_bytes,
                    )
                except Exception as extract_err:
                    logger.warning(
                        "PR workspace extraction failed for %s@%s: %s",
                        repo_full_name,
                        head_sha,
                        extract_err,
                    )

        # temp_archive is closed here before yielding so the tarball is not held on disk during LLM review.
        if extraction_ok:
            logger.info(
                "PR workspace extracted successfully for %s@%s: %d files, %d bytes at %s",
                repo_full_name,
                head_sha,
                file_count,
                extracted_bytes,
                env.root,
            )
            try:
                yield env
            finally:
                logger.info(
                    "Cleaning up PR workspace for %s@%s at %s",
                    repo_full_name,
                    head_sha,
                    env.root,
                )
        else:
            yield None
