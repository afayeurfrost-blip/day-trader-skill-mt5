#!/usr/bin/env python3
"""MetaTrader 5 bridge for trader-broker.

Sends ONE order that you already said yes to (ticket.py approve) to your
MetaTrader 5 terminal, then records the result in trader/state/broker.json
the same way ticket.py result does. It refuses everything else.

Needs Windows, the MetaTrader 5 terminal open and logged in, "Algo Trading"
switched on in the terminal, and the official package:

    pip install MetaTrader5

    python mt5_bridge.py account                  # demo or real, balance, leverage (read only)
    python mt5_bridge.py symbol TSLA              # the MT5 symbol, contract size, CFD or not (read only)
    python mt5_bridge.py positions                # open positions (read only)
    python mt5_bridge.py send --index 1 --dry-run # every check plus MT5's order_check, sends nothing
    python mt5_bridge.py send --index 1           # sends the approved order

What it checks before it sends, every time:
  - "broker": "mt5" in trader/config.json
  - your yes for THIS exact order is recorded today (ticket.py approve) and
    nothing was placed for it yet
  - "paper": true (the default) only trades a DEMO account; a real account
    needs "paper": false in the config AND --live on the command line
  - long only: a buy opens a position, a sell only closes buy positions you
    hold, never more than you hold (no short selling)
  - CFD symbols are refused unless "mt5_allow_cfd": true is in the config
    (a CFD is traded on margin, which this pack turns off by default)
  - the share count converts to an exact number of lots (no rounding)
  - an entry has a stop-loss below the price and a take-profit above it,
    and the loss at the stop, measured from the live price, still fits
    max_loss_per_trade_usd
  - MT5's own order_check accepts the request

Standard library only, apart from MetaTrader5. Not financial advice.
"""

import argparse
import importlib.util
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
MAGIC = 260419                 # marks the orders this bridge sends
EXCHANGE_CALC_MODES = (32, 33)  # SYMBOL_CALC_MODE_EXCH_STOCKS, _EXCH_STOCKS_MOEX
CALC_MODE_NAMES = {0: "forex", 1: "futures", 2: "CFD", 3: "CFD on an index", 4: "CFD with leverage",
                   5: "forex without leverage", 32: "exchange stock", 33: "exchange stock (MOEX)",
                   34: "exchange bond"}
ACCOUNT_DEMO, ACCOUNT_CONTEST, ACCOUNT_REAL = 0, 1, 2
RETCODE_OK = (10008, 10009, 10010)  # PLACED, DONE, DONE_PARTIAL

mt5 = None  # the MetaTrader5 module, loaded on first use (tests put a fake here)


class BridgeError(Exception):
    pass


