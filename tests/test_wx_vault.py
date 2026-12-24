#!/usr/bin/env python3
"""Unit tests for wx_vault.py (no real WeChat data required)."""

from __future__ import annotations

import sys
import unittest
from datetime import datetime
from decimal import Decimal
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SKILL_DIR / "scripts"))

import message_display  # noqa: E402
import wx_vault  # noqa: E402


class TestTimeParsing(unittest.TestCase):
    def test_unix_seconds(self) -> None:
        self.assertEqual(wx_vault.parse_time("1772600000"), 1772600000)

    def test_relative_times(self) -> None:
        now = int(datetime.now().timestamp())
        ts = wx_vault.parse_time("2h")
        self.assertIsNotNone(ts)
        self.assertAlmostEqual(now - ts, 7200, delta=5)

    def test_date_start_and_end_of_day(self) -> None:
        start = datetime.fromtimestamp(wx_vault.parse_time("2026-12-01"))
        end = datetime.fromtimestamp(wx_vault.parse_time("2026-12-01", end_of_day=True))
        self.assertEqual((start.hour, start.minute, start.second), (0, 0, 0))
        self.assertEqual((end.hour, end.minute, end.second), (23, 59, 59))


class TestMessageSafetyAndIdentifiers(unittest.TestCase):
    def test_default_keeps_identifiers_masks_secrets(self) -> None:
        sample = {"username": "wxid_demo123", "token": "super_secret", "text": "hello"}
        out = message_display.public_value(sample, include_identifiers=True)
        self.assertEqual(out["username"], "wxid_demo123")
        self.assertEqual(out["token"], message_display.HIDDEN)
        self.assertEqual(out["text"], "hello")

    def test_redact_mode_hides_identifiers(self) -> None:
        sample = {"username": "wxid_demo123", "text": "ping wxid_other456"}
        out = message_display.public_value(sample, include_identifiers=False)
        self.assertEqual(out["username"], message_display.HIDDEN_ID)
        self.assertNotIn("wxid_other456", out["text"])

    def test_xxe_rejected_in_favorites_and_moments(self) -> None:
        xxe = "<!DOCTYPE foo [<!ENTITY xxe SYSTEM 'file:///etc/passwd'>]><favitem><desc>&xxe;</desc></favitem>"
        self.assertIn("安全跳过", wx_vault.parse_favorite(xxe, 1))
        self.assertIn("安全跳过", wx_vault.parse_moment(xxe, "1", "wxid_a")["content"])

    def test_format_message_content_and_transfer_fields(self) -> None:
        transfer_xml = (
            "<msg><appmsg><type>2000</type><wcpayinfo>"
            "<paysubtype>1</paysubtype><transferid>tx_001</transferid>"
            "<payer_username>wxid_payer</payer_username><receiver_username>wxid_recv</receiver_username>"
            "<feedesc>￥88.00</feedesc><pay_memo>聚餐AA</pay_memo><invalidtime>1800000000</invalidtime>"
            "</wcpayinfo></appmsg></msg>"
        )
        fields = message_display.transfer_fields(transfer_xml)
        self.assertIsNotNone(fields)
        self.assertEqual(fields["transferid"], "tx_001")
        self.assertEqual(fields["feedesc"], "￥88.00")
        rendered = message_display.format_message_content((2000 << 32) | 49, transfer_xml)
        self.assertIn("￥88.00", rendered)
        self.assertIn("聚餐AA", rendered)

        link_xml = "<msg><appmsg><type>5</type><title>测试文章</title></appmsg></msg>"
        self.assertEqual(message_display.format_message_content(49, link_xml), "[链接] 测试文章")

        xxe_msg = "<!DOCTYPE x [<!ENTITY e SYSTEM 'file:///etc/passwd'>]><msg><appmsg><title>&e;</title></appmsg></msg>"
        self.assertEqual(message_display.format_message_content(49, xxe_msg), "[链接/文件]")

    def test_extract_image_md5_and_priority(self) -> None:
        import tempfile
        from group_image_media import AttachmentFinder, extract_image_md5

        md5 = "0123456789abcdef0123456789abcdef"
        self.assertEqual(extract_image_md5(b"\x0a\x20" + md5.upper().encode() + b"\x10\x01"), md5)
        self.assertIsNone(extract_image_md5(b"no-hash-here"))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            import hashlib
            chat = "12345678901@chatroom"
            img_dir = root / hashlib.md5(chat.encode()).hexdigest() / "2026-12" / "Img"
            img_dir.mkdir(parents=True)
            (img_dir / f"{md5}_t.dat").write_bytes(b"t")
            (img_dir / f"{md5}_h.dat").write_bytes(b"h")
            (img_dir / f"{md5}.dat").write_bytes(b"orig")
            finder = AttachmentFinder(root)
            found = finder.find(chat, md5)
            self.assertEqual([p.name for p in found], [f"{md5}.dat", f"{md5}_h.dat", f"{md5}_t.dat"])


