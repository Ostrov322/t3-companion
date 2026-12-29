"""Read-only GitHub.com REST snapshots. Only normalized state and validators are persisted."""

from __future__ import annotations

import asyncio
import http.client
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from t3_companion.config import GitHubPRConfig
from t3_companion.logging_setup import GLOBAL_REDACTOR

_REPO = r"([a-z0-9][a-z0-9-]{0,38}/[a-z0-9_.-]{1,100})"
_NUMBER = r"([1-9][0-9]{0,9})"
_MAX_BODY = 8 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class PRRef:
    repo: str
    number: int

    @property
    def key(self) -> str:
        return f"{self.repo}#{self.number}"

    @property
    def url(self) -> str:
        return f"https://github.com/{self.repo}/pull/{self.number}"

    @classmethod
    def parse(cls, raw: str) -> PRRef:
        text = raw.strip().lower()
        match = re.fullmatch(_REPO + '#' + _NUMBER, text) or re.fullmatch(
            r"https://github\.com/" + _REPO + '/pull/' + _NUMBER
            + r"(?:/(?:files|commits|checks)?)?(?:[?#][^\s]*)?", text
        )
        if not match or match[1].split('/')[1] in {'.', '..'}:
            raise ValueError('Expected GitHub PR URL or owner/repo#number')
        return cls(match[1], int(match[2]))


@dataclass(frozen=True, slots=True)
class Remark:
    kind: str
    id: int
    author: str
    bot: bool
    body: str
    state: str
    created: str


@dataclass(slots=True)
class PRSnapshot:
    state: str
    sha: str
    conflict: bool | None
    ci: str = 'none'
    failed: list[str] = field(default_factory=list)
    passed: int = 0
    # Per-page ETag + normalized state. Never cache comment bodies, diffs or raw responses.
    pages: dict[str, Any] = field(default_factory=dict)
    remarks: list[Remark] = field(default_factory=list)

    def persistent(self) -> dict[str, Any]:
        return dict(state=self.state, sha=self.sha, conflict=self.conflict, ci=self.ci,
                    failed=self.failed, passed=self.passed, pages=self.pages)


class GitHubPRClientProtocol(Protocol):
    async def fetch(self, ref: PRRef, previous: dict[str, Any]) -> PRSnapshot: ...


class GitHubError(Exception):
    """Safe status only, without response bodies, headers or URLs."""


class RateLimited(GitHubError):
    pass


def _short(value: str, limit: int = 280) -> str:
    # Never turn external comments into chat mentions.
    return ' '.join(GLOBAL_REDACTOR.redact(value).split()).replace('@', '@\u200b')[:limit]