def _load_ticket():
    spec = importlib.util.spec_from_file_location("trader_ticket", os.path.join(HERE, "ticket.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ticket = _load_ticket()


def _mt5():
    global mt5
    if mt5 is None:
        try:
            import MetaTrader5 as m
        except ImportError:
            raise BridgeError("the MetaTrader5 package is not installed. On Windows, with MT5 installed: "
                              "pip install MetaTrader5")
        mt5 = m
    return mt5


def _const(name, default):
    return getattr(_mt5(), name, default)


def connect(cfg):
    m = _mt5()
    kw = {}
    if cfg.get("mt5_terminal_path"):
        kw["path"] = cfg["mt5_terminal_path"]
    if not m.initialize(**kw):
        raise BridgeError("could not connect to MetaTrader 5 (%s). Is the terminal open and logged in?"
                          % (m.last_error(),))
    term = m.terminal_info()
    if term is not None and not getattr(term, "trade_allowed", True):
        m.shutdown()
        raise BridgeError("trading is off in the terminal: switch on \"Algo Trading\" in MT5's toolbar")
    acct = m.account_info()
    if acct is None:
        m.shutdown()
        raise BridgeError("MetaTrader 5 has no account logged in")
    return acct


def account_kind(acct):
    mode = getattr(acct, "trade_mode", None)
    return {ACCOUNT_DEMO: "DEMO", ACCOUNT_CONTEST: "CONTEST", ACCOUNT_REAL: "REAL"}.get(mode, "UNKNOWN")


def mt5_symbol(cfg, symbol):
    sym = str(symbol).upper()
    table = {str(k).upper(): v for k, v in (cfg.get("mt5_symbols") or {}).items()}
    if sym in table:
        return table[sym]
    return sym + str(cfg.get("mt5_suffix") or "")


def symbol_facts(cfg, symbol):
    m = _mt5()
    name = mt5_symbol(cfg, symbol)
    info = m.symbol_info(name)
    if info is None:
        raise BridgeError("MT5 has no symbol %s. Find your broker's name for %s in MT5's Market Watch "
                          "(often TSLA.US or #TSLA) and add it to \"mt5_symbols\" in trader/config.json"
                          % (name, symbol))
    if not getattr(info, "visible", True):
        m.symbol_select(name, True)
    tick = m.symbol_info_tick(name)
    calc = getattr(info, "trade_calc_mode", None)
    return {"name": name, "info": info, "tick": tick, "calc_mode": calc,
            "is_cfd": calc not in EXCHANGE_CALC_MODES,
            "kind": CALC_MODE_NAMES.get(calc, "mode %s" % calc),
            "contract_size": float(getattr(info, "trade_contract_size", 1) or 1),
            "volume_min": float(getattr(info, "volume_min", 0) or 0),
            "volume_max": float(getattr(info, "volume_max", 0) or 0),
            "volume_step": float(getattr(info, "volume_step", 0) or 0)}


def shares_to_lots(shares, facts):
    lots = float(shares) / facts["contract_size"]
    step = facts["volume_step"]
    if step > 0:
        n = round(lots / step)
        if abs(n * step - lots) > 1e-9:
            raise BridgeError("%s shares is %.6g lots on %s (1 lot = %g shares, steps of %g lots), not a whole "
                              "number of steps. Size the trade again for a share count that fits."
                              % (ticket._str_num(float(shares)), lots, facts["name"], facts["contract_size"], step))
        lots = round(n * step, 8)
    if facts["volume_min"] and lots < facts["volume_min"] - 1e-9:
        raise BridgeError("%g lots is below %s's minimum of %g lots" % (lots, facts["name"], facts["volume_min"]))
    if facts["volume_max"] and lots > facts["volume_max"] + 1e-9:
        raise BridgeError("%g lots is above %s's maximum of %g lots" % (lots, facts["name"], facts["volume_max"]))
    return lots


def filling_mode(info):
    flags = int(getattr(info, "filling_mode", 0) or 0)
    if flags & 1:
        return _const("ORDER_FILLING_FOK", 0)
    if flags & 2:
        return _const("ORDER_FILLING_IOC", 1)
    return _const("ORDER_FILLING_RETURN", 2)


def _f(x):
    return ticket._f(x)


# ---------------------------------------------------------------- the gates

def approved_record(state, order, today):
    rec = ticket.latest(state, ticket.fingerprint(order), today)
    if not rec:
        raise BridgeError("no yes is recorded today for this exact order. Show the ticket "
                          "(ticket.py show) and record the user's yes (ticket.py approve) first")
    if rec.get("status") != "approved":
        raise BridgeError("this order is already %s (at %s); it is not sent twice"
                          % (rec.get("status"), rec.get("at")))
    return rec


def check_account(cfg, acct, live):
    kind = account_kind(acct)
    if cfg.get("paper", True):
        if kind != "DEMO":
            raise BridgeError("\"paper\" is true in trader/config.json, but the MT5 account %s is %s. "
                              "Log in to a demo account in MT5" % (getattr(acct, "login", "?"), kind))
        return kind
    if kind != "DEMO" and not live:
        raise BridgeError("the MT5 account %s is %s, REAL MONEY. Add --live to the command to confirm"
                          % (getattr(acct, "login", "?"), kind))
    return kind


def build_request(cfg, order, facts, positions):
    """The MT5 request(s) for one order: one for an entry, one per position closed for a sell."""
    side = str(order.get("side", "")).lower()
    typ = str(order.get("type", "market")).lower()
    info, tick = facts["info"], facts["tick"]
    if order.get("notional") is not None and order.get("qty") is None:
        raise BridgeError("a dollar amount (notional) order cannot go to MT5; size it in shares")
    lots = shares_to_lots(order.get("qty"), facts)
    base = {"symbol": facts["name"], "volume": lots, "magic": MAGIC,
            "deviation": int(cfg.get("mt5_deviation_points", 20)),
            "comment": "trader %s" % ticket.fingerprint(order)[:10],
            "type_filling": filling_mode(info)}
    if side == "buy":
        if tick is None:
            raise BridgeError("MT5 has no live price for %s (market closed?)" % facts["name"])
        sl, tp = _f(order.get("stop_loss_stop_price")), _f(order.get("take_profit_limit_price"))
        if cfg.get("require_stop", True) and not sl:
            raise BridgeError("this entry has no stop-loss; it is not sent")
        if typ == "market":
            req = dict(base, action=_const("TRADE_ACTION_DEAL", 1), type=_const("ORDER_TYPE_BUY", 0),
                       price=float(tick.ask), type_time=_const("ORDER_TIME_GTC", 0))
        elif typ == "limit" and _f(order.get("limit_price")):
            day = str(order.get("time_in_force", "day")).lower() == "day"
            req = dict(base, action=_const("TRADE_ACTION_PENDING", 5), type=_const("ORDER_TYPE_BUY_LIMIT", 2),
                       price=_f(order["limit_price"]),
                       type_time=_const("ORDER_TIME_DAY", 1) if day else _const("ORDER_TIME_GTC", 0))
        else:
            raise BridgeError("only market and limit buys go to MT5 (this one is %s)" % typ)
        if sl:
            req["sl"] = sl
        if tp:
            req["tp"] = tp
        price = req["price"]
        if sl and sl >= price:
            raise BridgeError("the stop-loss %.2f is not below the price %.2f; the plan is stale"
                              % (sl, price))
        if tp and tp <= price:
            raise BridgeError("the take-profit %.2f is not above the price %.2f; the plan is stale"
                              % (tp, price))
        cap = _f(cfg.get("max_loss_per_trade_usd"))
        if sl and cap:
            loss = round(float(order["qty"]) * (price - sl), 2)
            if loss > cap + 0.005:
                raise BridgeError("at the live price %.2f the loss at the stop is $%.2f, over your max of "
                                  "$%.2f per trade. Plan and size it again" % (price, loss, cap))
        return [req]
    if side == "sell":
        if typ != "market":
            raise BridgeError("only market sells go to MT5 (to close a position)")
        if tick is None:
            raise BridgeError("MT5 has no live price for %s (market closed?)" % facts["name"])
        buy_type = _const("POSITION_TYPE_BUY", 0)
        longs = [p for p in positions if getattr(p, "type", None) == buy_type]
        held = round(sum(float(p.volume) for p in longs), 8)
        if held + 1e-9 < lots:
            raise BridgeError("selling %g lots of %s, but you hold %g lots there. This pack never sells "
                              "short" % (lots, facts["name"], held))
        reqs, left = [], lots
        for p in sorted(longs, key=lambda p: getattr(p, "time", 0)):
            if left <= 1e-9:
                break
            vol = round(min(left, float(p.volume)), 8)
            reqs.append(dict(base, action=_const("TRADE_ACTION_DEAL", 1), type=_const("ORDER_TYPE_SELL", 1),
                             position=p.ticket, volume=vol, price=float(tick.bid),
                             type_time=_const("ORDER_TIME_GTC", 0)))
            left = round(left - vol, 8)
        return reqs
    raise BridgeError("unknown side %r" % side)


# ---------------------------------------------------------------- commands

def _cfg(path):
    return ticket.read_json(path, "config", required=False) or {}


def _done(m):
    try:
        m.shutdown()
    except Exception:
        pass


def cmd_account(a):
    cfg = _cfg(a.config)
    acct = connect(cfg)
    m = _mt5()
    try:
        modes = {0: "netting", 1: "exchange", 2: "hedging"}
        print("MT5 account %s on %s: %s" % (acct.login, getattr(acct, "server", "?"), account_kind(acct)))
        print("  balance %s %s, equity %s, leverage 1:%s, %s"
              % (acct.balance, acct.currency, getattr(acct, "equity", "?"), getattr(acct, "leverage", "?"),
                 modes.get(getattr(acct, "margin_mode", None), "unknown margin mode")))
        if acct.currency != "USD":
            print("  note: the account is in %s; the pack's dollar limits are in USD" % acct.currency)
        print("  trader/config.json says paper=%s, so the bridge %s"
              % (cfg.get("paper", True), "only trades a DEMO account" if cfg.get("paper", True)
                 else "trades this account (a real one needs --live)"))
    finally:
        _done(m)
    return 0


def cmd_symbol(a):
    cfg = _cfg(a.config)
    connect(cfg)
    m = _mt5()
    try:
        f = symbol_facts(cfg, a.symbol)
        print("%s -> MT5 symbol %s: %s" % (a.symbol.upper(), f["name"], f["kind"]))
        print("  1 lot = %g shares; lots from %g to %g in steps of %g"
              % (f["contract_size"], f["volume_min"], f["volume_max"], f["volume_step"]))
        if f["tick"] is not None:
            print("  bid %s, ask %s" % (f["tick"].bid, f["tick"].ask))
        if f["is_cfd"]:
            print("  This is a CFD: you do not own the shares, it is traded on margin, and the price is the")
            print("  broker's, which can differ a little from Yahoo's. The bridge refuses CFDs unless")
            print("  \"mt5_allow_cfd\": true is in trader/config.json.")
    finally:
        _done(m)
    return 0


def cmd_positions(a):
    cfg = _cfg(a.config)
    connect(cfg)
    m = _mt5()
    try:
        name = mt5_symbol(cfg, a.symbol) if a.symbol else None
        pos = (m.positions_get(symbol=name) if name else m.positions_get()) or ()
        if not pos:
            print("No open positions%s." % (" in " + name if name else ""))
            return 1
        for p in pos:
            side = "BUY" if p.type == _const("POSITION_TYPE_BUY", 0) else "SELL"
            print("#%s %s %s %g lots at %s, sl %s, tp %s" % (p.ticket, side, p.symbol, p.volume,
                                                           p.price_open, p.sl or "-", p.tp or "-"))
    finally:
        _done(m)
    return 0


def _record(a, status, broker_id=None, qty=None, price=None, note=None):
    argv = ["result", "--index", str(a.index), "--status", status, "--orders", a.orders,
            "--config", a.config, "--risk", a.risk, "--state", a.state, "--portfolio", a.portfolio]
    if a.now:
        argv += ["--now", a.now]
    if a.today:
        argv += ["--today", a.today]
    if broker_id:
        argv += ["--broker-id", str(broker_id)]
    if qty and price:
        argv += ["--filled-qty", ticket._str_num(float(qty)), "--filled-price", "%.4f" % float(price)]
    if note:
        argv += ["--note", note]
    return ticket.main(argv)


def cmd_send(a):
    cfg = _cfg(a.config)
    if str(cfg.get("broker", "")).lower() != "mt5":
        raise BridgeError("trader/config.json does not say \"broker\": \"mt5\"")
    orders, _cfg2, risk, state, today, now = ticket._load(a)
    order = ticket._pick(orders, a.index)
    approved_record(state, order, today)
    acct = connect(cfg)
    m = _mt5()
    try:
        kind = check_account(cfg, acct, a.live)
        facts = symbol_facts(cfg, order.get("symbol"))
        if facts["is_cfd"] and not cfg.get("mt5_allow_cfd", False):
            raise BridgeError("%s is a %s on MT5 (traded on margin). The pack keeps margin off; to trade "
                              "it anyway, put \"mt5_allow_cfd\": true in trader/config.json"
                              % (facts["name"], facts["kind"]))
        positions = m.positions_get(symbol=facts["name"]) or ()
        reqs = build_request(cfg, order, facts, positions)
        print("Order %d, %s account %s: %s" % (a.index, kind, acct.login, ticket.plain(order)))
        for r in reqs:
            chk = m.order_check(r)
            if chk is None or getattr(chk, "retcode", 1) != 0:
                why = getattr(chk, "comment", None) or m.last_error()
                raise BridgeError("MT5 refused the request in order_check: %s" % (why,))
            print("  MT5 order_check OK: %s" % json.dumps(r, sort_keys=True, default=str))
        if a.dry_run:
            print("Dry run: nothing was sent.")
            return 0
        filled_vol, cost, ids = 0.0, 0.0, []
        for r in reqs:
            res = m.order_send(r)
            if res is None or getattr(res, "retcode", None) not in RETCODE_OK:
                why = (getattr(res, "comment", None) if res is not None else None) or m.last_error()
                code = getattr(res, "retcode", None) if res is not None else None
                if ids:
                    why = "%s (MT5 orders %s went through before this one: check them in MT5)" % (
                        why, ", ".join(ids))
                _record(a, "failed", note="MT5 %s: %s" % (code, why))
                raise BridgeError("MT5 did not take the order (%s: %s). Recorded as failed; it is not "
                                  "retried without a new check and a new yes" % (code, why))
            ids.append(str(getattr(res, "order", "")))
            vol = float(getattr(res, "volume", 0) or 0)
            if r["action"] == _const("TRADE_ACTION_DEAL", 1) and vol:
                filled_vol += vol
                cost += vol * float(getattr(res, "price", 0) or r["price"])
        shares = filled_vol * facts["contract_size"]
        avg = cost / filled_vol if filled_vol else None
        print("Sent. MT5 order %s." % ", ".join(ids))
        return _record(a, "placed", broker_id=",".join(ids), qty=shares if avg else None, price=avg)
    finally:
        _done(m)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Send one approved order to MetaTrader 5 (trader-broker).")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("account", help="the MT5 account, read only")
    p.add_argument("--config", default="trader/config.json")
    p = sub.add_parser("symbol", help="how MT5 trades a ticker, read only")
    p.add_argument("symbol")
    p.add_argument("--config", default="trader/config.json")
    p = sub.add_parser("positions", help="open positions, read only")
    p.add_argument("--symbol")
    p.add_argument("--config", default="trader/config.json")
    p = sub.add_parser("send", help="send ONE order you said yes to")
    p.add_argument("--index", type=int, required=True)
    p.add_argument("--dry-run", action="store_true", help="every check and MT5's order_check, send nothing")
    p.add_argument("--live", action="store_true", help="confirms a REAL money account")
    p.add_argument("--orders", default="trader/orders.json")
    p.add_argument("--config", default="trader/config.json")
    p.add_argument("--risk", default="trader/state/risk.json")
    p.add_argument("--state", default="trader/state/broker.json")
    p.add_argument("--portfolio", default="trader/portfolio.json")
    p.add_argument("--now")
    p.add_argument("--today")
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 1
    try:
        return {"account": cmd_account, "symbol": cmd_symbol, "positions": cmd_positions,
                "send": cmd_send}[a.cmd](a)
    except (BridgeError, ticket.TicketError) as e:
        print("mt5_bridge.py: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
