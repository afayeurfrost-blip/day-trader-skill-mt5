import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from types import SimpleNamespace as NS

from _load import load, ROOT, FIX

bridge = load("trader-broker", "mt5_bridge")
ticket = bridge.ticket

ORDERS_PATH = os.path.join(FIX, "trader-risk", "orders-tsla.json")
NOW = "2026-10-19 10:15"
TODAY = "2026-10-19"


class FakeMT5(object):
    """Just enough of the MetaTrader5 package: one account, one symbol, positions."""
    POSITION_TYPE_BUY, POSITION_TYPE_SELL = 0, 1

    def __init__(self, trade_mode=0, calc_mode=32, contract=1.0, step=1.0, ask=364.20, bid=364.10,
                 positions=(), check_retcode=0, send_retcode=10009):
        self.acct = NS(login=1234, server="Demo-Server", trade_mode=trade_mode, balance=5000.0, equity=5000.0,
                       currency="USD", leverage=1, margin_mode=2)
        self.info = NS(visible=True, trade_calc_mode=calc_mode, trade_contract_size=contract, volume_min=step,
                       volume_max=1000.0, volume_step=step, filling_mode=1)
        self.tick = NS(ask=ask, bid=bid)
        self.positions = list(positions)
        self.check_retcode, self.send_retcode = check_retcode, send_retcode
        self.sent, self.checked = [], []

    def initialize(self, **kw):
        return True

    def shutdown(self):
        pass

    def last_error(self):
        return (1, "fake")

    def terminal_info(self):
        return NS(trade_allowed=True)

    def account_info(self):
        return self.acct

    def symbol_info(self, name):
        return self.info if name in ("TSLA", "TSLA.US") else None

    def symbol_select(self, name, on):
        return True

    def symbol_info_tick(self, name):
        return self.tick

    def positions_get(self, symbol=None):
        return tuple(self.positions)

    def order_check(self, req):
        self.checked.append(req)
        return NS(retcode=self.check_retcode, comment="checked")

    def order_send(self, req):
        self.sent.append(req)
        return NS(retcode=self.send_retcode, order=555 + len(self.sent), volume=req["volume"],
                  price=req["price"], comment="done")