class StdlibGitHubPRClient:
    def __init__(self, config: GitHubPRConfig) -> None:
        self._token = config.get_token()
        self.retry_at = 0.0

    async def fetch(self, ref: PRRef, previous: dict[str, Any]) -> PRSnapshot:
        return await asyncio.to_thread(self._fetch, ref, previous)

    def _request(self, conn: http.client.HTTPSConnection, path: str, etag: str) -> tuple[Any, str, bool]:
        if time.time() < self.retry_at:
            raise RateLimited('rate limit')
        headers = {'User-Agent': 't3-companion', 'Accept': 'application/vnd.github+json',
                   'X-GitHub-Api-Version': '2022-11-28'}
        if self._token:
            headers['Authorization'] = f'Bearer {self._token}'
        if etag:
            headers['If-None-Match'] = etag
        # No redirects or user-provided hosts: never forward credentials off GitHub.
        conn.request('GET', path, headers=headers)
        res = conn.getresponse()
        body = res.read(_MAX_BODY + 1)
        if len(body) > _MAX_BODY:
            raise GitHubError('response too large')
        if res.getheader('X-RateLimit-Remaining') == '0':
            reset = res.getheader('X-RateLimit-Reset', '')
            self.retry_at = max(time.time() + 1, int(reset) + 1 if reset.isdigit() else time.time() + 60)
        if res.status in {403, 429} and (self.retry_at > time.time() or res.status == 429
                                        or res.getheader('Retry-After') or b'rate limit' in body.lower()):
            delay = res.getheader('Retry-After', '')
            self.retry_at = max(self.retry_at, time.time() + (int(delay) if delay.isdigit() else 60))
            raise RateLimited('rate limit')
        if res.status == 304 and etag:
            return None, etag, False
        if res.status != 200:
            raise GitHubError(f'HTTP {res.status}')
        return json.loads(body), res.getheader('ETag', ''), 'rel="next"' in res.getheader('Link', '')

    def _fetch(self, ref: PRRef, previous: dict[str, Any]) -> PRSnapshot:
        conn = http.client.HTTPSConnection('api.github.com', timeout=10)
        try:
            return self._snapshot(conn, ref, previous)
        except (OSError, http.client.HTTPException, ValueError, TypeError, KeyError, AttributeError) as exc:
            raise GitHubError(type(exc).__name__) from exc
        finally:
            conn.close()

    def _snapshot(self, conn: http.client.HTTPSConnection, ref: PRRef, previous: dict[str, Any]) -> PRSnapshot:
        base = f'/repos/{ref.repo}'
        pull = f'{base}/pulls/{ref.number}'
        old = previous.get('pages', {})
        pages: dict[str, Any] = {}
        remarks: list[Remark] = []

        def get(path: str, normalize: Callable[[Any], Any]) -> Any:
            prior = old.get(path, {})
            raw, tag, more = self._request(conn, path, prior.get('etag', ''))
            if raw is None:
                pages[path] = prior
            else:
                pages[path] = dict(etag=tag, more=more, data=normalize(raw))
            return pages[path]['data']

        def collect(path: str, normalize: Callable[[Any], Any]) -> list[Any]:
            result = []
            for page in range(1, 51):
                url = f'{path}?per_page=100&page={page}'
                result.extend(get(url, normalize))
                if not pages[url]['more']:
                    return result
            raise GitHubError('pagination limit')

        def metadata(raw: dict[str, Any]) -> dict[str, Any]:
            state = 'merged' if raw.get('merged') else raw['state']
            if state == 'open' and raw.get('draft'):
                state = 'draft'
            sha = raw['head']['sha']
            if not re.fullmatch('[a-fA-F0-9]{40,64}', sha):
                raise GitHubError('invalid head')
            conflict = raw.get('mergeable_state') == 'dirty' or raw.get('mergeable') is False
            if not conflict and raw.get('mergeable') is not True:
                conflict = None
            return dict(state=state, sha=sha, conflict=conflict)

        meta = get(pull, metadata)
        result = PRSnapshot(**meta, pages=pages, remarks=remarks)
        if result.state in {'closed', 'merged'}:
            return result
        if result.conflict is None:
            result.conflict = previous.get('conflict')
        commit = f'{base}/commits/{result.sha}'
        checks = collect(commit + '/check-runs', lambda data: [
            [_short(c['name'], 100), c.get('conclusion') if c['status'] == 'completed' else None]
            for c in data['check_runs']
        ])
        checks.extend(collect(commit + '/status', lambda data: [
            [_short(c['context'], 100), c['state']] for c in data['statuses']
        ]))
        failed = sorted({name for name, state in checks if state not in {
            'success', 'neutral', 'skipped', 'pending', 'queued', None
        }})
        result.failed = failed
        result.passed = sum(state == 'success' for _, state in checks)
        if failed:
            result.ci = 'failed'
        elif any(state in {'pending', 'queued', None} for _, state in checks):
            result.ci = 'pending'
        elif result.passed:
            result.ci = 'passed'

        for kind, path in [('comment', f'{base}/issues/{ref.number}/comments'),
                           ('inline', pull + '/comments'), ('review', pull + '/reviews')]:
            # Compare across all pages: deleting a comment may shift page boundaries.
            seen = {n for key, page in old.items() if key.startswith(path + '?') for n in page['data']}

            def normalize_notes(items: list[dict[str, Any]]) -> list[int]:
                ids = []
                for item in items:
                    if item.get('state') == 'PENDING':
                        continue
                    number = int(item['id'])
                    ids.append(number)
                    if not previous or number in seen:
                        continue
                    user = item.get('user') or {}
                    author = _short(user.get('login') or 'deleted', 64)
                    remarks.append(Remark(
                        kind, number, author, user.get('type') == 'Bot' or author.endswith('[bot]'),
                        _short(item.get('body') or ''), item.get('state', ''),
                        item.get('submitted_at') or item.get('created_at') or '',
                    ))
                    seen.add(number)
                return ids

            collect(path, normalize_notes)
        remarks.sort(key=lambda r: r.created)
        return result
