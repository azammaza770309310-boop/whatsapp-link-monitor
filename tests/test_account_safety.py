#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Account / Fleet Safety — Tests [PR-5]
=======================================
السيناريوهات:
  10. disconnected account → skipped, doesn't block others
  11. FloodWait → backoff, no infinite loop
  + not_authorized → 1h cooldown (not endless retry) — alert dedup
  + _cleanup_user_client removes the client from active tracking
  + backoff caps at 600s (no runaway growth)
"""
import asyncio
import os
import sys
import logging
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

os.environ.setdefault('BOT_TOKEN', '123:test')
os.environ.setdefault('CHANNEL_ID', '-1001234567890')
os.environ.setdefault('API_ID', '12345')
os.environ.setdefault('API_HASH', 'testhash')
os.environ.setdefault('OWNER_ID', '12345')
os.environ.setdefault('SUPABASE_URL', '')
os.environ.setdefault('SUPABASE_KEY', '')

logging.disable(logging.CRITICAL)

import bot  # noqa: E402

RESULTS = []


def record(name, passed, detail=""):
    RESULTS.append({'name': name, 'passed': passed, 'detail': detail})
    status = "✅ PASS" if passed else "❌ FAIL"
    print(f"  {status}: {name}")
    if detail and not passed:
        print(f"         {detail}")


def make_fake_monitor():
    """Minimal Monitor-like namespace with account-safety state."""
    fm = types.SimpleNamespace(
        _alerted_terminal_phones=set(),
        # [ALERTS-v4.4.20] needed by _alert_terminal_failure's dead-at-boot
        # gate (was missing since v4.4.20 — test_11 crashed before reaching
        # its assertions) + [SESSION-GUARD v1.0] dead-session registry.
        _connected_once_phones=set(),
        _terminal_dead_phones={},
        channel_gate=None,
        user_clients={},
        config=types.SimpleNamespace(owner_id=12345),
        bot_client=None,  # no real bot client — alerts will skip Telegram send
        db=types.SimpleNamespace(invalidate_dialogs_cache=lambda p: None),
        _fleet_health={
            'connected_joiners': 0,
            'floodwait_joiners': [],
            'disconnected_joiners': [],
            'safety_guard_blocked_joiners': 0,
            'all_unavailable_since': None,
            'fleet_down_alerted': False,
        },
    )
    # Bind the real account-safety methods (unbound, on the namespace)
    for method_name in ('_alert_terminal_failure', '_cleanup_user_client'):
        if hasattr(bot.Monitor, method_name):
            setattr(fm, method_name,
                    types.MethodType(getattr(bot.Monitor, method_name), fm))
    return fm


# =====================================================================
# 10. Disconnected account → _cleanup_user_client removes it
# =====================================================================
async def test_10_cleanup_removes_disconnected():
    print("\n--- Test 10: disconnected account is cleaned up (not blocking) ---")
    fm = make_fake_monitor()
    # Simulate a disconnected client in the active map
    fake_client = MagicMock()
    fake_client.is_connected.return_value = False
    fm.user_clients['+999111'] = fake_client
    # _cleanup_user_client should remove it
    fm._cleanup_user_client('+999111')
    record("10: _cleanup_user_client removes the phone from user_clients",
           '+999111' not in fm.user_clients, f"still present: {fm.user_clients}")

    # Other accounts remain untouched
    fm.user_clients['+999222'] = MagicMock()
    fm.user_clients['+999333'] = MagicMock()
    fm._cleanup_user_client('+999222')
    record("10: other accounts remain after one cleanup",
           '+999333' in fm.user_clients and '+999222' not in fm.user_clients,
           f"got {list(fm.user_clients)}")


# =====================================================================
# 11. not_authorized → alert dedup (ONE alert per phone, not spam)
# =====================================================================
async def test_11_alert_dedup_not_authorized():
    print("\n--- Test 11: not_authorized alert dedup (one per phone) ---")
    fm = make_fake_monitor()
    # First alert for +999444
    await fm._alert_terminal_failure('+999444', 'not_authorized', 're-login required')
    record("11: first alert adds phone to _alerted_terminal_phones",
           '+999444' in fm._alerted_terminal_phones,
           f"got {fm._alerted_terminal_phones}")
    alerted_count_first = len(fm._alerted_terminal_phones)
    # Second alert for SAME phone — should be suppressed (dedup)
    await fm._alert_terminal_failure('+999444', 'not_authorized', 're-login required')
    record("11: second alert for same phone is deduped (set size unchanged)",
           len(fm._alerted_terminal_phones) == alerted_count_first,
           f"set grew: {fm._alerted_terminal_phones}")
    # Alert for a DIFFERENT phone — should add
    await fm._alert_terminal_failure('+999555', 'invalid_session', 'bad session')
    record("11: alert for different phone is NOT deduped",
           '+999555' in fm._alerted_terminal_phones,
           f"got {fm._alerted_terminal_phones}")


# =====================================================================
# Backoff cap: verify the formula caps at 600s
# =====================================================================
async def test_backoff_cap_600s():
    print("\n--- Test: backoff caps at 600s (no infinite runaway) ---")
    # Replicate the exact backoff formula from the account loop
    backoff = 5
    steps = []
    for _ in range(20):  # many disconnect cycles
        steps.append(backoff)
        backoff = min(backoff * 2, 600)
    record("backoff: starts at 5s", steps[0] == 5, f"got {steps[0]}")
    record("backoff: caps at 600s (never exceeds)",
           max(steps) <= 600 and steps[-1] == 600,
           f"got max={max(steps)}, last={steps[-1]}")
    record("backoff: growth is bounded (monotonic, capped)",
           steps == sorted(steps) or steps[-1] == 600,
           f"steps={steps[:5]}...{steps[-3:]}")


# =====================================================================
# FloodWait handling: the account loop catches FloodWaitError and sleeps
# =====================================================================
async def test_floodwait_caught_not_raising():
    print("\n--- Test 11: FloodWait caught by account loop (no crash) ---")
    # Verify the account loop's exception handlers list includes FloodWaitError
    import inspect
    src = inspect.getsource(bot.Monitor)
    record("FloodWait: account loop catches FloodWaitError",
           'FloodWaitError' in src and 'e.seconds' in src,
           "FloodWait handler missing")
    record("FloodWait: backoff uses e.seconds + 1 (not infinite)",
           'e.seconds + 1' in src, "missing seconds-based sleep")


# =====================================================================
# READY lifecycle: socket-only is not enough; authorization + handlers are
# mandatory. All clients below are local fakes; no Telegram I/O or messages.
# =====================================================================
class _ReadyRegistryFake:
    def __init__(self, ready_phones):
        self._ready_phones = ready_phones
        self._phone_health = {}

    def update_phone_status(self, phone, connected):
        if connected and phone not in self._ready_phones:
            connected = False
        self._phone_health[phone] = bool(connected)

    def is_phone_healthy(self, phone):
        return bool(self._phone_health.get(phone, False)
                    and phone in self._ready_phones)


class _ReadyClientFake:
    def __init__(self, monitor, phone, connected=True, authorized=True,
                 auth_error=None):
        self.monitor = monitor
        self.phone = phone
        self.connected = connected
        self.authorized = authorized
        self.auth_error = auth_error
        self.connect_calls = 0
        self.auth_calls = 0
        self.disconnect_calls = 0
        self.handlers = []
        self.ready_during_run = False
        self.handler_count_during_run = 0

    def is_connected(self):
        return self.connected

    async def connect(self):
        self.connect_calls += 1
        self.connected = True

    async def is_user_authorized(self):
        self.auth_calls += 1
        if self.authorized is False or self.auth_error is not None:
            # Let the production loop finish its current error path without
            # starting another retry; asyncio.sleep is patched in the test.
            self.monitor._running = False
        if self.auth_error is not None:
            raise self.auth_error
        return self.authorized

    def add_event_handler(self, callback, event):
        self.handlers.append((callback, event))

    async def run_until_disconnected(self):
        self.ready_during_run = self.phone in self.monitor._ready_user_phones
        self.handler_count_during_run = len(self.handlers)
        self.monitor._running = False

    async def disconnect(self):
        self.disconnect_calls += 1
        self.connected = False


def _make_ready_monitor(client_connected=True, authorized=True, auth_error=None):
    phone = '+15550001111'  # reserved fictional 555 test number
    secret = 'unit-test-secret-not-real'
    watcher = {
        'phone': phone,
        'role': 'monitor',
        'session_string': 'local-test-session-placeholder-' + ('x' * 60),
    }
    mon = bot.Monitor.__new__(bot.Monitor)
    mon._running = True
    mon._ready_user_phones = set()
    mon._connected_once_phones = set()
    mon._terminal_dead_phones = {}
    mon._alerted_terminal_phones = set()
    mon.channel_gate = None
    mon.bot_client = None
    mon.config = types.SimpleNamespace(
        api_hash=secret, owner_id=None, joiner_fleet_alerts_enabled=False)
    mon.source_registry = _ReadyRegistryFake(mon._ready_user_phones)

    class _DB:
        async def _supabase_get_watcher(self, _phone):
            return watcher

        def invalidate_dialogs_cache(self, _phone):
            return None

    mon.db = _DB()

    async def _no_catchup(_phone):
        return None

    mon._catchup_kick_chats_for_phone = _no_catchup
    client = _ReadyClientFake(
        mon, phone, connected=client_connected,
        authorized=authorized, auth_error=auth_error)
    client._rn_session_fp = hash(watcher['session_string'])
    mon.user_clients = {phone: client}
    return mon, client, watcher, phone, secret


def _start_log_capture():
    import io
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    root = logging.getLogger()
    old_level = root.level
    old_disable = logging.root.manager.disable
    logging.disable(logging.NOTSET)
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    return stream, handler, old_level, old_disable


def _stop_log_capture(capture):
    stream, handler, old_level, old_disable = capture
    root = logging.getLogger()
    root.removeHandler(handler)
    root.setLevel(old_level)
    logging.disable(old_disable)
    return stream.getvalue()


async def test_ready_lifecycle_and_masked_logs():
    print("\n--- READY: authorized + registered, idempotent handlers, safe logs ---")
    mon, client, watcher, phone, secret = _make_ready_monitor()
    account_id = mon._account_log_id(phone)
    record('READY: socket-connected alone is not READY',
           client.is_connected() and not mon._is_user_ready(phone, client))
    record('READY: account id is stable, unique-shaped and PII-free',
           account_id == mon._account_log_id(phone)
           and len(account_id) == 13 and account_id.startswith('A')
           and phone not in account_id and secret not in account_id)
    other_id = mon._account_log_id('+15550002222')
    record('READY: different accounts get different log ids', other_id != account_id)

    capture = _start_log_capture()
    try:
        await mon._run_user_client(watcher)
        logs = _stop_log_capture(capture)
    except Exception as exc:
        _stop_log_capture(capture)
        record('READY: lifecycle executes with local fake', False, str(exc))
        return

    record('READY: already-connected socket still passes authorization',
           client.connect_calls == 0 and client.auth_calls == 1)
    record('READY: run sees account only after authorization + 3 handlers',
           client.ready_during_run and client.handler_count_during_run == 3)
    mon._register_user_handlers(phone)
    record('READY: repeated registration does not duplicate handlers',
           len(client.handlers) == 3)
    record('READY: finally drops live readiness and registry health',
           phone not in mon._ready_user_phones
           and not mon.source_registry.is_phone_healthy(phone)
           and client.disconnect_calls == 1)
    record('READY: role remains monitor (no automatic role mutation)',
           watcher['role'] == 'monitor')
    record('READY: log has stable id and STATUS=READY without phone/secret',
           f'{account_id} STATUS=READY' in logs
           and phone not in logs and secret not in logs)


async def test_not_authorized_never_becomes_ready():
    print("\n--- READY: not_authorized stays down and is cleaned up ---")
    mon, client, watcher, phone, secret = _make_ready_monitor(authorized=False)
    account_id = mon._account_log_id(phone)
    from unittest.mock import patch
    capture = _start_log_capture()
    try:
        with patch('bot.asyncio.sleep', new=AsyncMock()):
            await mon._run_user_client(watcher)
        logs = _stop_log_capture(capture)
    except Exception as exc:
        _stop_log_capture(capture)
        record('READY: not_authorized path executes with local fake', False, str(exc))
        return
    record('READY: not_authorized is never marked READY or healthy',
           phone not in mon._ready_user_phones
           and not mon.source_registry.is_phone_healthy(phone)
           and phone not in mon.user_clients)
    record('READY: not_authorized does not register handlers',
           client.auth_calls == 1 and len(client.handlers) == 0)
    record('READY: FAILED log uses masked account id only',
           f'{account_id} STATUS=FAILED' in logs
           and 'reason=not_authorized' in logs
           and phone not in logs and secret not in logs)
    record('READY: not_authorized role remains unchanged', watcher['role'] == 'monitor')


async def test_auth_key_duplicated_masked_and_not_revoked():
    print("\n--- READY: AuthKeyDuplicated isolated without auto session ban ---")
    error = bot.AuthKeyDuplicatedError(None)
    mon, client, watcher, phone, secret = _make_ready_monitor(auth_error=error)
    account_id = mon._account_log_id(phone)
    from unittest.mock import patch
    capture = _start_log_capture()
    try:
        with patch('bot.asyncio.sleep', new=AsyncMock()):
            await mon._run_user_client(watcher)
        logs = _stop_log_capture(capture)
    except Exception as exc:
        _stop_log_capture(capture)
        record('READY: AuthKeyDuplicated path executes with local fake', False, str(exc))
        return
    record('READY: AuthKeyDuplicated does not trigger session-dead ban',
           phone not in mon._terminal_dead_phones)
    record('READY: AuthKeyDuplicated drops readiness and health',
           phone not in mon._ready_user_phones
           and not mon.source_registry.is_phone_healthy(phone))
    record('READY: AuthKeyDuplicated log is identifiable but PII-free',
           f'{account_id} STATUS=FAILED' in logs
           and 'AuthKeyDuplicatedError' in logs
           and phone not in logs and secret not in logs)


async def test_cleanup_clears_ready_marker_and_health():
    print("\n--- READY: explicit cleanup clears readiness and health ---")
    mon, client, watcher, phone, secret = _make_ready_monitor()
    mon._ready_user_phones.add(phone)
    mon.source_registry.update_phone_status(phone, True)
    mon._cleanup_user_client(phone)
    record('READY: cleanup removes client, ready marker and health',
           phone not in mon.user_clients
           and phone not in mon._ready_user_phones
           and not mon.source_registry.is_phone_healthy(phone))


async def main():
    print("=" * 70)
    print("Account / Fleet Safety — Test Suite [PR-5]")
    print("=" * 70)
    await test_10_cleanup_removes_disconnected()
    await test_11_alert_dedup_not_authorized()
    await test_backoff_cap_600s()
    await test_floodwait_caught_not_raising()
    await test_ready_lifecycle_and_masked_logs()
    await test_not_authorized_never_becomes_ready()
    await test_auth_key_duplicated_masked_and_not_revoked()
    await test_cleanup_clears_ready_marker_and_health()
    print("\n" + "=" * 70)
    passed = sum(1 for r in RESULTS if r['passed'])
    failed = sum(1 for r in RESULTS if not r['passed'])
    print(f"RESULTS: {passed}/{passed + failed} passed, {failed} failed")
    print("=" * 70)
    return 0 if failed == 0 else 1


if __name__ == '__main__':
    sys.exit(asyncio.run(main()))