class Bridge(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.cfg = {"broker": "mt5", "paper": True, "budget": 5000, "max_loss_per_trade_usd": 50,
                    "require_stop": True}
        with open(ORDERS_PATH) as fh:
            self.order = json.load(fh)["orders"][0]
        self.write_orders([self.order])

    def tearDown(self):
        bridge.mt5 = None
        shutil.rmtree(self.dir)

    def p(self, name):
        return os.path.join(self.dir, name)

    def write(self, name, data):
        with open(self.p(name), "w") as fh:
            json.dump(data, fh)

    def write_orders(self, orders, approved=True):
        self.write("orders.json", {"orders": orders})
        fps = [ticket.fingerprint(o) for o in orders]
        self.write("risk.json", {"date": TODAY, "results": [{"fingerprint": fp, "verdict": "PASS"} for fp in fps]})
        recs = []
        if approved:
            for o, fp in zip(orders, fps):
                recs.append({"at": TODAY + "T10:15:00-04:00", "date": TODAY, "index": 1, "fingerprint": fp,
                             "symbol": o["symbol"], "side": o["side"], "qty": o.get("qty"), "kind": "entry",
                             "plain": ticket.plain(o), "status": "approved"})
        self.write("broker.json", {"orders": recs})

    def send(self, fake, *extra):
        self.write("config.json", self.cfg)
        bridge.mt5 = fake
        argv = ["send", "--index", "1", "--orders", self.p("orders.json"), "--config", self.p("config.json"),
                "--risk", self.p("risk.json"), "--state", self.p("broker.json"),
                "--portfolio", self.p("portfolio.json"), "--now", NOW] + list(extra)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = bridge.main(argv)
        return code, out.getvalue(), err.getvalue()

    def state(self):
        with open(self.p("broker.json")) as fh:
            return json.load(fh)["orders"]

    def test_sends_the_approved_bracket_and_records_it(self):
        fake = FakeMT5()
        code, out, err = self.send(fake)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(fake.sent), 1)
        req = fake.sent[0]
        self.assertEqual((req["symbol"], req["volume"], req["sl"], req["tp"]), ("TSLA", 8.0, 358.32, 370.04))
        self.assertEqual(req["type"], 0)
        last = self.state()[-2:]
        self.assertEqual([r["status"] for r in last], ["placed", "filled"])
        self.assertEqual(last[0]["broker_order_id"], "556")
        with open(self.p("portfolio.json")) as fh:
            pf = json.load(fh)
        self.assertEqual(pf["positions"][0]["shares"], 8.0)

    def test_never_twice(self):
        self.send(FakeMT5())
        fake = FakeMT5()
        code, out, err = self.send(fake)
        self.assertEqual(code, 1)
        self.assertIn("already placed", err)
        self.assertEqual(fake.sent, [])

    def test_no_yes_no_order(self):
        self.write_orders([self.order], approved=False)
        fake = FakeMT5()
        code, out, err = self.send(fake)
        self.assertEqual(code, 1)
        self.assertIn("no yes is recorded", err)
        self.assertEqual(fake.sent, [])

    def test_broker_must_be_mt5(self):
        self.cfg["broker"] = "alpaca"
        fake = FakeMT5()
        self.assertEqual(self.send(fake)[0], 1)
        self.assertEqual(fake.sent, [])

    def test_paper_means_a_demo_account(self):
        fake = FakeMT5(trade_mode=2)
        code, out, err = self.send(fake)
        self.assertEqual(code, 1)
        self.assertIn("REAL", err)
        self.assertEqual(fake.sent, [])

    def test_real_account_needs_live(self):
        self.cfg["paper"] = False
        fake = FakeMT5(trade_mode=2)
        code, out, err = self.send(fake)
        self.assertEqual(code, 1)
        self.assertIn("--live", err)
        self.assertEqual(fake.sent, [])
        self.assertEqual(self.send(FakeMT5(trade_mode=2), "--live")[0], 0)

    def test_cfd_needs_the_users_opt_in(self):
        fake = FakeMT5(calc_mode=2)
        code, out, err = self.send(fake)
        self.assertEqual(code, 1)
        self.assertIn("mt5_allow_cfd", err)
        self.cfg["mt5_allow_cfd"] = True
        self.assertEqual(self.send(FakeMT5(calc_mode=2))[0], 0)

    def test_lots_are_never_rounded(self):
        fake = FakeMT5(contract=10.0, step=1.0)  # 8 shares = 0.8 lots, not a step of 1
        code, out, err = self.send(fake)
        self.assertEqual(code, 1)
        self.assertIn("not a whole", err)
        self.assertEqual(self.send(FakeMT5(contract=10.0, step=0.1))[0], 0)

    def test_loss_at_the_stop_is_checked_from_the_live_price(self):
        fake = FakeMT5(ask=365.00)  # 8 x (365.00 - 358.32) = 53.44 > 50
        code, out, err = self.send(fake)
        self.assertEqual(code, 1)
        self.assertIn("over your max", err)
        self.assertEqual(fake.sent, [])

    def test_stale_plan_is_refused(self):
        fake = FakeMT5(ask=357.00)
        code, out, err = self.send(fake)
        self.assertEqual(code, 1)
        self.assertIn("not below the price", err)

    def test_dry_run_sends_nothing(self):
        fake = FakeMT5()
        code, out, err = self.send(fake, "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(fake.checked), 1)
        self.assertEqual(fake.sent, [])
        self.assertEqual(self.state()[-1]["status"], "approved")

    def test_order_check_refusal_stops_it(self):
        fake = FakeMT5(check_retcode=10019)
        self.assertEqual(self.send(fake)[0], 1)
        self.assertEqual(fake.sent, [])

    def test_failed_send_is_recorded(self):
        fake = FakeMT5(send_retcode=10006)
        code, out, err = self.send(fake)
        self.assertEqual(code, 1)
        self.assertEqual(self.state()[-1]["status"], "failed")

    def test_a_sell_closes_held_positions_only(self):
        sell = {"symbol": "TSLA", "side": "sell", "qty": "8", "type": "market", "time_in_force": "day"}
        self.write_orders([sell])
        fake = FakeMT5(positions=[NS(ticket=7, type=0, volume=5.0, time=1, symbol="TSLA"),
                                  NS(ticket=9, type=0, volume=5.0, time=2, symbol="TSLA")])
        self.write("portfolio.json", {"cash": 0, "positions": [{"ticker": "TSLA", "shares": 8.0,
                                                               "lots": [{"date": TODAY, "shares": 8.0,
                                                                         "cost": 2913.6}]}]})
        code, out, err = self.send(fake)
        self.assertEqual(code, 0, err)
        self.assertEqual([(r["position"], r["volume"], r["type"]) for r in fake.sent], [(7, 5.0, 1), (9, 3.0, 1)])

    def test_never_sells_short(self):
        sell = {"symbol": "TSLA", "side": "sell", "qty": "8", "type": "market", "time_in_force": "day"}
        self.write_orders([sell])
        fake = FakeMT5(positions=[NS(ticket=7, type=1, volume=8.0, time=1, symbol="TSLA")])
        code, out, err = self.send(fake)
        self.assertEqual(code, 1)
        self.assertIn("never sells short", err)
        self.assertEqual(fake.sent, [])

    def test_symbol_map(self):
        self.assertEqual(bridge.mt5_symbol({"mt5_symbols": {"tsla": "TSLA.US"}}, "TSLA"), "TSLA.US")
        self.assertEqual(bridge.mt5_symbol({"mt5_suffix": ".US"}, "aapl"), "AAPL.US")
        self.assertEqual(bridge.mt5_symbol({}, "KO"), "KO")

    def test_ticket_names_mt5(self):
        text, ready = ticket.render(self.order, 1, 1, {"broker": "mt5"}, None, {"orders": []}, TODAY)
        self.assertIn("MetaTrader 5", text)
        self.assertIn("mt5_bridge.py send --index 1", text)


if __name__ == "__main__":
    unittest.main()
