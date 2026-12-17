#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""محاكاة محلية لعقد Capture First — بلا Telegram وبلا أسرار."""

import asyncio
import os
import sys
import time
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

os.environ.setdefault('BOT_TOKEN', '123:test')
os.environ.setdefault('CHANNEL_ID', '-1001234567890')
os.environ.setdefault('API_ID', '12345')
os.environ.setdefault('API_HASH', 'testhash')
os.environ.setdefault('OWNER_ID', '12345')
os.environ.setdefault('SUPABASE_URL', '')
os.environ.setdefault('SUPABASE_KEY', '')
os.environ.setdefault('REQUEST_AI_ENABLED', 'false')

import bot  # noqa: E402
from rule_intent_classifier import RuleBasedIntentClassifier  # noqa: E402
from test_request_filter_race_rescue import (  # noqa: E402
    FakeNewMessageEvent, drain_request_tasks, make_race_monitor, make_test_db)


def group(chat_id=-100555, title='مجموعة الاختبار'):
    return types.SimpleNamespace(
        title=title, username='capture_test_group',
        broadcast=False, megagroup=True, id=chat_id)


def user(username='fast_user', first_name='طالب', is_bot=False):
    return types.SimpleNamespace(
        username=username, first_name=first_name, last_name='',
        bot=is_bot, id=42)


def raw_update(text, channel_id=555, msg_id=1001, sender_id=42):
    return types.SimpleNamespace(message=types.SimpleNamespace(
        message=text,
        id=msg_id,
        peer_id=types.SimpleNamespace(channel_id=channel_id),
        from_id=types.SimpleNamespace(user_id=sender_id),
    ))


def polled_message(text, msg_id=1001, sender=None, sender_id=42, out=False):
    return types.SimpleNamespace(
        id=msg_id, raw_text=text, out=out,
        sender=sender if sender is not None else user(),
        sender_id=sender_id, date=datetime.now(timezone.utc))


def polling_client(messages, chat_entity=None, sender_entity=None):
    return types.SimpleNamespace(
        is_connected=lambda: True,
        get_messages=AsyncMock(return_value=messages),
        get_entity=AsyncMock(side_effect=[chat_entity, sender_entity]),
    )


class CaptureFirstLocalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.prod_db, self.db_path, self.conn = await make_test_db()
        self.fm = make_race_monitor(self.prod_db)
        self.fm.request_classifier = RuleBasedIntentClassifier()
        self.fm._capture_request_snapshot_sync = types.MethodType(
            bot.Monitor._capture_request_snapshot_sync, self.fm)
        self.fm._on_raw_new_message = types.MethodType(
            bot.Monitor._on_raw_new_message, self.fm)
        self.fm._dispatch_deleted_request_snapshot = types.MethodType(
            bot.Monitor._dispatch_deleted_request_snapshot, self.fm)
        self.fm._poll_one_chat = types.MethodType(
            bot.Monitor._poll_one_chat, self.fm)
        self.fm._normalize_raw_chat_id = bot.Monitor._normalize_raw_chat_id
        self.fm._sender_is_bot = bot.Monitor._sender_is_bot
        self.fm._get_sender_name = bot.Monitor._get_sender_name
        self.fm.bot_client.delete_messages = AsyncMock()
        self.chat_id = -100555
        self.msg_id = 1001
        self.key = (self.chat_id, self.msg_id)

    async def asyncTearDown(self):
        await self.conn.close()
        try:
            os.remove(self.db_path)
        except FileNotFoundError:
            pass

    async def test_dot_is_captured_before_rules_then_ignored_without_delete(self):
        update = raw_update('.', msg_id=self.msg_id)
        await self.fm._on_raw_new_message(update, '+RAW_A')
        snap = self.fm._request_capture_snapshots[self.key]
        first_ts = snap['captured_at']
        self.assertEqual(snap['raw_text'], '.')
        self.assertTrue(snap['raw_seen'])

        ev = FakeNewMessageEvent(
            '.', self.chat_id, self.msg_id,
            chat=group(), sender=user())
        dispatch_saw_snapshot = []
        original_dispatch = self.fm._dispatch_request_path

        async def checked_dispatch(*args):
            dispatch_saw_snapshot.append(
                self.key in self.fm._request_capture_snapshots)
            await original_dispatch(*args)

        self.fm._dispatch_request_path = checked_dispatch
        await self.fm._on_user_message(ev, '+RAW_A')
        await drain_request_tasks(self.fm)

        self.assertEqual(dispatch_saw_snapshot, [True])
        snap = self.fm._request_capture_snapshots[self.key]
        self.assertTrue(snap['new_message_seen'])
        self.assertEqual(snap['captured_at'], first_ts)
        self.assertEqual(ev._capture_first_at, first_ts)
        self.assertEqual(self.fm.bot_client.send_message.call_count, 0)
        self.fm.bot_client.delete_messages.assert_not_called()

    async def test_raw_snapshot_survives_disappearance_and_publishes_once(self):
        text = 'مين يحل لي واجب رياضيات؟'
        await self.fm._on_raw_new_message(
            raw_update(text, msg_id=self.msg_id), '+ACCOUNT_A')
        first_ts = self.fm._request_capture_snapshots[self.key]['captured_at']

        # اختفاء الكيانات لا يعيد جلب الأصل؛ النص والمعرّفات من اللقطة/الحدث.
        ev = FakeNewMessageEvent(
            text, self.chat_id, self.msg_id, chat=None, sender=None)
        await self.fm._on_user_message(ev, '+ACCOUNT_A')
        await drain_request_tasks(self.fm)
        self.assertEqual(self.fm.bot_client.send_message.call_count, 1)
        alert = self.fm.bot_client.send_message.last_args[1]
        self.assertIn(text, alert)
        self.assertEqual(ev._capture_first_at, first_ts)

        # حساب آخر يستلم الرسالة نفسها: يكمل الرؤية ولا يكرر التنبيه.
        ev2 = FakeNewMessageEvent(
            text, self.chat_id, self.msg_id,
            chat=group(), sender=user('second_account_user'))
        await self.fm._on_user_message(ev2, '+ACCOUNT_B')
        await drain_request_tasks(self.fm)
        self.assertEqual(self.fm.bot_client.send_message.call_count, 1)
        self.fm.bot_client.delete_messages.assert_not_called()

    async def test_cached_sender_publishes_without_sender_api(self):
        text = 'مين يحل لي واجب رياضيات؟'
        ev = FakeNewMessageEvent(
            text, self.chat_id, self.msg_id,
            chat=group(), sender=user('cached_fast_user', 'سريع'))
        ev.get_sender = AsyncMock(return_value=user('network_must_not_run'))
        capture_client = types.SimpleNamespace(
            is_connected=lambda: True,
            get_entity=AsyncMock(return_value=user('entity_must_not_run')),
            delete_messages=AsyncMock(),
        )
        self.fm.user_clients = {'+FAST': capture_client}

        await self.fm._on_user_message(ev, '+FAST')
        await drain_request_tasks(self.fm)

        self.assertEqual(self.fm.bot_client.send_message.call_count, 1)
        ev.get_sender.assert_not_called()
        capture_client.get_entity.assert_not_called()
        alert = self.fm.bot_client.send_message.last_args[1]
        self.assertIn('cached_fast_user', alert)
        buttons = self.fm.bot_client.send_message.last_kwargs.get('buttons')
        button = buttons[0][0]
        button_url = (getattr(button, 'url', None)
                      or getattr(getattr(button, 'button', None), 'url', None)
                      or getattr(getattr(button, 'type', None), 'url', None))
        self.assertEqual(button_url, 'https://t.me/cached_fast_user')

    async def test_raw_snapshot_precedes_first_async_link_write(self):
        self.fm.config.link_task_enabled = True
        observed = []
        original_put = self.fm._link_ring_put

        async def checked_put(chat_id, msg_id, links):
            observed.append(
                (int(chat_id), int(msg_id))
                in self.fm._request_capture_snapshots)
            await original_put(chat_id, msg_id, links)

        self.fm._link_ring_put = checked_put
        await self.fm._on_raw_new_message(
            raw_update('https://t.me/CaptureFirstOrder', msg_id=self.msg_id),
            '+RAW_A')
        self.assertEqual(observed, [True])

    async def test_bot_message_is_captured_then_purged_without_publication(self):
        await self.fm._on_raw_new_message(
            raw_update('مين يحل لي واجب رياضيات؟', msg_id=self.msg_id), '+A')
        self.assertIn(self.key, self.fm._request_capture_snapshots)
        ev = FakeNewMessageEvent(
            'مين يحل لي واجب رياضيات؟', self.chat_id, self.msg_id,
            chat=group(), sender=user('relay_bot', is_bot=True))
        await self.fm._on_user_message(ev, '+A')
        await drain_request_tasks(self.fm)
        self.assertNotIn(self.key, self.fm._request_capture_snapshots)
        self.assertEqual(self.fm.bot_client.send_message.call_count, 0)
        self.fm.bot_client.delete_messages.assert_not_called()

    async def test_private_raw_message_is_outside_capture_scope(self):
        update = types.SimpleNamespace(message=types.SimpleNamespace(
            message='سر خاص', id=88,
            peer_id=types.SimpleNamespace(user_id=999),
            from_id=types.SimpleNamespace(user_id=999),
        ))
        await self.fm._on_raw_new_message(update, '+A')
        self.assertEqual(getattr(
            self.fm, '_request_capture_snapshots', {}), {})

    async def test_concurrent_accounts_capture_once_and_publish_once(self):
        text = 'مين يحل لي واجب رياضيات؟'
        events = [
            FakeNewMessageEvent(
                text, self.chat_id, self.msg_id,
                chat=group(), sender=user(f'user_{i}'))
            for i in range(10)
        ]
        await asyncio.gather(*(
            self.fm._on_user_message(ev, f'+ACCOUNT_{i}')
            for i, ev in enumerate(events)))
        await drain_request_tasks(self.fm)

        self.assertEqual(len(self.fm._request_capture_snapshots), 1)
        self.assertEqual(self.fm._request_capture_total, 1)
        self.assertEqual(self.fm._request_capture_dedup_total, 9)
        self.assertEqual(self.fm.bot_client.send_message.call_count, 1)
        self.fm.bot_client.delete_messages.assert_not_called()

    async def test_snapshot_store_is_bounded_and_keeps_latest(self):
        fm = types.SimpleNamespace(_REQUEST_CAPTURE_MAX=128)
        fm._capture_request_snapshot_sync = types.MethodType(
            bot.Monitor._capture_request_snapshot_sync, fm)
        for i in range(140):
            fm._capture_request_snapshot_sync(
                '', -100777, i, '+A', via='raw')
        self.assertEqual(len(fm._request_capture_snapshots), 128)
        self.assertNotIn((-100777, 0), fm._request_capture_snapshots)
        self.assertIn((-100777, 139), fm._request_capture_snapshots)
        self.assertEqual(fm._request_capture_evicted, 12)

    async def test_polling_captures_before_watermark_and_then_publishes(self):
        text = 'مين يحل لي واجب رياضيات؟'
        msg = polled_message(text, msg_id=self.msg_id)
        client = polling_client([msg])
        self.fm.user_clients = {'+POLL': client}
        observed = []
        original_update = self.fm.prod_db.update_monitored_chat

        async def checked_update(*args, **kwargs):
            observed.append(self.key in self.fm._request_capture_snapshots)
            return await original_update(*args, **kwargs)

        self.fm.prod_db.update_monitored_chat = checked_update
        chat = {
            'chat_id': self.chat_id, 'chat_title': 'مجموعة الاستطلاع',
            'username': 'capture_test_group', 'link_type': 'group'}
        await self.fm._poll_one_chat('+POLL', chat)
        await drain_request_tasks(self.fm)

        self.assertEqual(observed, [True])
        snap = self.fm._request_capture_snapshots[self.key]
        self.assertEqual(snap['raw_text'], text)
        self.assertTrue(snap['polling_seen'])
        self.assertFalse(snap['new_message_seen'])
        self.assertEqual(self.fm.bot_client.send_message.call_count, 1)
        client.get_messages.assert_awaited_once()
        self.fm.bot_client.delete_messages.assert_not_called()

    async def test_live_and_polling_same_message_publish_once(self):
        text = 'مين يحل لي واجب رياضيات؟'
        ev = FakeNewMessageEvent(
            text, self.chat_id, self.msg_id,
            chat=group(), sender=user('live_poll_user'))
        await self.fm._on_user_message(ev, '+LIVE')
        await drain_request_tasks(self.fm)
        self.assertEqual(self.fm.bot_client.send_message.call_count, 1)

        msg = polled_message(
            text, msg_id=self.msg_id, sender=user('live_poll_user'))
        client = polling_client([msg])
        self.fm.user_clients = {'+POLL': client}
        chat = {
            'chat_id': self.chat_id, 'chat_title': 'مجموعة الاستطلاع',
            'username': 'capture_test_group', 'link_type': 'group'}
        await self.fm._poll_one_chat('+POLL', chat)
        await drain_request_tasks(self.fm)

        snap = self.fm._request_capture_snapshots[self.key]
        self.assertTrue(snap['new_message_seen'])
        self.assertTrue(snap['polling_seen'])
        self.assertEqual(self.fm.bot_client.send_message.call_count, 1)
        self.fm.bot_client.delete_messages.assert_not_called()

    async def test_polling_bot_is_captured_then_purged_without_publication(self):
        bot_sender = user('polling_bot', is_bot=True)
        msg = polled_message(
            'مين يحل لي واجب رياضيات؟', msg_id=self.msg_id,
            sender=bot_sender, sender_id=777)
        client = polling_client([msg])
        self.fm.user_clients = {'+POLL': client}
        chat = {
            'chat_id': self.chat_id, 'chat_title': 'مجموعة الاستطلاع',
            'username': '', 'link_type': 'group'}

        await self.fm._poll_one_chat('+POLL', chat)
        await drain_request_tasks(self.fm)

        self.assertEqual(self.fm._request_capture_total, 1)
        self.assertNotIn(self.key, self.fm._request_capture_snapshots)
        self.assertEqual(self.fm.bot_client.send_message.call_count, 0)
        self.fm.bot_client.delete_messages.assert_not_called()

    async def test_raw_only_delete_rescue_uses_snapshot_without_message_refetch(self):
        text = 'مين يحل لي واجب رياضيات؟'
        await self.fm._on_raw_new_message(
            raw_update(text, msg_id=self.msg_id), '+ACCOUNT_A')
        first_ts = self.fm._request_capture_snapshots[self.key]['captured_at']
        client = polling_client(
            [], chat_entity=group(), sender_entity=user('raw_only_user'))
        self.fm.user_clients = {'+ACCOUNT_A': client}
        deleted = types.SimpleNamespace(
            deleted_ids=[self.msg_id], chat_id=self.chat_id)

        await self.fm._on_message_deleted(deleted, '+ACCOUNT_A')
        await drain_request_tasks(self.fm)

        self.assertEqual(self.fm.bot_client.send_message.call_count, 1)
        alert = self.fm.bot_client.send_message.last_args[1]
        self.assertIn(text, alert)
        self.assertIn('raw_only_user', alert)
        self.assertEqual(self.fm._request_capture_rescued, 1)
        self.assertEqual(
            self.fm._request_capture_snapshots[self.key]['captured_at'], first_ts)
        client.get_messages.assert_not_called()
        self.fm.bot_client.delete_messages.assert_not_called()

    async def test_raw_only_delete_and_late_new_message_publish_once(self):
        text = 'مين يحل لي واجب رياضيات؟'
        await self.fm._on_raw_new_message(
            raw_update(text, msg_id=self.msg_id), '+ACCOUNT_A')
        client = polling_client(
            [], chat_entity=group(), sender_entity=user('raw_race_user'))
        self.fm.user_clients = {'+ACCOUNT_A': client}
        deleted = types.SimpleNamespace(
            deleted_ids=[self.msg_id], chat_id=self.chat_id)
        await self.fm._on_message_deleted(deleted, '+ACCOUNT_A')

        late_event = FakeNewMessageEvent(
            text, self.chat_id, self.msg_id,
            chat=group(), sender=user('raw_race_user'))
        await self.fm._on_user_message(late_event, '+ACCOUNT_B')
        await drain_request_tasks(self.fm)

        self.assertEqual(self.fm.bot_client.send_message.call_count, 1)
        client.get_messages.assert_not_called()
        self.fm.bot_client.delete_messages.assert_not_called()

    async def test_raw_only_delete_rejects_broadcast_without_refetch(self):
        await self.fm._on_raw_new_message(
            raw_update('مين يحل لي واجب رياضيات؟', msg_id=self.msg_id), '+A')
        broadcast = types.SimpleNamespace(
            title='قناة بث', username='broadcast_source', id=self.chat_id,
            broadcast=True, megagroup=False)
        client = polling_client(
            [], chat_entity=broadcast, sender_entity=user('channel_user'))
        self.fm.user_clients = {'+A': client}
        deleted = types.SimpleNamespace(
            deleted_ids=[self.msg_id], chat_id=self.chat_id)

        await self.fm._on_message_deleted(deleted, '+A')
        await drain_request_tasks(self.fm)

        self.assertEqual(self.fm.bot_client.send_message.call_count, 0)
        client.get_messages.assert_not_called()
        self.fm.bot_client.delete_messages.assert_not_called()

    async def test_raw_only_delete_rejects_bot_without_refetch(self):
        await self.fm._on_raw_new_message(
            raw_update('مين يحل لي واجب رياضيات؟', msg_id=self.msg_id), '+A')
        client = polling_client(
            [], chat_entity=group(), sender_entity=user('raw_bot', is_bot=True))
        self.fm.user_clients = {'+A': client}
        deleted = types.SimpleNamespace(
            deleted_ids=[self.msg_id], chat_id=self.chat_id)

        await self.fm._on_message_deleted(deleted, '+A')
        await drain_request_tasks(self.fm)

        self.assertEqual(self.fm.bot_client.send_message.call_count, 0)
        client.get_messages.assert_not_called()
        self.fm.bot_client.delete_messages.assert_not_called()

    async def test_raw_only_delete_fails_closed_when_metadata_unavailable(self):
        await self.fm._on_raw_new_message(
            raw_update('مين يحل لي واجب رياضيات؟', msg_id=self.msg_id), '+A')
        client = polling_client([])
        client.get_entity = AsyncMock(side_effect=TimeoutError('no metadata'))
        self.fm.user_clients = {'+A': client}
        deleted = types.SimpleNamespace(
            deleted_ids=[self.msg_id], chat_id=self.chat_id)

        await self.fm._on_message_deleted(deleted, '+A')
        await drain_request_tasks(self.fm)

        self.assertEqual(self.fm.bot_client.send_message.call_count, 0)
        self.assertFalse(self.fm._request_capture_snapshots[
            self.key]['delete_rescue_pending'])
        client.get_messages.assert_not_called()
        self.fm.bot_client.delete_messages.assert_not_called()

    async def test_raw_only_delete_falls_back_to_second_account(self):
        text = 'مين يحل لي واجب رياضيات؟'
        await self.fm._on_raw_new_message(
            raw_update(text, msg_id=self.msg_id), '+BROKEN')
        broken = polling_client([])
        broken.get_entity = AsyncMock(side_effect=TimeoutError('session gap'))
        healthy = polling_client(
            [], chat_entity=group(), sender_entity=user('second_session'))
        self.fm.user_clients = {'+BROKEN': broken, '+HEALTHY': healthy}
        deleted = types.SimpleNamespace(
            deleted_ids=[self.msg_id], chat_id=self.chat_id)

        await self.fm._on_message_deleted(deleted, '+BROKEN')
        await drain_request_tasks(self.fm)

        self.assertEqual(self.fm.bot_client.send_message.call_count, 1)
        self.assertIn(
            'second_session', self.fm.bot_client.send_message.last_args[1])
        broken.get_messages.assert_not_called()
        healthy.get_messages.assert_not_called()
        self.fm.bot_client.delete_messages.assert_not_called()

    async def test_concurrent_raw_only_deletes_resolve_and_publish_once(self):
        text = 'مين يحل لي واجب رياضيات؟'
        await self.fm._on_raw_new_message(
            raw_update(text, msg_id=self.msg_id), '+ACCOUNT_A')
        client = polling_client([])

        async def resolve_entity(entity_id):
            await asyncio.sleep(0.01)
            return group() if entity_id == self.chat_id else user('race_delete')

        client.get_entity = AsyncMock(side_effect=resolve_entity)
        self.fm.user_clients = {'+ACCOUNT_A': client}
        deleted_events = [
            types.SimpleNamespace(deleted_ids=[self.msg_id], chat_id=self.chat_id)
            for _ in range(12)]

        await asyncio.gather(*(
            self.fm._on_message_deleted(event, f'+ACCOUNT_{i}')
            for i, event in enumerate(deleted_events)))
        await drain_request_tasks(self.fm)

        self.assertEqual(self.fm.bot_client.send_message.call_count, 1)
        self.assertEqual(client.get_entity.await_count, 2)
        client.get_messages.assert_not_called()
        self.fm.bot_client.delete_messages.assert_not_called()

    async def test_raw_only_pending_delete_markers_are_bounded(self):
        await self.fm._on_raw_new_message(
            raw_update('مين يحل لي واجب رياضيات؟', msg_id=self.msg_id), '+A')
        client = polling_client(
            [], chat_entity=group(), sender_entity=user('bounded_delete'))
        self.fm.user_clients = {'+A': client}
        self.fm._pending_request_deletes = {
            (self.chat_id, 5000 + i): time.time() for i in range(1000)}
        self.fm._dispatch_request_path = AsyncMock()

        dispatched = await self.fm._dispatch_deleted_request_snapshot(
            self.chat_id, self.msg_id, '+A')

        self.assertTrue(dispatched)
        self.assertEqual(len(self.fm._pending_request_deletes), 1000)
        self.assertIn(self.key, self.fm._pending_request_deletes)
        self.assertNotIn((self.chat_id, 5000), self.fm._pending_request_deletes)
        self.fm._dispatch_request_path.assert_awaited_once()
        client.get_messages.assert_not_called()

    async def test_late_resolved_bot_is_rejected_before_publication(self):
        ev = FakeNewMessageEvent(
            'مين يحل لي واجب رياضيات؟', self.chat_id, self.msg_id,
            chat=group(), sender=None)
        ev.get_sender = AsyncMock(
            return_value=user('late_resolved_bot', is_bot=True))

        await self.fm._on_user_message(ev, '+LATE_BOT')
        await drain_request_tasks(self.fm)

        self.assertEqual(self.fm.bot_client.send_message.call_count, 0)
        ev.get_sender.assert_awaited_once()
        self.assertNotIn(self.key, self.fm._request_capture_snapshots)
        self.fm.bot_client.delete_messages.assert_not_called()

    async def test_reconcile_captures_and_publishes_request_without_link(self):
        text = 'مين يحل لي واجب رياضيات؟'
        msg = polled_message(text, msg_id=self.msg_id)
        msg.chat = group()
        client = polling_client([msg])
        self.fm.user_clients = {'+RECONCILE': client}
        self.fm.message_claim = None  # مخطط SQLite المصغّر بلا processed_at

        await self.fm._reconcile_chat_after_delete_miss(
            self.chat_id, '+RECONCILE')
        await drain_request_tasks(self.fm)

        snap = self.fm._request_capture_snapshots[self.key]
        self.assertEqual(snap['raw_text'], text)
        self.assertTrue(snap['reconcile_seen'])
        self.assertEqual(self.fm.bot_client.send_message.call_count, 1)
        self.assertEqual(self.fm._request_reconcile_rescued, 1)
        self.assertEqual(self.fm._polling_state[self.chat_id], self.msg_id)
        client.get_entity.assert_not_called()
        client.get_messages.assert_awaited_once()
        self.fm.bot_client.delete_messages.assert_not_called()

    async def test_live_and_reconcile_same_message_publish_once(self):
        text = 'مين يحل لي واجب رياضيات؟'
        ev = FakeNewMessageEvent(
            text, self.chat_id, self.msg_id,
            chat=group(), sender=user('live_reconcile_user'))
        await self.fm._on_user_message(ev, '+LIVE')
        await drain_request_tasks(self.fm)
        self.assertEqual(self.fm.bot_client.send_message.call_count, 1)

        msg = polled_message(
            text, msg_id=self.msg_id, sender=user('live_reconcile_user'))
        msg.chat = group()
        client = polling_client([msg])
        self.fm.user_clients = {'+RECONCILE': client}
        await self.fm._reconcile_chat_after_delete_miss(
            self.chat_id, '+RECONCILE')
        await drain_request_tasks(self.fm)

        snap = self.fm._request_capture_snapshots[self.key]
        self.assertTrue(snap['new_message_seen'])
        self.assertTrue(snap['reconcile_seen'])
        self.assertEqual(self.fm.bot_client.send_message.call_count, 1)
        self.fm.bot_client.delete_messages.assert_not_called()

    async def test_reconcile_arriving_during_raw_only_resolution_owns_dispatch(self):
        """سباق حقيقي: reconcile يصل أثناء انتظار كيانات Raw-only.

        النجاح لا يقاس بعدد التنبيهات وحده، لأن dedup قد يخفي دخول المسارين؛
        يجب أن يكون reconcile هو وحده الذي يعبر جسر dispatch.
        """
        text = 'مين يحل لي واجب رياضيات؟'
        await self.fm._on_raw_new_message(
            raw_update(text, msg_id=self.msg_id), '+ACCOUNT_A')
        msg = polled_message(
            text, msg_id=self.msg_id, sender=user('reconcile_race_winner'))
        msg.chat = group()
        client = polling_client([msg])
        resolve_started = asyncio.Event()
        allow_resolve = asyncio.Event()

        async def blocked_resolve(entity_id):
            resolve_started.set()
            await allow_resolve.wait()
            return (group() if entity_id == self.chat_id
                    else user('raw_rescue_must_yield'))

        client.get_entity = AsyncMock(side_effect=blocked_resolve)
        self.fm.user_clients = {'+ACCOUNT_A': client}
        self.fm.message_claim = None  # مخطط SQLite المصغّر بلا processed_at
        dispatch_sources = []
        original_dispatch = self.fm._dispatch_request_path

        async def traced_dispatch(event, *args):
            if getattr(event, '_via_capture_rescue', False):
                dispatch_sources.append('raw_rescue')
            elif getattr(event, '_via_reconcile_net', False):
                dispatch_sources.append('reconcile')
            else:
                dispatch_sources.append('other')
            await original_dispatch(event, *args)

        self.fm._dispatch_request_path = traced_dispatch
        deleted = types.SimpleNamespace(
            deleted_ids=[self.msg_id], chat_id=self.chat_id)
        delete_task = asyncio.create_task(
            self.fm._on_message_deleted(deleted, '+ACCOUNT_A'))
        sends_before_release = 0
        try:
            await asyncio.wait_for(resolve_started.wait(), timeout=0.5)
            await self.fm._reconcile_chat_after_delete_miss(
                self.chat_id, '+ACCOUNT_A')
            await drain_request_tasks(self.fm)
            sends_before_release = self.fm.bot_client.send_message.call_count
        finally:
            # لا نترك مهمة معلقة إذا فشل الجزء التفاعلي من الاختبار.
            allow_resolve.set()
            await asyncio.wait_for(delete_task, timeout=1.0)
        await drain_request_tasks(self.fm)

        snap = self.fm._request_capture_snapshots[self.key]
        self.assertEqual(sends_before_release, 1)
        self.assertEqual(dispatch_sources, ['reconcile'])
        self.assertEqual(self.fm.bot_client.send_message.call_count, 1)
        self.assertEqual(self.fm._request_reconcile_rescued, 1)
        self.assertEqual(getattr(
            self.fm, '_request_capture_rescue_dispatched', 0), 0)
        self.assertFalse(snap['delete_rescue_pending'])
        self.assertFalse(snap['delete_rescue_dispatched'])
        self.assertTrue(snap['raw_seen'])
        self.assertTrue(snap['reconcile_seen'])
        self.assertEqual(client.get_entity.await_count, 2)
        client.get_messages.assert_awaited_once()
        self.fm.bot_client.delete_messages.assert_not_called()

    async def test_reconcile_rejects_broadcast_and_stale_history(self):
        fresh_broadcast = polled_message(
            'مين يحل لي واجب رياضيات؟', msg_id=self.msg_id)
        fresh_broadcast.chat = types.SimpleNamespace(
            title='قناة reconcile', username='reconcile_channel',
            id=self.chat_id, broadcast=True, megagroup=False)
        client = polling_client([fresh_broadcast])
        self.fm.user_clients = {'+RECONCILE': client}
        self.fm.message_claim = None

        await self.fm._reconcile_chat_after_delete_miss(
            self.chat_id, '+RECONCILE')
        await drain_request_tasks(self.fm)
        self.assertEqual(self.fm.bot_client.send_message.call_count, 0)

        self.fm._msg_cache.clear()
        stale_id = self.msg_id + 1
        stale = polled_message(
            'مين يحل لي واجب رياضيات قديم؟', msg_id=stale_id)
        stale.chat = group()
        stale.date = datetime.now(timezone.utc) - timedelta(minutes=16)
        client.get_messages = AsyncMock(return_value=[stale])
        await self.fm._reconcile_chat_after_delete_miss(
            self.chat_id, '+RECONCILE')
        await drain_request_tasks(self.fm)

        self.assertEqual(self.fm.bot_client.send_message.call_count, 0)
        self.assertEqual(self.fm._request_reconcile_stale_skipped, 1)
        self.assertEqual(self.fm._polling_state[self.chat_id], stale_id)
        self.fm.bot_client.delete_messages.assert_not_called()


if __name__ == '__main__':
    unittest.main(verbosity=2)
