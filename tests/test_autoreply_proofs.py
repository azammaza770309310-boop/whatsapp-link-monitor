#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""اختبارات محلية للرد النصي وألبوم الإثبات — بلا Telegram أو شبكة."""

import asyncio
import os
import unittest

from autoreply_engine import AutoReplyEngine
from source_registry import watcher_has_role


class FakeDB:
    def __init__(self, phones, roles=None):
        roles = roles or {}
        self._accounts = [
            {"phone": phone, "role": roles.get(phone, "autoreply")}
            for phone in phones
        ]

    async def get_watchers_by_role(self, role):
        assert role == "autoreply"
        return [
            account for account in self._accounts
            if watcher_has_role(account["role"], role)
        ]


class FakeClient:
    def __init__(self, phone, *, text_error=False, proof_error=False, proof_delay=0):
        self.phone = phone
        self.text_error = text_error
        self.proof_error = proof_error
        self.proof_delay = proof_delay
        self.messages = []
        self.albums = []

    def is_connected(self):
        return True

    async def get_entity(self, target):
        return {"target": target}

    async def send_message(self, entity, text):
        if self.text_error:
            raise RuntimeError("mock text failure")
        self.messages.append((entity, text))
        return {"id": len(self.messages)}

    async def send_file(self, entity, files, caption=""):
        self.albums.append((entity, list(files), caption))
        if self.proof_delay:
            await asyncio.sleep(self.proof_delay)
        if self.proof_error:
            raise RuntimeError("mock proof failure")
        return [{"id": 1}]


class FakeMonitor:
    def __init__(self, clients):
        self.user_clients = {client.phone: client for client in clients}
        self.db = FakeDB([client.phone for client in clients])
        self.floodwait_mgr = None
        self.bot_client = None
        self.config = None
        self.requests_target_channel = 0


class AutoReplyProofTests(unittest.IsolatedAsyncioTestCase):
    def make_engine(self, clients):
        monitor = FakeMonitor(clients)
        engine = AutoReplyEngine(monitor)
        engine.min_interval_s = 30
        engine.proofs_enabled = True
        return engine

    async def test_topic_contact_unique_texts_and_one_album(self):
        clients = [FakeClient(f"+1000000000{i}") for i in range(3)]
        engine = self.make_engine(clients)

        ok = await engine.greet(42, "عميل وهمي", "", 100, 1, "من يسوي بحث")

        self.assertTrue(ok)
        texts = [client.messages[0][1] for client in clients]
        self.assertEqual(len(texts), 3)
        self.assertEqual(len(set(texts)), 3)
        for text in texts:
            self.assertIn("البحث", text)
            self.assertIn("+9677770309310", text)
            self.assertIn("السعر والتفاصيل النهائية", text)
        albums = [album for client in clients for album in client.albums]
        self.assertEqual(len(albums), 1)
        self.assertEqual(len(albums[0][1]), 10)
        self.assertTrue(all(os.path.isfile(path) for path in albums[0][1]))
        self.assertIn("+9677770309310", albums[0][2])
        self.assertEqual(engine.stats["proof_sent"], 1)

    async def test_no_album_when_every_text_fails(self):
        clients = [FakeClient(f"+1000000001{i}", text_error=True) for i in range(2)]
        engine = self.make_engine(clients)

        ok = await engine.greet(43, "عميل وهمي", "", 100, 2, "أحتاج تقرير")

        self.assertFalse(ok)
        self.assertEqual(sum(len(client.albums) for client in clients), 0)
        self.assertEqual(engine.stats["proof_sent"], 0)

    async def test_album_failure_does_not_undo_text_success(self):
        first = FakeClient("+10000000020", proof_error=True)
        second = FakeClient("+10000000021")
        engine = self.make_engine([first, second])

        ok = await engine.greet(44, "عميل وهمي", "", 100, 3, "مشروع تخرج")

        self.assertTrue(ok)
        self.assertEqual(len(first.messages), 1)
        self.assertEqual(len(second.messages), 1)
        self.assertEqual(len(first.albums), 1)
        self.assertEqual(len(second.albums), 0)
        self.assertEqual(engine.stats["sent_total"], 2)
        self.assertEqual(engine.stats["proof_errors"], 1)

    async def test_album_uses_a_successful_text_account_only(self):
        failed = FakeClient("+10000000030", text_error=True)
        successful = FakeClient("+10000000031")
        engine = self.make_engine([failed, successful])

        ok = await engine.greet(45, "عميل وهمي", "", 100, 4, "واجب برمجة")

        self.assertTrue(ok)
        self.assertEqual(len(failed.albums), 0)
        self.assertEqual(len(successful.albums), 1)

    async def test_concurrent_album_calls_are_deduplicated(self):
        client = FakeClient("+10000000040", proof_delay=0.02)
        engine = self.make_engine([client])
        account = {"phone": client.phone, "client": client}

        results = await asyncio.gather(
            engine._send_proof_album(account, 46, "", ""),
            engine._send_proof_album(account, 46, "", ""),
        )

        self.assertEqual(sum(result is True for result in results), 1)
        self.assertEqual(len(client.albums), 1)
        self.assertEqual(engine.stats["proof_skip_dedup"], 1)

    async def test_same_contact_does_not_get_a_second_album_in_cooldown(self):
        clients = [FakeClient(f"+1000000005{i}") for i in range(2)]
        engine = self.make_engine(clients)

        first = await engine.greet(47, "عميل وهمي", "", 100, 5, "عرض تقديمي")
        second = await engine.greet(47, "عميل وهمي", "", 100, 6, "عرض تقديمي")

        self.assertTrue(first)
        self.assertFalse(second)
        self.assertEqual(sum(len(client.albums) for client in clients), 1)

    async def test_dual_role_account_uses_the_same_single_client(self):
        client = FakeClient("+10000000060")
        engine = self.make_engine([client])
        engine._m.db = FakeDB(
            [client.phone], roles={client.phone: "monitor+autoreply"})

        accounts = await engine._autoreply_accounts()

        self.assertEqual(len(accounts), 1)
        self.assertIs(accounts[0]["client"], client)
        self.assertEqual(accounts[0]["phone"], client.phone)
        self.assertEqual(len(engine._m.user_clients), 1)
        self.assertIs(engine._m.user_clients[client.phone], client)

    async def test_all_proof_assets_are_present_and_nonempty(self):
        engine = self.make_engine([])
        files = engine._proof_files()
        self.assertEqual(len(files), 10)
        self.assertEqual(len(set(files)), 10)
        for path in files:
            self.assertTrue(os.path.isfile(path), path)
            self.assertGreater(os.path.getsize(path), 1000, path)


if __name__ == "__main__":
    unittest.main()
