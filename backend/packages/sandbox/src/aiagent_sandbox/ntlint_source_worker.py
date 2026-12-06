"""Opt-in development Git source worker; run only inside an isolated Cell.

This process serves one operator-bound tenant/repository/branch over a private
Unix socket. It is not a production deployment or a host command interface.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from aiagent_core import config
from aiagent_core.logging import register_secret, setup
from aiagent_development.git_commit_worker import IsolatedGitCommitWorker

from .git_operation_journal import GitOperationJournal
from .git_worker_rpc import GitWorkerAuthority, GitWorkerService, build_git_worker_server


def _key(name: str) -> bytes:
    secret = config.secret(name)
    assert secret is not None
    try:
        value = bytes.fromhex(secret.reveal())
    except ValueError as exc:
        raise config.ConfigError(f"invalid {name}") from exc
    if len(value) < 32:
        raise config.ConfigError(f"invalid {name}")
    register_secret(secret.reveal())
    return value


async def serve_configured_worker() -> None:
    if config.profile() != "development" or os.environ.get("AIAGENT_NTLINT_ISOLATED_WORKER") != "1":
        raise config.ConfigError("ntlint source worker requires an explicitly isolated development Cell")
    repo = Path(config.env("AIAGENT_NTLINT_GIT_REPOSITORY"))
    git = Path(config.env("AIAGENT_NTLINT_GIT_EXECUTABLE"))
    journal_path = Path(config.env("AIAGENT_NTLINT_GIT_JOURNAL"))
    branch = config.env("AIAGENT_NTLINT_GIT_BRANCH")
    endpoint = config.env("AIAGENT_NTLINT_GIT_WORKER_ENDPOINT")
    gateway_uid = config.env_int("AIAGENT_NTLINT_GATEWAY_UID", 0)
    rpc_key = _key("AIAGENT_NTLINT_GIT_RPC_KEY")
    grant_key = _key("AIAGENT_NTLINT_GIT_GRANT_KEY")
    transfer_key = _key("AIAGENT_NTLINT_GIT_TRANSFER_KEY")
    result_key = _key("AIAGENT_NTLINT_GIT_RESULT_KEY")
    journal_key = _key("AIAGENT_NTLINT_GIT_JOURNAL_KEY")
    if len({rpc_key, grant_key, transfer_key, result_key, journal_key}) != 5:
        raise config.ConfigError("ntlint source worker keys must be distinct")
    journal = GitOperationJournal(journal_path, journal_key)
    try:
        worker = GitWorkerService(
            IsolatedGitCommitWorker(repo, git, branch),
            journal,
            tenant=config.env("AIAGENT_NTLINT_GIT_TENANT"),
            binding=config.env("AIAGENT_NTLINT_GIT_BINDING"),
            branch=branch,
            grant_key=grant_key,
            transfer_key=transfer_key,
            result_key=result_key,
            worker_id=config.env("AIAGENT_NTLINT_GIT_WORKER_ID"),
            authority=GitWorkerAuthority(5),
        )
        server = build_git_worker_server(
            endpoint, rpc_key, worker, allowed_uid=gateway_uid, enable_source_projection=True
        )
        await server.start()
        try:
            await asyncio.Event().wait()
        finally:
            await server.close()
    finally:
        journal.close()


def main() -> None:
    setup("ntlint_source_worker")
    asyncio.run(serve_configured_worker())


if __name__ == "__main__":
    main()
