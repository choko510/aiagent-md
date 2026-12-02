from __future__ import annotations

import hashlib
import io
import json
import zipfile
from collections.abc import Mapping
from typing import Any

import pytest
from aiagent_domain.canonical import sha256_bytes
from aiagent_skills.contracts import SourceKind
from aiagent_skills.errors import ArchiveRejected, ManifestInvalid, OwnerNotVerifiable, SourceUnavailable
from aiagent_skills.sources import GitHubResolver, parse_pinned_github_locator, resolve_clawhub_source


def _zip_bytes(prefix: str = "") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            f"{prefix}SKILL.md",
            "---\nname: ch-demo\ndescription: ClawHub fixture skill.\nversion: 1.2.3\n"
            "allowed-tools: tool:web.search\n---\n\n# Demo\n\nBody.\n",
        )
    return buf.getvalue()


class _FakeEgress:
    def __init__(self, json_routes: dict[str, Any], byte_routes: dict[str, bytes]) -> None:
        self.json_routes = json_routes
        self.byte_routes = byte_routes
        self.calls: list[str] = []

    def fetch_json(self, url: str, *, max_bytes: int) -> Mapping[str, object]:
        self.calls.append(url)
        if url not in self.json_routes:
            raise SourceUnavailable(f"missing json fixture: {url}")
        raw = json.dumps(self.json_routes[url]).encode()
        if len(raw) > max_bytes:
            raise SourceUnavailable("exceeded max_bytes")
        return self.json_routes[url]

    def fetch_bytes(self, url: str, *, max_bytes: int) -> bytes:
        self.calls.append(url)
        if url not in self.byte_routes:
            raise SourceUnavailable(f"missing byte fixture: {url}")
        raw = self.byte_routes[url]
        if len(raw) > max_bytes:
            raise SourceUnavailable("exceeded max_bytes")
        return raw


def test_parse_pinned_github_locator_requires_40hex_sha() -> None:
    with pytest.raises(ManifestInvalid):
        parse_pinned_github_locator("owner/repo@main#skills/demo")
    with pytest.raises(ManifestInvalid):
        parse_pinned_github_locator("owner/repo@v1.0.0")
    with pytest.raises(ManifestInvalid):
        parse_pinned_github_locator("owner/repo@0123456789abcdef0123456789abcdef01234567#../escape")

    parsed = parse_pinned_github_locator("octo/skills@0123456789abcdef0123456789abcdef01234567#packs/alpha")
    assert parsed.owner == "octo"
    assert parsed.repo == "skills"
    assert parsed.ref == "0123456789abcdef0123456789abcdef01234567"
    assert parsed.subdir == "packs/alpha"


def test_resolve_clawhub_zip_with_owner_and_digest_verification() -> None:
    archive = _zip_bytes()
    digest = sha256_bytes(archive)
    detail_url = "https://clawhub.ai/api/v1/skills/demo-skill?ownerHandle=alice"
    dl_url = "https://clawhub.ai/api/v1/download?slug=demo-skill&version=1.2.3&ownerHandle=alice"
    detail_payload: dict[str, Any] = {
        "skill": {"slug": "demo-skill", "displayName": "Demo Skill"},
        "owner": {"handle": "alice", "id": "pub-alice-1"},
        "latestVersion": {"version": "1.2.3", "sha256": digest},
        "moderation": {"isMalwareBlocked": False},
    }
    egress = _FakeEgress(
        {detail_url: detail_payload},
        {dl_url: archive},
    )
    resolved = resolve_clawhub_source(
        owner_handle="alice",
        slug="demo-skill",
        version="1.2.3",
        expected_publisher_id="pub-alice-1",
        egress=egress,
    )
    assert resolved.source.kind is SourceKind.CLAWHUB
    assert resolved.source.publisher_handle == "alice"
    assert resolved.source.publisher_id == "pub-alice-1"
    assert hashlib.sha256(resolved.archive).hexdigest() == digest


