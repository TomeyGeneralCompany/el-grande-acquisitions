"""End-to-end unit tests for El Grande Stock Trader (indicators, guardrails, simulator, Alpaca, UI)."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

OUTREACH_DIR = Path(__file__).resolve().parent.parent
DESK_DIR = OUTREACH_DIR.parent / "integrations" / "all_by_devoll"
for p in (str(OUTREACH_DIR), str(DESK_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)


class TradingTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self._orig_env = dict(os.environ)
        os.environ["OUTLEAD_HOME"] = str(self.tmp / "outreach")
        os.environ["OUTLEAD_ENV_FILE"] = str(self.tmp / "cfg" / "desk.env")
        os.environ["SMTP_EMAIL"] = "owner@tomeygeneral.example"
        os.environ["SMTP_APP_PASSWORD"] = "app-pass-1234"
        os.environ["ACQ_ALERT_EMAIL"] = "owner@tomeygeneral.example"
        os.environ["TRADING_MODE"] = "sim"
        os.environ["TRADING_STRATEGY"] = "momentum_sma"
        os.environ["TRADING_MAX_ORDER_USD"] = "500"
        os.environ["TRADING_MIN_CASH_RESERVE_USD"] = "5000"
        os.environ["TRADING_MAX_POSITIONS"] = "4"
        os.environ["TRADING_MAX_DAILY_ORDERS"] = "5"
        os.environ["TRADING_DAILY_LOSS_LIMIT_PCT"] = "2.0"
        os.environ["TRADING_STOP_LOSS_PCT"] = "5.0"
        os.environ["TRADING_TAKE_PROFIT_PCT"] = "10.0"
        (self.tmp / "outreach").mkdir(parents=True, exist_ok=True)
        (self.tmp / "cfg").mkdir(parents=True, exist_ok=True)

        import config
        from storage import store as base_store
        self._orig_cfg_db = config.DB_PATH
        self._orig_store_db = base_store.DB_PATH
        config.DB_PATH = self.tmp / "outreach" / "leads.db"
        base_store.DB_PATH = config.DB_PATH

        import office_settings
        self._orig_home_cfg = office_settings.HOME_CONFIG
        office_settings.HOME_CONFIG = self.tmp / "cfg" / "desk.env"

    def tearDown(self) -> None:
        import config
        from storage import store as base_store
        import office_settings
        office_settings.HOME_CONFIG = self._orig_home_cfg
        config.DB_PATH = self._orig_cfg_db
        base_store.DB_PATH = self._orig_store_db
        os.environ.clear()
        os.environ.update(self._orig_env)
        if hasattr(config, "reload_runtime_settings"):
            config.reload_runtime_settings()
        self._tmp.cleanup()

    def test_indicators_and_three_strategies(self) -> None:
        from trading import market_data

        # Gentle uptrend with mild pullback so price > SMA20 > SMA50 and RSI in 40..68
        uptrend = [100.0 + i * 0.5 for i in range(45)] + [122.0, 121.0, 122.5, 121.8, 123.0, 122.2, 123.5, 122.8, 124.0, 123.4]
        sig_mom = market_data.evaluate_signal(uptrend, strategy="momentum_sma")
        self.assertEqual(sig_mom["signal"], "BUY")
        self.assertGreater(sig_mom["sma20"], sig_mom["sma50"])

        # Clear downtrend triggers SELL on momentum_sma
        downtrend = [150.0 - i * 0.8 for i in range(55)]
        sig_down = market_data.evaluate_signal(downtrend, strategy="momentum_sma")
        self.assertEqual(sig_down["signal"], "SELL")

        # Oversold dip near SMA50 triggers BUY on mean_reversion_rsi
        dip = [100.0 + i * 0.4 for i in range(42)] + [117.0, 116.5, 116.0, 115.2, 114.6, 114.0, 113.4, 112.9, 112.4, 112.0, 111.5, 111.2, 110.9]
        sig_mr = market_data.evaluate_signal(dip, strategy="mean_reversion_rsi")
        self.assertEqual(sig_mr["signal"], "BUY")
        self.assertLessEqual(sig_mr["rsi14"], 36.0)

        # Dividend DCA buys on non-overbought days
        sig_dca = market_data.evaluate_signal(uptrend, strategy="dividend_dca")
        self.assertEqual(sig_dca["signal"], "BUY")

    def test_hard_risk_guardrails_and_circuit_breaker(self) -> None:
        from trading import engine, store as trading_store

        conn = trading_store.connect()
        try:
            rules = engine.active_rules()
            acct = {"connected": True, "cash": 5200.0, "buying_power": 5200.0, "equity": 25000.0, "day_pl_pct": 0.0}

            # 1. Exceeds max_order_usd ($500)
            ok, reason = engine.check_buy_guardrails(conn, symbol="SPY", notional_usd=750.0, account=acct, positions=[], rules=rules)
            self.assertFalse(ok)
            self.assertIn("Max Position Order", reason)

            # 2. Would breach protected cash reserve floor ($5,000)
            ok2, reason2 = engine.check_buy_guardrails(conn, symbol="SPY", notional_usd=300.0, account=acct, positions=[], rules=rules)
            self.assertFalse(ok2)
            self.assertIn("Cash Reserve Floor", reason2)

            # 3. Daily loss circuit breaker (-2.5% <= -2.0%)
            acct_loss = {"connected": True, "cash": 20000.0, "buying_power": 20000.0, "equity": 24375.0, "day_pl_pct": -2.5}
            ok3, reason3 = engine.check_buy_guardrails(conn, symbol="SPY", notional_usd=250.0, account=acct_loss, positions=[], rules=rules)
            self.assertFalse(ok3)
            self.assertIn("Circuit Breaker", reason3)

            # 4. Max open positions reached (4/4)
            acct_ok = {"connected": True, "cash": 20000.0, "buying_power": 20000.0, "equity": 25000.0, "day_pl_pct": 0.2}
            four_pos = [{"symbol": s} for s in ("SPY", "QQQ", "VOO", "SCHD")]
            ok4, reason4 = engine.check_buy_guardrails(conn, symbol="AAPL", notional_usd=250.0, account=acct_ok, positions=four_pos, rules=rules)
            self.assertFalse(ok4)
            self.assertIn("Max Open Positions", reason4)
        finally:
            conn.close()

    def test_simulator_autopilot_stoploss_alpaca_and_ui(self) -> None:
        from sequencer.mailer import SendResult
        from trading import broker, engine, store as trading_store
        from webui.app import app

        conn = trading_store.connect()
        try:
            # Verify seeded default watchlist & $25k simulator account
            wl = trading_store.list_watchlist(conn)
            self.assertGreaterEqual(len(wl), 6)
            acct0 = broker.get_account(conn, mode="sim")
            self.assertEqual(acct0["equity"], 25000.0)

            # Buy SPY in simulator & test Stop-Loss auto-exit during autopilot tick
            trading_store.sim_buy(conn, "SPY", 500.0, 500.0)  # 1 share @ $500
            # Drop SPY to $460 (-8% <= -5% stop-loss) while AAPL shows clean uptrend BUY
            uptrend_aapl = [100.0 + i * 0.5 for i in range(45)] + [122.0, 121.0, 122.5, 121.8, 123.0, 122.2, 123.5, 122.8, 124.0, 123.4]
            dropped_spy = [500.0] * 50 + [460.0]

            def _fake_closes(sym, client=None):
                if sym == "SPY":
                    return dropped_spy, "nasdaq"
                if sym == "AAPL":
                    return uptrend_aapl, "yahoo"
                return [100.0] * 55, "yahoo"

            os.environ["TRADING_AUTOPILOT_ENABLED"] = "1"
            with patch("trading.market_data.fetch_daily_closes", side_effect=_fake_closes), \
                 patch("sequencer.mailer.send_email", return_value=SendResult(status="sent")) as m_mail:
                tick = engine.run_tick(conn, force=True, ignore_market_hours=True)
                self.assertTrue(tick["ok"])
                self.assertTrue(tick["ran"])
                self.assertGreaterEqual(tick["orders"], 2)  # SELL SPY stop-loss + BUY AAPL
                self.assertTrue(any("SELL SPY" in o and "Stop-Loss" in o for o in tick["order_list"]))
                self.assertTrue(any("BUY AAPL" in o for o in tick["order_list"]))
                self.assertEqual(m_mail.call_count, 1)

            # Verify Alpaca Paper REST routing & symbol-scoped position close
            os.environ["ALPACA_API_KEY"] = "PKTEST12345"
            os.environ["ALPACA_API_SECRET"] = "SECRETTEST12345"
            mock_buy_resp = MagicMock(status_code=200)
            mock_buy_resp.json.return_value = {"id": "alp-ord-1", "status": "accepted", "qty": "2.0", "filled_avg_price": "125.0"}
            with patch("httpx.post", return_value=mock_buy_resp) as m_post:
                ok_b, info_b = broker.submit_notional_buy(conn, "AAPL", 250.0, ref_price=125.0, mode="paper")
                self.assertTrue(ok_b)
                self.assertEqual(info_b["broker_order_id"], "alp-ord-1")
                self.assertIn("paper-api.alpaca.markets/v2/orders", m_post.call_args[0][0])

            mock_cls_resp = MagicMock(status_code=200, text='{"id":"alp-cls-1","status":"accepted"}', headers={"content-type": "application/json"})
            mock_cls_resp.json.return_value = {"id": "alp-cls-1", "status": "accepted", "qty": "2.0"}
            with patch("httpx.delete", return_value=mock_cls_resp) as m_del:
                ok_c, _ = broker.close_position(conn, "AAPL", ref_price=125.0, mode="paper")
                self.assertTrue(ok_c)
                self.assertEqual(m_del.call_count, 1)
                self.assertIn("/v2/positions/AAPL", m_del.call_args[0][0])
                self.assertEqual(m_del.call_args[1]["params"], {"cancel_orders": "true"})
        finally:
            conn.close()

        # Verify Flask /trading UI, settings masking, watchlist API, and /api/acquisitions/companion feed
        client = app.test_client()
        r_set = client.post("/api/trading/settings", json={
            "mode": "sim",
            "strategy": "dividend_dca",
            "max_order_usd": "300",
            "min_cash_reserve_usd": "2000",
            "max_positions": "bad",
            "alpaca_api_key": "PK_HIDDEN_KEY",
            "alpaca_api_secret": "SUPER_SECRET_VALUE",
        })
        self.assertEqual(r_set.status_code, 200)
        self.assertTrue(r_set.get_json()["ok"])

        r_page = client.get("/trading")
        self.assertEqual(r_page.status_code, 200)
        self.assertIn(b"Stock Trader", r_page.data)
        # Never leak saved Alpaca secrets into rendered HTML
        self.assertNotIn(b"SUPER_SECRET_VALUE", r_page.data)
        self.assertNotIn(b"PK_HIDDEN_KEY", r_page.data)

        r_wl = client.post("/api/trading/watchlist", json={"symbol": "VTI", "label": "Total US Market"})
        self.assertEqual(r_wl.status_code, 200)
        self.assertEqual(r_wl.get_json()["symbol"], "VTI")

        r_comp = client.get("/api/acquisitions/companion")
        self.assertEqual(r_comp.status_code, 200)
        comp = r_comp.get_json()
        self.assertTrue(comp["ok"])
        self.assertIn("trading", comp)
        self.assertEqual(comp["trading"]["mode"], "sim")
        self.assertGreater(comp["trading"]["equity"], 20000.0)


if __name__ == "__main__":
    unittest.main()
