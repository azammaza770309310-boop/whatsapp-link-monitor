#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
API Security (Dashboard fail-closed) — Tests [PR-7]
=====================================================
السيناريو 13: API بدون key → لا يسمح بالوصول غير المصرح به إلى dashboard/internal APIs.
+ مع key صحيح → يسمح.
+ key خاطئ → 401.
+ /health /ready /metrics مفتوحة دائماً (probes).
+ API_FAIL_OPEN=true → مسارات /api/* مفتوحة (transition mode).
"""
import asyncio
import json
import os
import sys
import logging
import types
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

os.environ.setdefault('BOT_TOKEN', '123:test')
os.environ.setdefault('CHANNEL_ID', '-1001234567890')
os.environ.setdefault('API_ID', '12345')
os.environ.setdefault('API_HASH', 'testhash')
os.environ.setdefault('OWNER_ID', '12345')
os.environ.setdefault('SUPABASE_URL', '')
os.environ.setdefault('SUPABASE_KEY', '')

# We need to control DASHBOARD_API_KEY + API_FAIL_OPEN per-test, so we manipulate
# os.environ directly and re-import the module functions fresh each time.
logging.disable(logging.CRITICAL)

import importlib
import bot

RESULTS = []


def record(name, passed, detail=""):
    RESULTS.append({'name': name, 'passed': passed, 'detail': detail})
    status = "✅ PASS" if passed else "❌ FAIL"
    print(f"  {status}: {name}")
    if detail and not passed:
        print(f"         {detail}")


class FakeRequest:
    def __init__(self, path, headers=None):
        self.path = path
        self.headers = headers or {}


class FakeHandler:
    """A fake handler that just records it was called."""
    def __init__(self):
        self.called = False
    async def __call__(self, request):
        self.called = True
        from aiohttp import web
        return web.json_response({"ok": True}, status=200)


async def _run_middleware(path, headers=None, key_env=None, fail_open_env=None):
    """Run dashboard_api_key_middleware with controlled env + return (status, called)."""
    # Save + set env
    saved_key = os.environ.get('DASHBOARD_API_KEY')
    saved_fo = os.environ.get('API_FAIL_OPEN')
    if key_env is None:
        os.environ.pop('DASHBOARD_API_KEY', None)
    else:
        os.environ['DASHBOARD_API_KEY'] = key_env
    if fail_open_env is None:
        os.environ.pop('API_FAIL_OPEN', None)
    else:
        os.environ['API_FAIL_OPEN'] = fail_open_env
    # Reset the one-time-warning latch so warnings re-emit deterministically
    bot._DASHBOARD_API_KEY_WARNED["open"] = False
    try:
        req = FakeRequest(path, headers=headers)
        handler = FakeHandler()
        resp = await bot.dashboard_api_key_middleware(req, handler)
        # resp may be a Response (rejected) or whatever handler returns
        status = getattr(resp, 'status', None)
        return status, handler.called
    finally:
        # restore
        if saved_key is None: os.environ.pop('DASHBOARD_API_KEY', None)
        else: os.environ['DASHBOARD_API_KEY'] = saved_key
        if saved_fo is None: os.environ.pop('API_FAIL_OPEN', None)
        else: os.environ['API_FAIL_OPEN'] = saved_fo


async def test_13_api_without_key_rejected():
    print("\n--- Test 13: /api/* without DASHBOARD_API_KEY → 401 (fail-closed) ---")
    # /api/stats without key, no API_FAIL_OPEN → 401
    status, called = await _run_middleware("/api/stats")
    record("13: /api/stats no key → 401",
           status == 401, f"got status={status}")
    record("13: handler NOT called on rejection",
           not called, "handler was called (security breach)")

    # /api/joined_groups without key → 401
    status2, _ = await _run_middleware("/api/joined_groups")
    record("13: /api/joined_groups no key → 401",
           status2 == 401, f"got status={status2}")

    # /api/deploy_check without key → 401
    status3, _ = await _run_middleware("/api/deploy_check")
    record("13: /api/deploy_check no key → 401",
           status3 == 401, f"got status={status3}")


async def test_api_with_correct_key_allowed():
    print("\n--- Test: /api/* with correct X-Api-Key → 200 (handler called) ---")
    status, called = await _run_middleware(
        "/api/stats",
        headers={"X-Api-Key": "secret123"},
        key_env="secret123")
    record("with correct key → 200 (not 401)",
           status != 401, f"got status={status}")
    record("with correct key → handler called",
           called, "handler not called")


async def test_api_with_wrong_key_rejected():
    print("\n--- Test: /api/* with wrong X-Api-Key → 401 ---")
    status, called = await _run_middleware(
        "/api/stats",
        headers={"X-Api-Key": "wrong"},
        key_env="secret123")
    record("with wrong key → 401",
           status == 401, f"got status={status}")
    record("with wrong key → handler NOT called",
           not called, "handler called (breach)")


async def test_health_endpoints_always_open():
    print("\n--- Test: /health /ready /metrics always open (no key needed) ---")
    for path in ("/health", "/ready", "/metrics"):
        status, called = await _run_middleware(path)
        record(f"{path} no key → handler called (open probe)",
               called, f"got status={status}, called={called}")


async def test_api_fail_open_escape_hatch():
    print("\n--- Test: API_FAIL_OPEN=true → /api/* open (transition mode) ---")
    status, called = await _run_middleware(
        "/api/stats", fail_open_env="true")
    record("API_FAIL_OPEN=true → handler called (open transition)",
           called, f"got status={status}, called={called}")


async def test_secrets_not_in_logs():
    print("\n--- Test 14: secrets do not appear in logs/source ---")
    # Verify the dashboard key itself is never logged (only the warning about it being unset)
    import io
    log_buf = io.StringIO()
    handler = logging.StreamHandler(log_buf)
    handler.setLevel(logging.WARNING)
    logger = logging.getLogger()
    saved_level = logger.level
    logger.setLevel(logging.WARNING)
    logger.addHandler(handler)
    try:
        os.environ['DASHBOARD_API_KEY'] = 'super-secret-key-12345'
        bot._DASHBOARD_API_KEY_WARNED["open"] = False
        bot._warn_dashboard_api_key_open_once()  # key IS set → no warning
        os.environ.pop('DASHBOARD_API_KEY', None)
        bot._DASHBOARD_API_KEY_WARNED["open"] = False
        bot._warn_dashboard_api_key_open_once()  # key unset → warning (no value)
    finally:
        logger.removeHandler(handler)
        logger.setLevel(saved_level)
        os.environ.pop('DASHBOARD_API_KEY', None)
    log_text = log_buf.getvalue()
    record("14: secret key value NOT logged",
           'super-secret-key-12345' not in log_text,
           f"key leaked in log: {log_text!r}")


class _ApiClientFake:
    def __init__(self, connected=True):
        self._connected = connected

    def is_connected(self):
        return self._connected


class _ApiCursorFake:
    def __init__(self, rows=None, one=None):
        self._rows = rows or []
        self._one = one

    async def fetchall(self):
        return self._rows

    async def fetchone(self):
        return self._one if self._one is not None else (0,)


class _ApiConnFake:
    async def execute(self, query, params=()):
        if 'sqlite_master' in query:
            return _ApiCursorFake(rows=[])
        if 'COUNT(*)' in query:
            return _ApiCursorFake(one=(0,))
        return _ApiCursorFake(rows=[])


class _FakePingResponse:
    status = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeSupabaseSession:
    headers = {}

    def __init__(self, error=None):
        self.error = error

    def get(self, *args, **kwargs):
        if self.error is not None:
            raise self.error
        return _FakePingResponse()


class _ApiDBFake:
    def __init__(self, url, key, joiners):
        self.supabase_url = url
        self.supabase_key = key
        self._supabase_key_is_service_role = True
        self._joiners = joiners
        self.session = _FakeSupabaseSession()

    async def _get_supabase_session(self):
        return self.session

    async def _ensure_conn(self):
        return _ApiConnFake()

    async def get_active_watchers(self):
        return ([{'phone': '+15550001111', 'role': 'monitor'}]
                + [{'phone': p, 'role': 'joiner'} for p in self._joiners])

    async def count_requests(self):
        return 0

    async def get_watchers_by_role(self, role):
        return [{'phone': p} for p in self._joiners]

    async def _supabase_get_watcher(self, phone):
        return {'phone': phone, 'role': 'joiner', 'display_name': 'local-fake',
                'joiner_enabled': 1}

    async def get_daily_join_count(self, phone):
        return 0


class _ApiProdDBFake:
    async def get_queue_size(self):
        return 0


def _make_ready_api_fixture(url, key, api_hash):
    ready = '+15550001111'
    socket_only = '+15550002222'
    stale_disconnected = '+15550003333'
    phones = (ready, socket_only, stale_disconnected)
    db = _ApiDBFake(url, key, phones)
    mon = bot.Monitor.__new__(bot.Monitor)
    mon.db = db
    mon.user_clients = {
        ready: _ApiClientFake(True),
        socket_only: _ApiClientFake(True),
        stale_disconnected: _ApiClientFake(False),
    }
    # The stale marker deliberately proves that a disconnected socket cannot
    # be reported READY merely because its phone remains in the ready set.
    mon._ready_user_phones = {ready, stale_disconnected}
    mon.bot_client = _ApiClientFake(True)
    mon.prod_db = _ApiProdDBFake()
    mon.config = types.SimpleNamespace(
        api_hash=api_hash, requests_target_channel=-100200, channel_id=-100100,
        audit_rounds_enabled=False, mention_bridge_enabled=False,
        journal_snapshot_enabled=False, seed_race_enabled=False)
    mon.ai_analyzer = None
    mon.channel_gate = None
    mon.ignore_store = None
    mon._audit_round_task = None
    req = types.SimpleNamespace(app={'monitor': mon, 'db': db})
    return mon, db, req, phones


def _secret_fragments_absent(body, values):
    for value in values:
        if not value:
            continue
        if value in body or value[:8] in body or value[-8:] in body:
            return False
    return True


async def test_deploy_check_ready_and_secret_redaction():
    print('\n--- Deploy check: READY-only accounts + no secret fragments ---')
    values = {
        'API_ID': '12345',
        'API_HASH': 'local-hash-9f27ac33',
        'BOT_TOKEN': '123:local-token-b8e711',
        'CHANNEL_ID': '-100100',
        'REQUESTS_TARGET_CHANNEL': '-100200',
        'SUPABASE_URL': 'https://privatehost91.example.invalid',
        'SUPABASE_KEY': 'local-supabase-key-f147a2',
        'OPENAI_API_KEY': 'local-openai-d812e7',
        'AI_BATCH_MODE': 'false',
        'OWNER_ID': '12345',
        'STARTUP_SCAN_DAYS': '1',
        'DASHBOARD_API_KEY': '',
        'RENDER_GIT_COMMIT': '',
    }
    from unittest.mock import patch
    with patch.dict(os.environ, values, clear=False):
        mon, db, req, phones = _make_ready_api_fixture(
            values['SUPABASE_URL'], values['SUPABASE_KEY'], values['API_HASH'])
        try:
            resp = await asyncio.wait_for(bot.api_deploy_check_handler(req), 2)
            payload = json.loads(resp.text)
        except Exception as exc:
            record('deploy_check completes with local fakes', False, str(exc))
            return
        record('deploy_check completes with local fakes', resp.status == 200)
        clients = payload.get('telegram', {}).get('user_clients', {})
        expected_ids = {mon._account_log_id(p) for p in phones}
        record('deploy_check uses three unique stable account ids',
               set(clients) == expected_ids and len(clients) == 3)
        states = {p: clients[mon._account_log_id(p)]['connected'] for p in phones}
        record('deploy_check connected means READY, not socket-only',
               states[phones[0]] is True and states[phones[1]] is False
               and states[phones[2]] is False)
        secret_values = [values[k] for k in (
            'API_HASH', 'BOT_TOKEN', 'SUPABASE_URL', 'SUPABASE_KEY',
            'OPENAI_API_KEY')]
        host = values['SUPABASE_URL'].split('://', 1)[1]
        secret_values.append(host)
        record('deploy_check hides full secrets and URL/host fragments',
               _secret_fragments_absent(resp.text, secret_values))
        record('deploy_check does not expose full account phones',
               all(p not in resp.text for p in phones))

        # A connector exception can embed the URL. The diagnostic response
        # must retain only its type, never the raw exception string.
        db.session.error = RuntimeError(
            'local failure ' + values['SUPABASE_URL'] + ' ' + values['SUPABASE_KEY'])
        try:
            resp_error = await asyncio.wait_for(
                bot.api_deploy_check_handler(req), 2)
            error_payload = json.loads(resp_error.text)
        except Exception as exc:
            record('deploy_check sanitizes Supabase connection errors', False, str(exc))
            return
        record('deploy_check sanitizes Supabase connection errors',
               error_payload.get('supabase', {}).get('error') == 'RuntimeError'
               and _secret_fragments_absent(resp_error.text, secret_values))


async def test_joiners_status_uses_ready_not_socket():
    print('\n--- Joiners status: socket-only and stale clients are not READY ---')
    from unittest.mock import patch
    with patch.dict(os.environ, {'DASHBOARD_API_KEY': ''}, clear=False):
        mon, db, req, phones = _make_ready_api_fixture('', '', 'local-hash')
        try:
            resp = await asyncio.wait_for(bot.api_joiners_status_handler(req), 2)
            payload = json.loads(resp.text)
        except Exception as exc:
            record('joiners_status completes with local fakes', False, str(exc))
            return
        record('joiners_status completes with local fakes',
               resp.status == 200 and 'joiners' in payload)
        rows = {r['phone']: r for r in payload.get('joiners', [])}
        record('joiners_status READY/socket/stale states are exact',
               rows.get(bot._redact_phone(phones[0]), {}).get('connected') is True
               and rows.get(bot._redact_phone(phones[1]), {}).get('connected') is False
               and rows.get(bot._redact_phone(phones[2]), {}).get('connected') is False)
        record('joiners_status summary counts only READY accounts',
               payload.get('summary', {}).get('connected_joiners') == 1)
        record('joiners_status masks phones in open-dashboard mode',
               all(p not in resp.text for p in phones))


async def main():
    print("=" * 70)
    print("API Security (Dashboard fail-closed) — Test Suite [PR-7]")
    print("=" * 70)
    await test_13_api_without_key_rejected()
    await test_api_with_correct_key_allowed()
    await test_api_with_wrong_key_rejected()
    await test_health_endpoints_always_open()
    await test_api_fail_open_escape_hatch()
    await test_secrets_not_in_logs()
    await test_deploy_check_ready_and_secret_redaction()
    await test_joiners_status_uses_ready_not_socket()
    print("\n" + "=" * 70)
    passed = sum(1 for r in RESULTS if r['passed'])
    failed = sum(1 for r in RESULTS if not r['passed'])
    print(f"RESULTS: {passed}/{passed + failed} passed, {failed} failed")
    print("=" * 70)
    return 0 if failed == 0 else 1


if __name__ == '__main__':
    sys.exit(asyncio.run(main()))
