"""Exercise the local agent bridge with real loopback requests and a dry-run transport."""

import asyncio
import http.client
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from t3_companion.config import CompanionConfig, ConfigError
from t3_companion.core.engine import build_engine_from_config
from t3_companion.transport.dry_run import DryRunBotClient
from t3_companion.transport.local_notify import LocalNotifyServer, local_token


class LocalNotifyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = cfg = CompanionConfig()
        cfg.app.dry_run = True
        cfg.app.data_dir = self.tmp.name
        cfg.telegram.allowed_user_ids = [42]
        cfg.local_notify.enabled = True
        cfg.local_notify.token_env = ''
        cfg.local_notify.listen_port = 0
        self.engine = build_engine_from_config(cfg)
        assert isinstance(self.engine.bot_client, DryRunBotClient)
        self.sent = self.engine.bot_client.sent
        self.server = LocalNotifyServer(cfg, self.engine.notifications, self.engine.storage)
        await self.server.start()
        self.port = self.server._server.sockets[0].getsockname()[1]
        self.token = local_token(cfg)

    async def asyncTearDown(self):
        await self.server.stop()
        self.engine.storage.close()
        self.tmp.cleanup()

    async def request(self, data, **headers):
        def post():
            conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)
            try:
                request_headers = {'Content-Type': 'application/json', 'Authorization': f'Bearer {self.token}'}
                request_headers.update(headers)
                conn.request('POST', '/api/v1/notify', json.dumps(data).encode(), request_headers)
                response = conn.getresponse()
                return response.status, json.loads(response.read())
            finally:
                conn.close()
        return await asyncio.to_thread(post)

    async def test_security_and_limits(self):
        path = Path(self.tmp.name) / 'local_notify.token'
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.cfg.local_notify.listen_host = '0.0.0.0'
        with self.assertRaises(ConfigError):
            self.cfg.validate()
        self.cfg.local_notify.listen_host = '127.0.0.1'
        payload = {'message': 'sample'}
        self.assertEqual((await self.request(payload, Authorization=''))[0], 401)
        self.assertEqual((await self.request(payload, Authorization='Bearer wrong'))[0], 401)
        self.assertEqual((await self.request(payload, Origin='http://example.org'))[0], 403)
        self.assertEqual((await self.request({'message': 'a' * 17000}))[0], 413)
        for fields in [{'url': 'https://x:y@github.com/org/repo/pull/1'}, {'url': 'file:///etc/hosts'},
                       {'category': 'bad'}, {'priority': 'bad'}, {'chat_id': '52'}, {'message': 5}]:
            self.assertEqual((await self.request(payload | fields))[0], 400)
        self.assertFalse(self.sent)

    async def test_agent_policy_and_dedup(self):
        alerts = self.engine.notifications
        alerts.set_t3_muted(True)
        data = {'message': 'Review done', 'pr': 'org/repo#1', 'dedup_key': 'pr:org/repo#1:merged'}
        self.assertEqual((await self.request(data))[1]['reason'], 'sent')
        self.assertEqual(self.sent[0].message.buttons[0][0].url, 'https://github.com/org/repo/pull/1')
        self.assertFalse(await alerts.notify('duplicate', category='pr', dedup_key=data['dedup_key']))
        alerts.set_pr_muted(True)
        self.assertEqual((await self.request(data))[1]['reason'], 'muted')
        alerts.set_pr_muted(False)
        alerts.set_notifications_enabled(False)
        self.assertEqual((await self.request(data))[1]['reason'], 'muted')
        alerts.set_notifications_enabled(True)
        alerts.is_quiet_hours = lambda now=None: True
        self.assertEqual((await self.request(data))[1]['reason'], 'quiet_hours')
        data = {'message': 'new event', 'priority': 'critical'}
        results = await asyncio.gather(self.request(data), self.request(data))
        self.assertEqual(sorted(r['reason'] for _, r in results), ['deduplicated', 'sent'])
        self.assertEqual(len(self.sent), 2)

    async def test_cli_stdin_redaction_and_audit(self):
        config = Path(self.tmp.name) / 'bot.toml'
        config.write_text(f'[app]\ndata_dir="{self.tmp.name}"\n[telegram]\nallowed_user_ids=[42]\n'
                          f'[local_notify]\nenabled=true\nlisten_port={self.port}\ntoken_env=""\n')
        env = dict(os.environ, T3_COMPANION_CONFIG=str(config), PYTHONPATH=str(Path('src').resolve()))
        process = await asyncio.create_subprocess_exec(
            sys.executable, '-m', 't3_companion', 'notify', '--pr', 'demo/project#4', '--message', '-',
            cwd=self.tmp.name, env=env, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        fake = 'ghp_' + 'X' * 36
        out, err = await process.communicate(f'Fixed {fake} Bearer {self.token}'.encode())
        self.assertEqual(process.returncode, 0, err)
        self.assertTrue(json.loads(out)['delivered'])
        self.assertIn('[REDACTED]', self.sent[0].message.text)
        log = str(self.engine.storage.recent_audit())
        self.assertIn('local_notify', log)
        for secret in [fake, self.token]:
            self.assertNotIn(secret, self.sent[0].message.text + log + str(out) + str(err))
