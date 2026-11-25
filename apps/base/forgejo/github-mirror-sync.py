#!/usr/bin/env python3
"""Create missing GitHub pull mirrors in Forgejo. Never logs secrets."""
from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

GITHUB_API = "https://api.github.com"
SECRET_RE = re.compile(
    r"(ghp_[A-Za-z0-9]+|github_pat_[A-Za-z0-9_]+|gho_[A-Za-z0-9]+|"
    r"ghu_[A-Za-z0-9]+|Bearer\s+\S+|token[=:\s]\S+)",
    re.I,
)


def redact(value: object) -> str:
    return SECRET_RE.sub("<REDACTED>", str(value) if value is not None else "")


def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"missing environment variable {name}")
    return value


def request(method: str, url: str, headers: dict, body: dict | None = None, timeout: int = 120):
    data = None
    req_headers = dict(headers)
    if body is not None:
        data = json.dumps(body).encode()
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            parsed = json.loads(raw.decode()) if raw else None
            return resp.status, parsed, dict(resp.headers)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode(errors="replace")
        try:
            parsed = json.loads(raw) if raw else None
        except Exception:
            parsed = {"raw": redact(raw[:500])}
        return exc.code, parsed, dict(exc.headers or {})
    except urllib.error.URLError as exc:
        return 0, {"error": redact(getattr(exc, "reason", exc))}, {}


def github_headers(token: str) -> dict:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "forgejo-github-mirror",
    }


def forgejo_headers(token: str) -> dict:
    return {
        "Authorization": f"token {token}",
        "Accept": "application/json",
        "User-Agent": "forgejo-github-mirror",
    }


def list_github_owner_repos(token: str, owner: str) -> list[dict]:
    repos: list[dict] = []
    page = 1
    while page <= 50:
        query = urllib.parse.urlencode(
            {
                "affiliation": "owner",
                "visibility": "all",
                "per_page": 100,
                "page": page,
                "sort": "full_name",
            }
        )
        status, data, headers = request(
            "GET",
            f"{GITHUB_API}/user/repos?{query}",
            github_headers(token),
            timeout=60,
        )
        if status != 200 or not isinstance(data, list):
            raise SystemExit(f"GitHub list repos failed status={status} body={redact(data)[:300]}")
        # Keep only this owner's repos (affiliation=owner should already do that).
        repos.extend(r for r in data if (r.get("owner") or {}).get("login") == owner)
        if len(data) < 100:
            break
        link = headers.get("Link") or headers.get("link") or ""
        if f'page={page + 1}' not in link and 'rel="next"' not in link:
            if len(data) < 100:
                break
        page += 1
    return repos


def list_forgejo_repos(base: str, token: str, owner: str) -> set[str]:
    names: set[str] = set()
    page = 1
    while page <= 50:
        status, data, _ = request(
            "GET",
            f"{base}/api/v1/user/repos?limit=50&page={page}",
            forgejo_headers(token),
            timeout=60,
        )
        if status != 200 or not isinstance(data, list):
            raise SystemExit(f"Forgejo list repos failed status={status} body={redact(data)[:300]}")
        for repo in data:
            if (repo.get("owner") or {}).get("login") == owner or repo.get("full_name", "").startswith(f"{owner}/"):
                if repo.get("name"):
                    names.add(repo["name"])
        if len(data) < 50:
            break
        page += 1
    return names


def migrate_repo(base: str, fj_token: str, gh_token: str, owner: str, repo: dict, interval: str) -> tuple[int, object]:
    name = repo["name"]
    body = {
        "clone_addr": repo.get("clone_url") or f"https://github.com/{owner}/{name}.git",
        "repo_name": name,
        "repo_owner": owner,
        "mirror": True,
        "private": bool(repo.get("private")),
        "service": "github",
        "mirror_interval": interval,
        "auth_token": gh_token,
        "auth_username": owner,
        "wiki": False,
        "milestones": False,
        "labels": False,
        "issues": False,
        "pull_requests": False,
        "releases": False,
        "lfs": False,
    }
    return request("POST", f"{base}/api/v1/repos/migrate", forgejo_headers(fj_token), body=body, timeout=180)[:2]


def already_exists(status: int, data: object) -> bool:
    if status in (409,):
        return True
    if status in (400, 422) and isinstance(data, dict):
        text = json.dumps(data).lower()
        return "already exist" in text or "already exists" in text
    return False


def main() -> int:
    github_token = require_env("GITHUB_TOKEN")
    forgejo_token = require_env("FORGEJO_TOKEN")
    forgejo_url = os.environ.get("FORGEJO_URL", "http://forgejo-http:3000").rstrip("/")
    owner = os.environ.get("GITHUB_OWNER", "barinap").strip() or "barinap"
    interval = os.environ.get("MIRROR_INTERVAL", "8h0m0s").strip() or "8h0m0s"

    gh_repos = list_github_owner_repos(github_token, owner)
    forks = [r for r in gh_repos if r.get("fork")]
    archived = [r for r in gh_repos if r.get("archived")]
    private_n = sum(1 for r in gh_repos if r.get("private"))
    print(
        f"github owner={owner} repos={len(gh_repos)} private={private_n} "
        f"forks={len(forks)} archived={len(archived)}"
    )

    fj_names = list_forgejo_repos(forgejo_url, forgejo_token, owner)
    print(f"forgejo owner={owner} repos={len(fj_names)}")

    created: list[str] = []
    skipped_exists: list[str] = []
    skipped_fork: list[str] = []
    failed: list[str] = []

    for repo in sorted(gh_repos, key=lambda r: r.get("name") or ""):
        name = repo.get("name")
        if not name:
            continue
        if repo.get("fork"):
            skipped_fork.append(name)
            print(f"skip fork: {name}")
            continue
        if name in fj_names:
            skipped_exists.append(name)
            continue
        visibility = "private" if repo.get("private") else "public"
        archived_flag = " archived" if repo.get("archived") else ""
        empty_flag = " empty" if repo.get("size") == 0 else ""
        print(f"create mirror: {name} ({visibility}{archived_flag}{empty_flag})")
        status, data = migrate_repo(forgejo_url, forgejo_token, github_token, owner, repo, interval)
        if status in (200, 201):
            created.append(name)
            fj_names.add(name)
            print(f"created: {name} status={status}")
        elif already_exists(status, data):
            skipped_exists.append(name)
            fj_names.add(name)
            print(f"skip exists: {name} status={status}")
        else:
            failed.append(name)
            print(f"ERROR create {name} status={status} body={redact(data)[:300]}")

    print(
        f"summary created={len(created)} skipped_exists={len(skipped_exists)} "
        f"skipped_fork={len(skipped_fork)} failed={len(failed)}"
    )
    if created:
        print("created names: " + ", ".join(created))
    if failed:
        print("failed names: " + ", ".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