def test_resolve_clawhub_public_github_handoff_resolves_pinned_repo() -> None:
    sha = "0123456789abcdef0123456789abcdef01234567"
    archive = _zip_bytes("skills-repo-0123/packs/demo/")
    detail_url = "https://clawhub.ai/api/v1/skills/handoff-skill?ownerHandle=alice-org"
    dl_url = "https://clawhub.ai/api/v1/download?slug=handoff-skill&version=1.2.3&ownerHandle=alice-org"
    gh_repo_url = "https://api.github.com/repos/alice-org/skills-repo"
    gh_commit_url = f"https://api.github.com/repos/alice-org/skills-repo/commits/{sha}"
    gh_zip_url = f"https://api.github.com/repos/alice-org/skills-repo/zipball/{sha}"
    detail_payload: dict[str, Any] = {
        "skill": {"slug": "handoff-skill"},
        "owner": {"handle": "alice-org", "id": "pub-org-2"},
        "latestVersion": {"version": "1.2.3"},
    }
    handoff_payload = {
        "kind": "public-github",
        "owner": "alice-org",
        "repo": "skills-repo",
        "commit": sha,
        "subpath": "packs/demo",
    }
    egress = _FakeEgress(
        {
            detail_url: detail_payload,
            gh_repo_url: {"owner": {"id": 999, "login": "alice-org"}},
            gh_commit_url: {"sha": sha},
        },
        {
            dl_url: json.dumps(handoff_payload).encode(),
            gh_zip_url: archive,
        },
    )
    resolved = resolve_clawhub_source(
        owner_handle="alice-org",
        slug="handoff-skill",
        version="1.2.3",
        expected_publisher_id="pub-org-2",
        egress=egress,
    )
    assert resolved.source.kind is SourceKind.CLAWHUB
    assert resolved.source.commit_sha == sha
    assert resolved.source.publisher_handle == "alice-org"
    assert resolved.source.subdir == "packs/demo"


def test_resolve_clawhub_rejects_owner_mismatch_malware_and_tampered_digest() -> None:
    archive = _zip_bytes()
    detail_url = "https://clawhub.ai/api/v1/skills/bad-skill?ownerHandle=alice"
    dl_url = "https://clawhub.ai/api/v1/download?slug=bad-skill&version=1.0.0&ownerHandle=alice"

    egress_owner = _FakeEgress(
        {
            detail_url: {
                "skill": {"slug": "bad-skill"},
                "owner": {"handle": "mallory", "id": "pub-2"},
                "latestVersion": {"version": "1.0.0", "sha256": sha256_bytes(archive)},
            }
        },
        {},
    )
    with pytest.raises(OwnerNotVerifiable):
        resolve_clawhub_source(owner_handle="alice", slug="bad-skill", version="1.0.0", egress=egress_owner)

    egress_malware = _FakeEgress(
        {
            detail_url: {
                "skill": {"slug": "bad-skill"},
                "owner": {"handle": "alice", "id": "pub-1"},
                "moderation": {"isMalwareBlocked": True},
                "latestVersion": {"version": "1.0.0", "sha256": sha256_bytes(archive)},
            }
        },
        {},
    )
    with pytest.raises(ArchiveRejected):
        resolve_clawhub_source(owner_handle="alice", slug="bad-skill", version="1.0.0", egress=egress_malware)

    egress_digest = _FakeEgress(
        {
            detail_url: {
                "skill": {"slug": "bad-skill"},
                "owner": {"handle": "alice", "id": "pub-1"},
                "latestVersion": {"version": "1.0.0", "sha256": "0" * 64},
            }
        },
        {dl_url: archive},
    )
    with pytest.raises(ArchiveRejected):
        resolve_clawhub_source(owner_handle="alice", slug="bad-skill", version="1.0.0", egress=egress_digest)


def test_github_resolver_resolves_pinned_commit_subpath() -> None:
    sha = "0123456789abcdef0123456789abcdef01234567"
    loc = parse_pinned_github_locator(f"octo/tools@{sha}#skills/helper")
    archive = _zip_bytes("tools-0123/skills/helper/")
    egress = _FakeEgress(
        {
            "https://api.github.com/repos/octo/tools": {"owner": {"id": 42, "login": "octo"}},
            f"https://api.github.com/repos/octo/tools/commits/{sha}": {"sha": sha},
        },
        {
            f"https://api.github.com/repos/octo/tools/zipball/{sha}": archive,
        },
    )
    resolved = GitHubResolver(egress).resolve(
        loc, expected_publisher_id=None, expected_publisher_handle="octo", max_archive_bytes=1024 * 1024
    )
    assert resolved.source.kind is SourceKind.GITHUB
    assert resolved.source.commit_sha == sha
    assert resolved.source.subdir == "skills/helper"