class TestTransfersAndPending(unittest.TestCase):
    def test_transfer_money_multi_currency(self) -> None:
        self.assertEqual(wx_vault.transfer_money("￥1,234.50"), (Decimal("1234.50"), "CNY"))
        self.assertEqual(wx_vault.transfer_money("USD 99.00"), (Decimal("99.00"), "USD"))
        self.assertEqual(wx_vault.transfer_money("HK$200"), (Decimal("200"), "HKD"))
        self.assertEqual(wx_vault.transfer_money("JPY 100.5"), (None, None))
        self.assertEqual(wx_vault.transfer_money("unknown"), (None, None))

    def test_low_signal_detection(self) -> None:
        ack = [{"base": 1, "sub": 0, "body": "收到！"}]
        self.assertTrue(wx_vault.low_signal(ack))
        real = [{"base": 1, "sub": 0, "body": "明天下午三点开会吗"}]
        self.assertFalse(wx_vault.low_signal(real))

    def test_pending_window_caps_at_14_days(self) -> None:
        until = 1_800_000_000
        since, how = wx_vault.pending_window("30d", until, {})
        self.assertEqual(since, until - 14 * 86400)
        self.assertIn("截断", how)

    def test_type_labels(self) -> None:
        self.assertEqual(wx_vault.type_label((2000 << 32) | 49), "转账")
        self.assertEqual(wx_vault.type_label((57 << 32) | 49), "引用")
        self.assertEqual(wx_vault.type_label(1), "文本")

    def test_attachment_finder_find_signature(self) -> None:
        import tempfile
        from group_image_media import AttachmentFinder

        with tempfile.TemporaryDirectory() as td:
            finder = AttachmentFinder(Path(td))
            self.assertEqual(finder.find("12345678901@chatroom", "0" * 32), [])
            self.assertEqual(finder.gaps, [])

    def test_maybe_refresh_auto_and_skip(self) -> None:
        from unittest import mock

        ctx = {"account_dir": "wxid_test_0001", "db_storage": Path("/tmp/none"), "source_db_storage": Path("/tmp/src")}
        stale_info = {"is_stale": True, "source_db_storage": "/tmp/src", "stale_dbs": [{"db": "session/session.db"}], "gaps": []}
        fresh_info = {"is_stale": False, "source_db_storage": "/tmp/src", "stale_dbs": [], "gaps": []}

        # Auto-refreshes when stale
        with mock.patch.object(wx_vault, "check_freshness", return_value=stale_info), mock.patch.object(
            wx_vault, "run_incremental_refresh", return_value={"ok": True}
        ) as m_ref:
            wx_vault.maybe_refresh(ctx, False, no_refresh=False)
            m_ref.assert_called_once_with(ctx)

        # Skips when fresh
        with mock.patch.object(wx_vault, "check_freshness", return_value=fresh_info), mock.patch.object(
            wx_vault, "run_incremental_refresh", return_value={"ok": True}
        ) as m_ref:
            wx_vault.maybe_refresh(ctx, False, no_refresh=False)
            m_ref.assert_not_called()

        # Skips when --no-refresh
        with mock.patch.object(wx_vault, "check_freshness", return_value=stale_info), mock.patch.object(
            wx_vault, "run_incremental_refresh", return_value={"ok": True}
        ) as m_ref:
            wx_vault.maybe_refresh(ctx, False, no_refresh=True)
            m_ref.assert_not_called()

    def test_session_rows_skips_placeholder(self) -> None:
        import sqlite3, tempfile

        with tempfile.TemporaryDirectory() as td:
            sess_dir = Path(td) / "session"
            sess_dir.mkdir()
            con = sqlite3.connect(sess_dir / "session.db")
            con.execute(
                "CREATE TABLE SessionTable (username TEXT, unread_count INT, summary TEXT, "
                "last_timestamp INT, sort_timestamp INT, is_hidden INT)"
            )
            con.executemany(
                "INSERT INTO SessionTable VALUES (?, ?, ?, ?, ?, ?)",
                [
                    ("@placeholder_foldgroup", 15, "hi", 200, 200, 0),
                    ("wxid_real", 3, "hello", 100, 100, 0),
                ],
            )
            con.commit()
            con.close()
            rows = wx_vault.session_rows(Path(td), {}, only_unread=True)
            self.assertEqual([r["username"] for r in rows], ["wxid_real"])

    def test_moments_keyword_filters_parsed_text_not_xml_tags(self) -> None:
        import sqlite3, tempfile
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "sns").mkdir()
            (root / "contact").mkdir()
            con_c = sqlite3.connect(root / "contact/contact.db")
            con_c.execute("CREATE TABLE contact (id INT, username TEXT, nick_name TEXT, remark TEXT, alias TEXT)")
            con_c.execute("INSERT INTO contact VALUES (1, 'wxid_friend', 'Alice', '', '')")
            con_c.commit()
            con_c.close()

            con = sqlite3.connect(root / "sns/sns.db")
            con.execute("CREATE TABLE SnsTimeLine (tid INT, user_name TEXT, content TEXT)")
            xml_no_ai = (
                "<SnsDataItem><TimelineObject><createTime>1797683900</createTime>"
                "<contentDesc>今天吃火锅</contentDesc></TimelineObject></SnsDataItem>"
            )
            xml_with_ai = (
                "<SnsDataItem><TimelineObject><createTime>1797683800</createTime>"
                "<contentDesc>聊聊 AI Agent</contentDesc></TimelineObject></SnsDataItem>"
            )
            con.executemany(
                "INSERT INTO SnsTimeLine VALUES (?, ?, ?)",
                [(-100, "wxid_friend", xml_no_ai), (-200, "wxid_friend", xml_with_ai)],
            )
            con.commit()
            con.close()

            ctx = {"account_dir": "wxid_t_0001", "db_storage": root, "source_db_storage": None}
            ns = mock.MagicMock(
                account=None, refresh=False, no_refresh=True,
                name=None, username=None, keyword="AI", since=None, until=None, limit=10, format="json",
            )
            ns.name = None
            captured = {}
            with mock.patch.object(wx_vault, "resolve_account_context", return_value=ctx), mock.patch.object(
                wx_vault, "output", side_effect=lambda d, fmt, render=None: captured.update(d)
            ):
                wx_vault.command_moments(ns)
            self.assertEqual(captured["count"], 1)
            self.assertIn("AI Agent", captured["moments"][0]["content"])

    def test_fetch_uses_sort_seq_index_when_available(self) -> None:
        import sqlite3, tempfile

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "contact").mkdir()
            (root / "message").mkdir()
            con_c = sqlite3.connect(root / "contact/contact.db")
            con_c.execute("CREATE TABLE contact (id INT, username TEXT, nick_name TEXT, remark TEXT, alias TEXT)")
            con_c.execute("INSERT INTO contact VALUES (1, 'wxid_demo', 'Demo', '', '')")
            con_c.commit()
            con_c.close()

            tbl = wx_vault.message_table("wxid_demo")
            con_m = sqlite3.connect(root / "message/message_0.db")
            con_m.execute(
                f"CREATE TABLE [{tbl}] (local_id INT, server_id INT, local_type INT, sort_seq INT, "
                "real_sender_id INT, create_time INT, message_content TEXT, compress_content TEXT, "
                "WCDB_CT_message_content INT, source TEXT, WCDB_CT_source INT)"
            )
            con_m.execute(f"CREATE INDEX [{tbl}_SORTSEQ] ON [{tbl}](sort_seq)")
            con_m.execute("CREATE TABLE Name2Id (user_name TEXT)")
            con_m.execute("INSERT INTO Name2Id VALUES ('wxid_demo')")
            con_m.executemany(
                f"INSERT INTO [{tbl}] VALUES (?, ?, 1, ?, 1, ?, ?, NULL, 0, '', 0)",
                [
                    (1, 101, 1797000100000, 1797000100, "older"),
                    (2, 102, 1797000200000, 1797000200, "newer"),
                ],
            )
            con_m.commit()
            con_m.close()

            ctx = {"account_dir": "wxid_t_0001", "db_storage": root, "source_db_storage": None}
            scan = wx_vault.VaultScan(ctx)
            try:
                rows = scan.fetch("wxid_demo", start=1797000150, end=1797000250)
                self.assertEqual([r["body"] for r in rows], ["newer"])
            finally:
                scan.close()


if __name__ == "__main__":
    unittest.main()
