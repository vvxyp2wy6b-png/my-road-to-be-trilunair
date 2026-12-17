"""
اختبارات القبول الشاملة لمحرك الأوامر الموحّد (T1–T13 + Ed25519 + executionReport + WebAuthn + 14d Report).
تدعم التشغيل على PostgreSQL الحقيقي (TRILUNAIR_POSTGRES_DSN) أو SQLite المعزول.
"""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import unittest

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from fastapi import HTTPException
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.database import db_session, init_db, is_postgres_active
from app.single_path_orders import (
    BinanceOrderNotFoundError,
    BinanceRejectedError,
    BinanceTransportUnknownError,
    CreateOrderInput,
    LiveOrTestnetBinanceClient,
    ensure_budget_row,
    ensure_single_path_tables,
    evaluate_position_alerts,
    execute_emergency_halt,
    fail_next_audits,
    fail_next_fill_saves,
    generate_14d_training_report,
    process_execution_report_event,
    reconcile_open_orders_on_startup,
    reconcile_single_order,
    resubscribe_user_data_stream,
    set_binance_client_factory,
    submit_single_path_order,
)


class FaultInjectableBinanceMock:
    """محاكي Binance Spot لاختبار التزامن، حقن الأعطال (-2013/انقطاع الرد)، والتعبئة الجزئية."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.orders_by_cid: dict[str, dict] = {}
        self.trades_by_order: dict[str, list[dict]] = {}
        self.placed_calls: list[dict] = []
        self.canceled_cids: list[str] = []
        self.drop_response_after_exec = False
        self.raise_reject = False
        self.return_2013_on_lookup = False
        self.partial_fill_mode = False
        self.commission_asset = "USDT"
        self.next_order_id = 1000
        self.next_trade_id = 5000
        self.api_restrictions = {
            "enableSpotAndMarginTrading": True,
            "enableWithdrawals": False,
            "enableInternalTransfer": False,
            "enableFutures": False,
            "enableMargin": False,
        }

    def get_exchange_info(self, symbol: str) -> dict:
        return {"symbol": symbol.upper(), "stepSize": 0.001, "minQty": 0.001, "minNotional": 5.0}

    def place_spot_order(self, *, symbol: str, side: str, client_order_id: str, quote_usd=None, quantity=None) -> dict:
        with self.lock:
            self.next_order_id += 1
            oid = str(self.next_order_id)
            if self.raise_reject:
                raise BinanceRejectedError("رفض مؤكد من المحاكي")
            self.placed_calls.append({"symbol": symbol, "side": side, "cid": client_order_id, "quote_usd": quote_usd, "qty": quantity})

            price = 100.0
            if side == "BUY":
                q = float(quote_usd or 10.0)
                if self.partial_fill_mode:
                    exec_q = 0.04
                    cum_q = 4.0
                    status = "PARTIALLY_FILLED"
                else:
                    exec_q = round(q / price, 6)
                    cum_q = q
                    status = "FILLED"
            else:
                exec_q = float(quantity or 0.0)
                cum_q = round(exec_q * price, 4)
                status = "FILLED"

            self.next_trade_id += 1
            tid = str(self.next_trade_id)
            fee = round(cum_q * 0.001, 6)
            fill = {
                "tradeId": tid,
                "price": price,
                "qty": exec_q,
                "quoteQty": cum_q,
                "commission": fee,
                "commissionAsset": self.commission_asset,
            }
            order_rec = {
                "orderId": oid,
                "clientOrderId": client_order_id,
                "symbol": symbol,
                "side": side,
                "status": status,
                "executedQty": str(exec_q),
                "cummulativeQuoteQty": str(cum_q),
                "fills": [fill],
            }
            self.orders_by_cid[client_order_id] = order_rec
            self.trades_by_order[oid] = [fill]

            if self.drop_response_after_exec:
                raise BinanceTransportUnknownError("Simulated network drop AFTER execution")
            return order_rec

    def get_order_by_client_id(self, *, symbol: str, orig_client_order_id: str) -> dict:
        with self.lock:
            if self.return_2013_on_lookup or orig_client_order_id not in self.orders_by_cid:
                raise BinanceOrderNotFoundError("-2013: Order does not exist.")
            return dict(self.orders_by_cid[orig_client_order_id])

    def get_my_trades(self, *, symbol: str, order_id: str | None = None) -> list[dict]:
        with self.lock:
            return list(self.trades_by_order.get(str(order_id), []))

    def cancel_order_by_client_id(self, *, symbol: str, orig_client_order_id: str) -> dict:
        with self.lock:
            self.canceled_cids.append(orig_client_order_id)
            rec = self.orders_by_cid.get(orig_client_order_id, {"orderId": "0", "executedQty": "0", "cummulativeQuoteQty": "0"})
            rec = dict(rec)
            rec["status"] = "CANCELED"
            self.orders_by_cid[orig_client_order_id] = rec
            return rec

    def get_api_restrictions(self) -> dict:
        return dict(self.api_restrictions)

    def get_account_balances(self) -> dict[str, float]:
        return {"USDT": 30.0}

    def start_user_data_stream(self) -> str:
        self.stream_starts = getattr(self, "stream_starts", 0) + 1
        return "listen-key-test"


class TestSinglePathOrders(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        if not is_postgres_active():
            self.db_path = Path(self.tmpdir.name) / "test_sp.db"
            os.environ["TRILUNAIR_DB_PATH"] = str(self.db_path)
        os.environ["TRILUNAIR_MAX_EXPOSURE_USD"] = "30.0"
        os.environ["TRILUNAIR_MAX_ORDER_USD"] = "10.0"
        os.environ["LIVE_MODE"] = "0"
        init_db()
        ensure_single_path_tables()
        with db_session() as conn:
            conn.execute("DELETE FROM order_fills")
            conn.execute("DELETE FROM reservations")
            conn.execute("DELETE FROM order_requests")
            conn.execute("DELETE FROM sp_alerts")
            conn.execute("DELETE FROM sp_positions")
            conn.execute("DELETE FROM account_budget")
            ensure_budget_row(conn, "default", "TEST", initial_available_usd=30.0)
        self.mock = FaultInjectableBinanceMock()
        set_binance_client_factory(lambda _mode: self.mock)

    def tearDown(self) -> None:
        set_binance_client_factory(None)
        self.tmpdir.cleanup()

    def test_t1_t2_t8_buy_sell_half_and_balance_no_gross_gain(self) -> None:
        """T1 + T2 + T8: شراء ثم بيع النصف -> الرصيد قبل - المصروف - الرسوم (بلا ربح متوقع عند الشراء)."""
        res_buy = submit_single_path_order(
            CreateOrderInput(account_id="default", mode="TEST", symbol="SOLUSDT", side="BUY", opportunity_id="opp-1", date_key="2026-12-07", quote_usd=10.0)
        )
        self.assertEqual(res_buy["order"]["status"], "FILLED")
        with db_session() as conn:
            b = dict(conn.execute("SELECT * FROM account_budget WHERE account_id='default' AND mode='TEST'").fetchone())
            pos = dict(conn.execute("SELECT * FROM sp_positions WHERE symbol='SOLUSDT'").fetchone())
        # T8: 30 - 10 - 0.01 (fee) = 19.99 (لا إضافة ربح متوقع)
        self.assertAlmostEqual(b["available_usd"], 19.99, places=2)
        self.assertEqual(pos["version"], 1)

        res_sell = submit_single_path_order(
            CreateOrderInput(account_id="default", mode="TEST", symbol="SOLUSDT", side="SELL", position_id=pos["position_id"], position_version=1, qty=0.05)
        )
        self.assertEqual(res_sell["order"]["status"], "FILLED")
        with db_session() as conn:
            pos2 = dict(conn.execute("SELECT * FROM sp_positions WHERE symbol='SOLUSDT'").fetchone())
            orders_cnt = conn.execute("SELECT COUNT(*) AS c FROM order_requests").fetchone()["c"]
        self.assertAlmostEqual(pos2["qty"], 0.05, places=5)
        self.assertEqual(pos2["version"], 2)
        self.assertEqual(orders_cnt, 2)

    def test_t3_t13_20_concurrent_identical_clicks_single_binance_call(self) -> None:
        """T3 + T13: 20 طلباً متزامناً بنفس المفتاح + انقطاع الرد -> صف واحد ونداء Binance واحد."""
        self.mock.drop_response_after_exec = True

        def _click(_i: int):
            return submit_single_path_order(
                CreateOrderInput(account_id="default", mode="TEST", symbol="BTCUSDT", side="BUY", opportunity_id="opp-concurrent", date_key="2026-12-07", quote_usd=10.0)
            )

        with ThreadPoolExecutor(max_workers=10) as pool:
            list(pool.map(_click, range(20)))

        self.assertEqual(len(self.mock.placed_calls), 1)
        with db_session() as conn:
            cnt = conn.execute("SELECT COUNT(*) AS c FROM order_requests WHERE symbol='BTCUSDT'").fetchone()["c"]
            row = dict(conn.execute("SELECT * FROM order_requests WHERE symbol='BTCUSDT'").fetchone())
        self.assertEqual(cnt, 1)
        self.assertEqual(row["status"], "UNKNOWN")

        rec = reconcile_single_order(row["request_id"])
        self.assertTrue(rec["resolved"])
        self.assertEqual(rec["order"]["status"], "FILLED")
        self.assertEqual(len(self.mock.placed_calls), 1)

    def test_t4_2013_keeps_reservation_and_never_resends(self) -> None:
        """T4 + T4h: استمرار -2013 يبقي الحجز قائماً ولا يطلق أي إعادة إرسال."""
        self.mock.drop_response_after_exec = True
        self.mock.return_2013_on_lookup = True
        res = submit_single_path_order(
            CreateOrderInput(account_id="default", mode="TEST", symbol="ETHUSDT", side="BUY", opportunity_id="opp-2013", date_key="2026-12-07", quote_usd=10.0)
        )
        rid = res["order"]["request_id"]
        rec = reconcile_single_order(rid)
        self.assertFalse(rec["resolved"])
        self.assertEqual(rec["order"]["status"], "UNKNOWN")
        self.assertEqual(len(self.mock.placed_calls), 1)
        with db_session() as conn:
            res_row = dict(conn.execute("SELECT * FROM reservations WHERE request_id=?", (rid,)).fetchone())
        self.assertEqual(res_row["status"], "HELD")

    def test_t4b_two_different_opportunities_with_only_10_usd(self) -> None:
        """T4b: فرصتان مختلفتان معاً والمتاح 10$ فقط -> حجز واحد ينجح والآخر يرفض."""
        with db_session() as conn:
            conn.execute("UPDATE account_budget SET available_usd = 10.5 WHERE account_id='default' AND mode='TEST'")

        def _buy(opp: str):
            try:
                return submit_single_path_order(
                    CreateOrderInput(account_id="default", mode="TEST", symbol="SOLUSDT", side="BUY", opportunity_id=opp, date_key="2026-12-07", quote_usd=10.0)
                )
            except HTTPException as exc:
                return {"error": exc.status_code, "detail": exc.detail}

        with ThreadPoolExecutor(max_workers=2) as pool:
            out = list(pool.map(_buy, ["opp-a", "opp-b"]))

        self.assertEqual(len([x for x in out if "order" in x]), 1)
        self.assertEqual(len([x for x in out if "error" in x]), 1)

    def test_t4c_step_size_and_min_notional_rejection(self) -> None:
        """T4c: بيع دون MIN_NOTIONAL يرفض بوضوح بلا إرسال."""
        submit_single_path_order(
            CreateOrderInput(account_id="default", mode="TEST", symbol="SOLUSDT", side="BUY", opportunity_id="opp-small", date_key="2026-12-07", quote_usd=10.0)
        )
        with db_session() as conn:
            pos = dict(conn.execute("SELECT * FROM sp_positions WHERE symbol='SOLUSDT'").fetchone())
        with self.assertRaises(HTTPException) as ctx:
            submit_single_path_order(
                CreateOrderInput(account_id="default", mode="TEST", symbol="SOLUSDT", side="SELL", position_id=pos["position_id"], position_version=1, qty=0.01)
            )
        self.assertEqual(ctx.exception.status_code, 422)

    def test_t4d_emergency_halt_cancels_only_htb_orders(self) -> None:
        """T4d: زر الطوارئ يوقف الإرسال ويلغي أوامر التطبيق (htb-*) فقط."""
        self.mock.partial_fill_mode = True
        res = submit_single_path_order(
            CreateOrderInput(account_id="default", mode="TEST", symbol="SOLUSDT", side="BUY", opportunity_id="opp-halt", date_key="2026-12-07", quote_usd=10.0)
        )
        cid = res["order"]["client_order_id"]
        halt = execute_emergency_halt("default", "TEST")
        self.assertTrue(halt["halted"])
        self.assertIn(cid, self.mock.canceled_cids)
        with self.assertRaises(HTTPException) as ctx:
            submit_single_path_order(
                CreateOrderInput(account_id="default", mode="TEST", symbol="BTCUSDT", side="BUY", opportunity_id="opp-after-halt", date_key="2026-12-07", quote_usd=10.0)
            )
        self.assertEqual(ctx.exception.status_code, 423)

    def test_t4e_second_click_on_last_10_usd_returns_original_and_422_on_diff_amount(self) -> None:
        """T4e: النقرة الثانية على نفس الفرصة تعيد الحالة الأصلية، ومبلغ مختلف -> 422."""
        with db_session() as conn:
            conn.execute("UPDATE account_budget SET available_usd = 10.5 WHERE account_id='default' AND mode='TEST'")
        r1 = submit_single_path_order(
            CreateOrderInput(account_id="default", mode="TEST", symbol="SOLUSDT", side="BUY", opportunity_id="opp-last10", date_key="2026-12-07", quote_usd=10.0)
        )
        r2 = submit_single_path_order(
            CreateOrderInput(account_id="default", mode="TEST", symbol="SOLUSDT", side="BUY", opportunity_id="opp-last10", date_key="2026-12-07", quote_usd=10.0)
        )
        self.assertTrue(r2["deduplicated"])
        self.assertEqual(r1["order"]["request_id"], r2["order"]["request_id"])
        with self.assertRaises(HTTPException) as ctx:
            submit_single_path_order(
                CreateOrderInput(account_id="default", mode="TEST", symbol="SOLUSDT", side="BUY", opportunity_id="opp-last10", date_key="2026-12-07", quote_usd=8.0)
            )
        self.assertEqual(ctx.exception.status_code, 422)

    def test_t4f_t4g_t6_partial_fill_startup_reconcile_and_execution_report(self) -> None:
        """T4f + T4g + T6 + User Data Stream executionReport + commissionAsset."""
        self.mock.partial_fill_mode = True
        r1 = submit_single_path_order(
            CreateOrderInput(account_id="default", mode="TEST", symbol="SOLUSDT", side="BUY", opportunity_id="opp-part", date_key="2026-12-07", quote_usd=10.0)
        )
        self.assertEqual(r1["order"]["status"], "PARTIALLY_FILLED")
        with db_session() as conn:
            res_row = dict(conn.execute("SELECT * FROM reservations WHERE request_id=?", (r1["order"]["request_id"],)).fetchone())
        self.assertEqual(res_row["status"], "PARTIALLY_CONSUMED")
        self.assertAlmostEqual(res_row["remaining_amount"], 6.011, places=2)

        # User Data Stream executionReport للجزء الثاني بعملة رسوم BNB
        cid = r1["order"]["client_order_id"]
        ev_res = process_execution_report_event(
            {
                "e": "executionReport",
                "c": cid,
                "i": "1001",
                "X": "FILLED",
                "l": "0.06",
                "L": "100.0",
                "z": "0.10",
                "Z": "10.0",
                "n": "0.0001",
                "N": "BNB",
                "t": "99001",
            },
            account_id="default",
            mode="TEST",
        )
        self.assertFalse(ev_res["ignored"])
        self.assertEqual(ev_res["order"]["status"], "FILLED")
        self.assertEqual(ev_res["order"]["fee_asset"], "BNB")

    def test_t5_t7_stale_version_409_and_alerts_no_autosell(self) -> None:
        """T5 + T7: version متغيّر -> 409، وتنبيه عند حد الربح دون إنشاء أي أمر بيع."""
        submit_single_path_order(
            CreateOrderInput(account_id="default", mode="TEST", symbol="SOLUSDT", side="BUY", opportunity_id="opp-v", date_key="2026-12-07", quote_usd=10.0)
        )
        with db_session() as conn:
            pos = dict(conn.execute("SELECT * FROM sp_positions WHERE symbol='SOLUSDT'").fetchone())
        with self.assertRaises(HTTPException) as ctx:
            submit_single_path_order(
                CreateOrderInput(account_id="default", mode="TEST", symbol="SOLUSDT", side="SELL", position_id=pos["position_id"], position_version=99, qty=0.05)
            )
        self.assertEqual(ctx.exception.status_code, 409)
        alerts = evaluate_position_alerts("default", "TEST", {"SOLUSDT": 110.0})
        self.assertEqual(len(alerts), 1)
        self.assertEqual(len(self.mock.placed_calls), 1)

    def test_ed25519_signing_and_0600_permission_check(self) -> None:
        """التحقق من توقيع Ed25519 الحقيقي على الخادم ومنع الصلاحيات غير 0600."""
        priv = Ed25519PrivateKey.generate()
        pub = priv.public_key()
        pem = priv.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
        key_path = Path(self.tmpdir.name) / "ed25519_test.pem"
        key_path.write_bytes(pem)
        os.chmod(key_path, 0o600)

        os.environ["BINANCE_TESTNET_API_KEY"] = "test-ed25519-key-id"
        os.environ["BINANCE_TESTNET_ED25519_PRIVATE_KEY_PATH"] = str(key_path)
        client = LiveOrTestnetBinanceClient("TEST")
        payload = "symbol=SOLUSDT&side=BUY&timestamp=1700000000000"
        sig_b64 = client.sign_payload_ed25519(payload)
        pub.verify(base64.b64decode(sig_b64), payload.encode("ascii"))

        # صلاحيات غير آمنة (0644) يجب أن تُرفض
        os.chmod(key_path, 0o644)
        with self.assertRaises(RuntimeError):
            client.sign_payload_ed25519(payload)

    def test_t9_t10_t11_t12_html_single_path_and_14d_report(self) -> None:
        """T9 + T10 + T11 + T12 + تقرير الـ 14 يوماً."""
        repo = Path(__file__).resolve().parents[2]
        html = (repo / "standalone-preview.html").read_text(encoding="utf-8")
        mobile = (repo / "mobile-cockpit.html").read_text(encoding="utf-8")
        self.assertEqual(html, mobile)
        self.assertNotIn("checkManagedAutoSells", html)
        self.assertNotIn("executeAutoSellPosition", html)
        self.assertNotIn("grossGain", html)
        self.assertNotRegex(html, r'onclick="[^"]*ui\.executeEliteDeal')
        self.assertIn("window.__spDelegationBound", html)
        self.assertIn("window.feeds", html)
        self.assertIn("Cairo", html)
        self.assertIn("const INITIAL_DAILY_TRADES = [];", html)

        rep = generate_14d_training_report("default")
        self.assertFalse(rep["fixturesUsed"])
        self.assertTrue(rep["binanceTestnet"]["insufficientData"])
        self.assertEqual(rep["sampleCount"], 0)
        self.assertIn("nightlySuggestions", rep)
        self.assertFalse(rep["agentCalibration"]["available"])

    def test_daily_loss_warn_pause_and_halt(self) -> None:
        with db_session() as conn:
            conn.execute("UPDATE account_budget SET daily_loss_usd = 0.45 WHERE account_id='default' AND mode='TEST'")
        warned = submit_single_path_order(
            CreateOrderInput(account_id="default", mode="TEST", symbol="SOLUSDT", side="BUY", opportunity_id="opp-warn", date_key="2026-12-08", quote_usd=10.0)
        )
        self.assertEqual(warned["order"]["status"], "FILLED")
        self.assertIn("1.5%", warned["lossWarning"])

        with db_session() as conn:
            conn.execute("UPDATE account_budget SET daily_loss_usd = 0.75 WHERE account_id='default' AND mode='TEST'")
        with self.assertRaises(HTTPException) as pause:
            submit_single_path_order(
                CreateOrderInput(account_id="default", mode="TEST", symbol="ETHUSDT", side="BUY", opportunity_id="opp-pause", date_key="2026-12-08", quote_usd=10.0)
            )
        self.assertEqual(pause.exception.status_code, 403)
        self.assertIn("2.5%", str(pause.exception.detail))

        with db_session() as conn:
            conn.execute("UPDATE account_budget SET daily_loss_usd = 0.90 WHERE account_id='default' AND mode='TEST'")
        with self.assertRaises(HTTPException) as halted:
            submit_single_path_order(
                CreateOrderInput(account_id="default", mode="TEST", symbol="BTCUSDT", side="BUY", opportunity_id="opp-halt-loss", date_key="2026-12-08", quote_usd=10.0)
            )
        self.assertEqual(halted.exception.status_code, 403)
        self.assertIn("3%", str(halted.exception.detail))

    def test_confirmed_reject_releases_but_ambiguous_and_save_failure_keep_reservation(self) -> None:
        self.mock.raise_reject = True
        rejected = submit_single_path_order(
            CreateOrderInput(account_id="default", mode="TEST", symbol="SOLUSDT", side="BUY", opportunity_id="opp-rej", date_key="2026-12-08", quote_usd=10.0)
        )
        self.assertEqual(rejected["order"]["status"], "REJECTED")
        with db_session() as conn:
            budget = dict(conn.execute("SELECT * FROM account_budget WHERE mode='TEST'").fetchone())
        self.assertAlmostEqual(budget["reserved_usd"], 0.0, places=4)

        self.mock.raise_reject = False
        self.mock.drop_response_after_exec = False
        fail_next_fill_saves(1)
        saved_unknown = submit_single_path_order(
            CreateOrderInput(account_id="default", mode="TEST", symbol="ETHUSDT", side="BUY", opportunity_id="opp-save-fail", date_key="2026-12-08", quote_usd=10.0)
        )
        self.assertEqual(saved_unknown["order"]["status"], "UNKNOWN")
        self.assertTrue(saved_unknown["verifying"])
        self.assertEqual(len(self.mock.placed_calls), 1)
        again = submit_single_path_order(
            CreateOrderInput(account_id="default", mode="TEST", symbol="ETHUSDT", side="BUY", opportunity_id="opp-save-fail", date_key="2026-12-08", quote_usd=10.0)
        )
        self.assertTrue(again["deduplicated"])
        self.assertEqual(len(self.mock.placed_calls), 1)

    def test_audit_failure_keeps_filled_status(self) -> None:
        fail_next_audits(3)
        done = submit_single_path_order(
            CreateOrderInput(account_id="default", mode="TEST", symbol="SOLUSDT", side="BUY", opportunity_id="opp-audit", date_key="2026-12-08", quote_usd=10.0)
        )
        self.assertEqual(done["order"]["status"], "FILLED")
        self.assertTrue(done["auditPending"])

    def test_startup_resumes_created_order_once(self) -> None:
        now = "2026-12-08T00:00:00Z"
        with db_session() as conn:
            conn.execute(
                """
                INSERT INTO order_requests (
                    request_id, account_id, mode, idempotency_key, client_order_id,
                    opportunity_id, position_id, symbol, side, quote_usd, qty, status, created_at, updated_at
                ) VALUES ('req-created', 'default', 'TEST', 'idem-created', 'htb-SOLUSDT-B-created0001',
                          'opp-created', '', 'SOLUSDT', 'BUY', 10.0, 0.0, 'CREATED', ?, ?)
                """,
                (now, now),
            )
            conn.execute(
                """
                INSERT INTO reservations (
                    request_id, account_id, mode, symbol, side, reserved_amount,
                    consumed_amount, remaining_amount, fee_reserve_usd, status, updated_at
                ) VALUES ('req-created', 'default', 'TEST', 'SOLUSDT', 'BUY', 10.015, 0, 10.015, 0.015, 'HELD', ?)
                """,
                (now,),
            )
            conn.execute("UPDATE account_budget SET reserved_usd = 10.015 WHERE account_id='default' AND mode='TEST'")
        out = reconcile_open_orders_on_startup()
        self.assertEqual(len(self.mock.placed_calls), 1)
        self.assertEqual(out["results"][0]["order"]["status"], "FILLED")
        again = reconcile_open_orders_on_startup()
        self.assertEqual(len(self.mock.placed_calls), 1)
        self.assertEqual(again["checked"], 0)

    def test_user_stream_resubscribe_and_emergency_includes_inflight(self) -> None:
        stream = resubscribe_user_data_stream("TEST")
        self.assertTrue(stream["resubscribed"])
        self.assertEqual(stream["listenKey"], "listen-key-test")
        self.mock.partial_fill_mode = True
        res = submit_single_path_order(
            CreateOrderInput(account_id="default", mode="TEST", symbol="SOLUSDT", side="BUY", opportunity_id="opp-inflight", date_key="2026-12-08", quote_usd=10.0)
        )
        with db_session() as conn:
            conn.execute("UPDATE order_requests SET status='SENDING' WHERE request_id=?", (res["order"]["request_id"],))
        halt = execute_emergency_halt("default", "TEST")
        self.assertTrue(halt["halted"])
        self.assertIn(res["order"]["client_order_id"], self.mock.canceled_cids)

    def test_api_session_binds_account_and_live_arm_requires_purpose(self) -> None:
        os.environ["TRILUNAIR_SESSION_SECRET"] = "unit-test-session-secret-value"
        os.environ["TRILUNAIR_ACTIVE_MODE"] = "TEST"
        os.environ["LIVE_MODE"] = "1"
        from fastapi.testclient import TestClient
        from app.main import app
        from app.security import create_admin_session
        from app.webauthn_passkeys import create_step_up_token

        session = create_admin_session("OWNER_DR_MAJOOD")
        headers = {"Authorization": f"Bearer {session['sessionToken']}"}
        client = TestClient(app)
        bad = client.post("/api/mode/arm-live", headers=headers)
        self.assertEqual(bad.status_code, 403)
        wrong = create_step_up_token("WEBAUTHN_PASSKEY", purpose="OTHER", session_jti=session["jti"])
        rejected = client.post(
            "/api/mode/arm-live",
            headers={**headers, "X-WebAuthn-Step-Up": wrong["stepUpToken"]},
        )
        self.assertEqual(rejected.status_code, 403)
        with db_session() as conn:
            armed = conn.execute("SELECT live_armed FROM account_budget WHERE mode='LIVE'").fetchone()
        self.assertTrue(armed is None or int(dict(armed)["live_armed"]) == 0)

        good = create_step_up_token("WEBAUTHN_PASSKEY", purpose="LIVE_ARM", session_jti=session["jti"])
        armed_ok = client.post(
            "/api/mode/arm-live",
            headers={**headers, "X-WebAuthn-Step-Up": good["stepUpToken"]},
        )
        self.assertEqual(armed_ok.status_code, 200, armed_ok.text)
        self.assertTrue(armed_ok.json()["liveArmed"])

        body = {
            "account_id": "laptop",
            "mode": "LIVE",
            "symbol": "SOLUSDT",
            "side": "BUY",
            "opportunity_id": "opp-shared",
            "date_key": "2026-12-08",
            "quote_usd": 10,
        }
        first = client.post("/api/orders", headers=headers, json=body)
        second_body = {**body, "account_id": "phone", "mode": "TEST"}
        second = client.post("/api/orders", headers=headers, json=second_body)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertTrue(second.json()["deduplicated"])
        self.assertEqual(first.json()["order"]["request_id"], second.json()["order"]["request_id"])
        self.assertEqual(first.json()["order"]["account_id"], "default")
        self.assertEqual(first.json()["order"]["mode"], "TEST")
        clash = client.post("/api/orders", headers=headers, json={**body, "quote_usd": 8})
        self.assertEqual(clash.status_code, 422)


if __name__ == "__main__":
    unittest.main(verbosity=2)
