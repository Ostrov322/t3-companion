"""GitHub REST cache, PR discovery and delivery policy tests (no external traffic)."""

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from t3_companion.config import CompanionConfig, ConfigError, GitHubPRConfig
from t3_companion.core.engine import build_engine_from_config
from t3_companion.core.storage import SQLiteStorage
from t3_companion.integrations.github_pr import (
    GitHubError, PRRef, PRSnapshot, RateLimited, Remark, StdlibGitHubPRClient,
)
from t3_companion.integrations.t3_code import PartialThreadList, parse_t3_threads_json
from t3_companion.skills.github_pr_skill import GitHubPRSkill
from t3_companion.skills.t3_code_skill import T3CodeSkill
from t3_companion.transport.dry_run import DryRunBotClient, DryRunTransport

REF = PRRef.parse('Example/Repo#23')
SHA = 'a' * 40


class GitHubAPITests(unittest.TestCase):
    def test_strict_pr_identity_and_t3_links(self):
        self.assertEqual(PRRef.parse(REF.url + '/files#diff'), REF)
        for value in ['https://github.com.evil.example/a/b/pull/1', 'a/..#1', 'a/b#0',
                      'https://token@github.com/a/b/pull/1', 'a/%2e#1', 'http://github.com/a/b/pull/1']:
            with self.assertRaises(ValueError):
                PRRef.parse(value)
        links = [{'host': 'other.example', 'url': REF.url}, {'url': 'https://example.org/a'},
                 {'host': 'github.com', 'url': REF.url, 'watch': {}}, {'url': REF.url}]
        items = [{'pullRequests': links}, {'linkedPullRequest': {'repository': 'example/repo', 'number': 23}},
                 {'pullRequests': links[:2]}]
        a, b, c = parse_t3_threads_json(json.dumps(items), 'x')
        self.assertEqual(len(a.pull_requests), 1)
        self.assertTrue(a.pull_requests[0].watching)
        self.assertEqual(b.pull_requests[0].ref, REF)
        self.assertFalse(c.pull_requests)

    def test_private_token_formats_and_limits(self):
        cfg = CompanionConfig()
        cfg.app.dry_run = True
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / 'token'
            cfg.github_pr.token_file = str(file)
            for content in ['GH_TOKEN=mock-token\n', 'mock-token', 'GH_TOKEN="mock-token"']:
                file.write_text(content)
                file.chmod(0o600)
                self.assertEqual(cfg.github_pr.get_token(), 'mock-token')
            file.chmod(0o644)
            with self.assertRaises(ConfigError):
                cfg.github_pr.get_token()
        cfg.github_pr.poll_interval_seconds = 0
        with self.assertRaises(ConfigError):
            cfg.validate()

    def test_rate_limit_and_redirect(self):
        client = StdlibGitHubPRClient(GitHubPRConfig(token_env=''))
        conn = Mock()
        response = conn.getresponse.return_value
        response.read.return_value = b''
        response.getheader.side_effect = lambda name, default='': {'Retry-After': '120'}.get(name, default)
        response.status = 302
        with self.assertRaises(GitHubError):
            client._request(conn, '/x', '')
        response.status = 429
        with self.assertRaises(RateLimited):
            client._request(conn, '/x', 'tag')
        self.assertGreater(client.retry_at, time.time() + 118)
        with self.assertRaises(RateLimited):
            client._request(conn, '/x', '')
        self.assertEqual(conn.request.call_count, 2)
        self.assertEqual(conn.request.call_args.kwargs["headers"]['If-None-Match'], 'tag')

    def test_independent_conditional_requests_and_pagination(self):
        client = StdlibGitHubPRClient(GitHubPRConfig(token_env=''))
        responses = {}
        hits = []
        def request(conn, path, etag):
            hits.append((path, etag))
            data, tag, more = responses[path]
            return (None, tag, False) if etag == tag else (data, tag, more)
        client._request = request
        base = '/repos/example/repo'
        pull = base + '/pulls/23'
        page = '?per_page=100&page=1'
        checks = base + '/commits/' + SHA + '/check-runs' + page
        status = base + '/commits/' + SHA + '/status' + page
        comments = base + '/issues/23/comments' + page
        reviews = pull + '/reviews' + page
        responses[pull] = ({'state': 'open', 'head': {'sha': SHA}, 'mergeable': False}, 'p', False)
        responses[checks] = ({'check_runs': [{'name': 'CI', 'status': 'in_progress'}]}, 'c', False)
        responses[status] = ({'statuses': [{'context': 'lint', 'state': 'success'}]}, 's', False)
        responses[reviews] = ([], 'r', False)
        responses[pull + '/comments' + page] = ([], 'i', False)
        responses[comments] = ([{'id': 1, 'body': 'private history'}], 'a', True)
        responses[comments[:-1] + '2'] = ([{'id': 2}], 'b', False)
        initial = client._snapshot(None, REF, {})
        self.assertTrue(initial.conflict)
        self.assertEqual(initial.ci, 'pending')
        self.assertFalse(initial.remarks)
        self.assertNotIn('private history', json.dumps(initial.persistent()))
        responses[checks] = ({'check_runs': [{'name': 'CI', 'status': 'completed', 'conclusion': 'success'}]}, 'c2', False)
        responses[comments[:-1] + '2'] = ([{'id': 2}, {'id': 3, 'user': {'login': 'test[bot]'}}], 'b2', False)
        responses[reviews] = ([{'id': 4, 'state': 'APPROVED'}], 'r2', False)
        updated = client._snapshot(None, REF, initial.persistent())
        self.assertEqual(updated.ci, 'passed')
        self.assertEqual(updated.passed, 2)
        self.assertEqual([r.id for r in updated.remarks], [3, 4])
        self.assertTrue(updated.remarks[0].bot)
        self.assertIn((pull, 'p'), hits)
        responses[pull] = ({'state': 'open', 'head': {'sha': SHA}, 'mergeable': None}, 'p2', False)
        unchanged = client._snapshot(None, REF, updated.persistent())
        self.assertTrue(unchanged.conflict)
        self.assertFalse(unchanged.remarks)
        responses[status] = ({'statuses': [{'context': 'lint', 'state': 'error'}]}, 's2', False)
        self.assertEqual(client._snapshot(None, REF, unchanged.persistent()).failed, ['lint'])


class PRSkillTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        cfg = CompanionConfig()
        cfg.app.dry_run = True
        cfg.app.data_dir = self.tmp.name
        cfg.telegram.allowed_user_ids = [42]
        cfg.github_pr.enabled = True
        self.github = AsyncMock()
        self.github.fetch.return_value = PRSnapshot('open', SHA, False, 'pending')
        self.adapter = AsyncMock()
        raw = [{'threadId': 't', 'link': 'https://app.t3.codes/threads/a/t', 'status': 'running',
                'pullRequests': [{'url': REF.url, 'watch': {}}]}]
        self.adapter.list_all_threads.return_value = parse_t3_threads_json(json.dumps(raw), 'demo')
        self.engine = build_engine_from_config(cfg, t3_adapter=self.adapter, github_client=self.github)
        await self.engine.start()
        self.skill = self.engine.registry.get_skill('github_pr')
        self.t3 = self.engine.registry.get_skill('t3_code')
        assert isinstance(self.skill, GitHubPRSkill) and isinstance(self.t3, T3CodeSkill)
        assert isinstance(self.engine.bot_client, DryRunBotClient)
        self.sent = self.engine.bot_client.sent

    async def asyncTearDown(self):
        await self.engine.stop()
        self.engine.storage.close()
        self.tmp.cleanup()

    async def command(self, text):
        assert isinstance(self.engine.transport, DryRunTransport)
        await self.engine.transport.inject_text(text, user_id=42, chat_id=42)
        return self.sent[-1].message.text

    async def test_unavailable_or_partial_discovery_preserves_agent_watch(self):
        await self.t3.poll_status_transitions()
        cutoff = self.engine.storage.get_setting("t3_last_poll_start")
        self.adapter.list_all_threads.return_value = PartialThreadList()
        await self.t3.poll_status_transitions()
        self.assertEqual(self.engine.storage.get_setting("t3_last_poll_start"), cutoff)
        self.assertTrue(self.engine.storage.pr_watches()[REF.key].agent_watching)
        self.adapter.list_all_threads.side_effect = ConnectionError("T3 unavailable")
        await self.command("/pr check")
        self.github.fetch.assert_awaited_once()
        self.assertTrue(self.engine.storage.pr_watches()[REF.key].agent_watching)
        self.adapter.list_all_threads.side_effect = None
        self.adapter.list_all_threads.return_value = []
        await self.t3.poll_status_transitions()
        self.assertFalse(self.engine.storage.pr_watches()[REF.key].agent_watching)

    async def test_auto_discovery_baseline_ci_reviews_conflicts_and_merge(self):
        await self.t3.poll_status_transitions()
        await self.skill.poll()
        self.assertFalse(self.sent)
        self.adapter.list_all_threads.assert_awaited_once()
        state = self.github.fetch.return_value
        state.ci, state.failed, state.conflict = 'failed', ['lint'], True
        state.remarks = [Remark('review', 1, 'dev', False, 'adjust this', 'CHANGES_REQUESTED', ''),
                         Remark('inline', 2, 'bot', True, 'suggestion', '', '')]
        await self.skill.poll()
        self.assertEqual(len(self.sent), 3)
        self.assertIn('lint', self.sent[1].message.text)
        self.assertIn('CHANGES_REQUESTED', self.sent[-1].message.text)
        self.assertIn('@bot', self.sent[-1].message.text)
        self.assertEqual(len(self.sent[-1].message.buttons[0]), 2)
        state.remarks = []
        await self.skill.poll()
        self.assertEqual(len(self.sent), 3)
        state.ci, state.failed, state.conflict = 'passed', [], False
        await self.skill.poll()
        self.assertEqual(len(self.sent), 5)
        state.state = 'merged'
        await self.skill.poll()
        self.assertEqual(len(self.sent), 6)
        self.assertIn('🟣', self.sent[-1].message.text)
        self.github.fetch.reset_mock()
        await self.t3.poll_status_transitions()
        await self.skill.poll()
        self.github.fetch.assert_not_awaited()
        reopened = SQLiteStorage(self.engine.config.app.db_path)
        try:
            self.assertEqual(reopened.pr_watches()[REF.key].state, 'closed')
        finally:
            reopened.close()

    async def test_controls_and_no_auto_resubscribe(self):
        await self.command('/mute')
        self.assertIn(REF.key, await self.command('/pr watch ' + REF.url))
        self.assertIn(REF.key, await self.command('/pr'))
        self.github.fetch.reset_mock()
        await self.skill.poll()
        self.github.fetch.assert_awaited_once()
        self.adapter.list_all_threads.assert_not_awaited()
        await self.command('/pr mute')
        await self.command('/unmute')
        self.github.fetch.reset_mock()
        await self.skill.poll()
        self.github.fetch.assert_not_awaited()
        self.assertFalse(await self.engine.notifications.notify('agent', category='pr'))
        self.assertTrue(await self.engine.notifications.notify('mail'))
        await self.command('/pr unmute')
        await self.command('/settings notify off')
        await self.skill.poll()
        self.github.fetch.assert_not_awaited()
        await self.command('/settings notify on')
        state = self.github.fetch.return_value
        state.ci = 'passed'
        before = len(self.sent)
        await self.skill.poll()
        self.assertEqual(len(self.sent), before)
        await self.command('/pr unwatch #23')
        self.github.fetch.reset_mock()
        await self.command('/pr check')
        self.github.fetch.assert_not_awaited()
        self.assertEqual(self.engine.storage.pr_watches()[REF.key].state, 'unwatched')
        await self.command('/pr watch ' + REF.key)
        self.github.fetch.assert_awaited_once()

    async def test_no_concurrent_scheduled_polls_and_disabled_bot_comments(self):
        await self.command('/pr watch ' + REF.key)
        self.github.fetch.reset_mock()
        self.engine.config.github_pr.notify_bot_comments = False
        self.github.fetch.return_value.remarks = [Remark('comment', 1, 'bot', True, 'hello', '', '')]
        before = len(self.sent)
        await self.skill._scheduled({})
        await self.skill._scheduled({})
        await self.skill._task
        self.github.fetch.assert_awaited_once()
        self.assertEqual(len(self.sent), before)
        self.github.fetch.return_value.state = 'closed'
        await self.skill.poll()
        self.assertIn('⚫', self.sent[-1].message.text)

    async def test_invalid_ref_limit_and_api_failure(self):
        await self.command('/pr watch https://other.example/x/y/pull/1')
        self.github.fetch.assert_not_awaited()
        self.engine.config.github_pr.max_watched_prs = 1
        self.github.fetch.side_effect = GitHubError('HTTP 503')
        with self.assertLogs(level='WARNING'):
            self.assertIn('503', await self.command('/pr watch ' + REF.key))
        self.assertIn('лимит', await self.command('/pr watch x/y#2'))
        self.github.fetch.assert_awaited_once()
