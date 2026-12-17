import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class PaperWalletTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["TRILUNAIR_PAPER_DB"] = str(Path(self.tmp.name) / "paper.sqlite")
        from app import paper_wallet as pw

        self.pw = pw
        pw.last_price = lambda symbol: 100.0

    def tearDown(self):
        self.tmp.cleanup()

    def test_opening_balance_is_granted_once(self):
        first = self.pw.get_wallet()
        second = self.pw.get_wallet()
        self.assertEqual(first["cashUsd"], 30)
        self.assertEqual(first["mode"], "PAPER")
        self.assertFalse(first["liveEnabled"])
        self.assertEqual(second["cashUsd"], 30)
        self.assertEqual(sum(1 for row in second["ledger"] if row["kind"] == "OPENING"), 1)

    def test_fund_is_idempotent_and_isolated(self):
        self.pw.fund_wallet(self.pw.FundInput(amountUsd=10, idempotencyKey="fund-key-001"))
        again = self.pw.fund_wallet(self.pw.FundInput(amountUsd=10, idempotencyKey="fund-key-001"))
        other = self.pw.get_wallet("other-user")
        self.assertTrue(again["duplicate"])
        self.assertEqual(again["cashUsd"], 40)
        self.assertEqual(other["cashUsd"], 30)

    def test_buy_sell_partial_and_full(self):
        bought = self.pw.paper_order(self.pw.OrderInput(side="BUY", symbol="BTCUSDT", quoteUsd=10, idempotencyKey="buy-key-0001"))
        fee = round(10 * self.pw.FEE_RATE, 4)
        self.assertEqual(bought["cashUsd"], round(30 - 10 - fee, 4))
        self.assertAlmostEqual(bought["positions"][0]["qty"], 0.1)
        repeat = self.pw.paper_order(self.pw.OrderInput(side="BUY", symbol="BTCUSDT", quoteUsd=10, idempotencyKey="buy-key-0001"))
        self.assertTrue(repeat["duplicate"])
        self.assertEqual(len(repeat["positions"]), 1)
        half = self.pw.paper_order(self.pw.OrderInput(side="SELL", symbol="BTCUSDT", sellPct=0.5, idempotencyKey="sell-half-001"))
        self.assertAlmostEqual(half["positions"][0]["qty"], 0.05)
        closed = self.pw.paper_order(self.pw.OrderInput(side="SELL", symbol="BTCUSDT", sellPct=1, idempotencyKey="sell-all-0001"))
        self.assertEqual(closed["positions"], [])
        self.assertLess(closed["cashUsd"], 30)
        self.assertGreater(closed["feesUsd"], 0)

    def test_rejects_overspend_and_short_sell(self):
        from fastapi import HTTPException

        with self.assertRaises(HTTPException):
            self.pw.paper_order(self.pw.OrderInput(side="BUY", symbol="ETHUSDT", quoteUsd=40, idempotencyKey="buy-too-much1"))
        with self.assertRaises(HTTPException):
            self.pw.paper_order(self.pw.OrderInput(side="SELL", symbol="ETHUSDT", sellPct=1, idempotencyKey="sell-none-001"))
        still = self.pw.get_wallet()
        self.assertEqual(still["cashUsd"], 30)
        self.assertEqual(still["positions"], [])

    def test_signal_log_does_not_invent_accuracy(self):
        saved = self.pw.record_signal(self.pw.SignalInput(
            symbol="BTCUSDT", horizon="1h", source="price-estimate",
            method="آخر إغلاق مقابل متوسط 8 شموع، من دون شموع لاحقة",
            bias="up", price=100, quoteUsd=10, idempotencyKey="signal-key-001",
        ))
        again = self.pw.record_signal(self.pw.SignalInput(
            symbol="BTCUSDT", horizon="1h", source="price-estimate",
            method="آخر إغلاق مقابل متوسط 8 شموع، من دون شموع لاحقة",
            bias="up", price=100, quoteUsd=10, idempotencyKey="signal-key-001",
        ))
        listed = self.pw.list_signals()
        self.assertIsNone(saved["accuracy"])
        self.assertTrue(again["duplicate"])
        self.assertEqual(len(listed["signals"]), 1)
        self.assertIsNone(listed["signals"][0]["accuracy"])


if __name__ == "__main__":
    unittest.main()
