"""
Исполнитель И14 (portfolio/): веса из замороженных сигналов И4/И3 с множителями правила, ордера до
цели с округлением биржи, окно ребалансировки, условие старта, повтор не прошедших ордеров,
стоп по просадке, отчёт. Биржа подменена FakeBybitPortfolio — позиции и свечи в памяти.
"""
import json
import sqlite3
import time
from decimal import Decimal

import pytest

import config
from backtest import momentum_xs as mx
from backtest import trend_ts as tt
from exchange.bybit_client import InstrumentFilters
from portfolio import engine, health
from portfolio import __main__ as pm
from portfolio.store import Store

MONDAY = mx.day_ms("2026-09-21")           # понедельник 00:00 UTC
H4, DAY = mx.H4_MS, mx.DAY_MS


def series(t, days, start=100.0, step=0.0):
    """4h-бары за days дней до t включая живой бар в t: цена start растёт на step за бар."""
    c4, o4 = {}, {}
    n = days * 6
    for i in range(n, -1, -1):
        ts = t - i * H4
        o4[ts] = start + (n - i) * step
        if ts + H4 <= t:
            c4[ts] = start + (n - i + 1) * step
    return {"c4": c4, "o4": o4, "o1": {t: o4[t]}}


def filters(symbol, step="0.001", min_qty="0.001", min_notional="5"):
    return InstrumentFilters(symbol=symbol, status="Trading", tick_size=Decimal("0.1"), qty_step=Decimal(step),
                             min_qty=Decimal(min_qty), max_market_qty=Decimal("1000000"),
                             min_notional=Decimal(min_notional), max_leverage=Decimal("100"))


# --- чистая логика --------------------------------------------------------------------------

def test_combined_weights_use_frozen_signals_with_rule_multipliers():
    data = {s: series(MONDAY, 35, step=0.01 if i % 2 == 0 else -0.01) for i, s in enumerate(config.SYMBOLS)}
    w = engine.combined_weights(data, list(tt.SYMBOLS), list(config.SYMBOLS), MONDAY)
    trend = tt.targets(data, list(tt.SYMBOLS), MONDAY, MONDAY, 30)
    longs, shorts = mx.baskets(data, list(config.SYMBOLS), MONDAY, 28)
    assert trend and longs and shorts
    for s in tt.SYMBOLS:
        mom = engine.K_MOMENTUM * mx.WEIGHT * ((s in longs) - (s in shorts))
        assert w[s] == pytest.approx(engine.K_TREND * trend[s] + mom)
    assert (engine.K_TREND, engine.K_MOMENTUM, engine.K_CONTINUATION) == (pytest.approx(1.00), pytest.approx(0.50), pytest.approx(0.0))
    assert all(abs(w[s]) == pytest.approx(engine.K_MOMENTUM * mx.WEIGHT) for s in longs + shorts if s not in tt.SYMBOLS)


def cont_symbol(t, last_day_ret, turn30=5e6, age_d=400):
    """Кандидат И17а: ровная цена, сутки перед t — рывок last_day_ret."""
    d = series(t, 35)
    for ts in d["c4"]:
        if ts > t - mx.DAY_MS - H4:   # бары последних суток; закрытие предыдущего дня (t − 28 ч) остаётся 100
            d["c4"][ts] = 100.0 * (1 + last_day_ret)
    d["turn30"], d["age_d"] = turn30, age_d
    return d


def test_continuation_leg_takes_top30_by_turnover_and_last_day_return(monkeypatch):
    data = {f"C{i:02}USDT": cont_symbol(MONDAY, (i - 20) / 100, turn30=1e7 + i * 1e5) for i in range(40)}
    data["YOUNGUSDT"] = cont_symbol(MONDAY, 0.5, turn30=9e7, age_d=50)
    data["THINUSDT"] = cont_symbol(MONDAY, 0.5, turn30=1e6)
    cands = list(data)
    uni = engine.continuation_universe(data, cands)
    assert len(uni) == 30 and "YOUNGUSDT" not in uni and "THINUSDT" not in uni and "C09USDT" not in uni, "top30 по обороту среди старше 100 дней и ≥ 2 млн"
    w = engine.continuation_weights(data, cands, MONDAY)
    assert {s for s, v in w.items() if v > 0} == {f"C{i}USDT" for i in range(35, 40)}, "лонг 5 лучших за сутки внутри top30"
    assert {s for s, v in w.items() if v < 0} == {f"C{i}USDT" for i in range(10, 15)}, "шорт 5 худших внутри top30 (C09 не в top30)"
    assert all(abs(v) == pytest.approx(engine.CONT_WEIGHT) for v in w.values())
    assert engine.combined_weights(data, [], [], MONDAY, cands) == {}, "при K_CONTINUATION = 0 третья нога выключена"
    monkeypatch.setattr(engine, "K_CONTINUATION", 0.48)
    total = engine.combined_weights(data, [], [], MONDAY, cands)
    assert total["C39USDT"] == pytest.approx(engine.K_CONTINUATION * engine.CONT_WEIGHT)
    assert engine.continuation_weights({k: data[k] for k in cands[:9]}, cands[:9], MONDAY) == {}, "меньше 10 монет — ноги нет"
    assert engine.combined_weights(data, [], [], MONDAY) == {}, "без кандидатов третьей ноги нет (как до 21.09)"


def test_rebalance_trades_the_continuation_leg_from_exchange_candidates(env, monkeypatch):
    monkeypatch.setattr(engine, "K_CONTINUATION", 0.48)
    store, _ = env
    cli = FakeBybitPortfolio(MONDAY)
    cands = [f"C{i:02}USDT" for i in range(12)]
    cli.continuation_candidates = lambda ages: cands
    for i, s in enumerate(cands):
        cli.prices[s] = 100.0
        cli.steps[s] = 0.01 * (i + 1)          # разный рост за бар → разная доходность за последние сутки
    pm.cycle(cli, store, MONDAY - 2 * DAY)
    pm.cycle(cli, store, MONDAY + 3 * 60_000)
    assert cli.qty.get("C11USDT", 0.0) > 0 and cli.qty.get("C00USDT", 0.0) < 0, "лучшая за сутки — лонг, худшая — шорт"


def test_rebalance_skips_continuation_leg_when_disabled(env):
    store, _ = env
    cli = FakeBybitPortfolio(MONDAY)
    called = []
    cli.continuation_candidates = lambda ages: called.append(ages) or [f"C{i:02}USDT" for i in range(12)]
    pm.cycle(cli, store, MONDAY - 2 * DAY)
    pm.cycle(cli, store, MONDAY + 3 * 60_000)
    assert called == [], "при K_CONTINUATION = 0 кандидаты И17а на бирже не запрашиваются"
    assert cli.qty.get("C06USDT", 0.0) == 0.0, "середина ранжирования не торгуется"


def test_orders_reach_targets_and_skip_dust():
    targets = {"AUSDT": 1000.0, "BUSDT": -500.0, "CUSDT": 0.0, "DUSDT": 12.0}
    positions = {"AUSDT": 40.0, "BUSDT": 30.0, "CUSDT": -20.0, "EUSDT": 1.5}     # объём в монетах, цена 10
    marks = {s: 10.0 for s in ("AUSDT", "BUSDT", "CUSDT", "DUSDT", "EUSDT")}
    fl = {s: filters(s) for s in marks}
    assert engine.min_order_usdt(10_000) == 20.0 and engine.min_order_usdt(1_000) == 5.0, "0,2 % капитала, не меньше 5"
    orders = {o.symbol: o for o in engine.orders_to_target(targets, positions, marks, fl, engine.min_order_usdt(10_000))}
    assert orders["AUSDT"].side == "Buy" and orders["AUSDT"].qty == Decimal("60") and not orders["AUSDT"].reduce_only
    assert orders["BUSDT"].side == "Sell" and orders["BUSDT"].qty == Decimal("80"), "флип лонг → шорт одним ордером"
    assert orders["CUSDT"].side == "Buy" and orders["CUSDT"].reduce_only and orders["CUSDT"].qty == Decimal("20"), "цель 0 — только закрытие"
    assert "DUSDT" not in orders, "разница меньше 20 USDT не торгуется"
    assert orders["EUSDT"].qty == Decimal("1.5") and orders["EUSDT"].reduce_only, "выбывшая монета закрывается целиком, даже мелкая"


def test_close_uses_exact_position_size_when_price_moved():
    """21.09: шорт OP, цена выросла с входа — закрытие по «номинал входа / текущая цена» оставляло хвост."""
    fl = {s: filters(s, step="0.1", min_qty="0.1") for s in ("OPUSDT", "AUSDT")}
    orders = {o.symbol: o for o in engine.orders_to_target({"AUSDT": 300.0}, {"OPUSDT": -632.3, "AUSDT": 10.0},
                                                            {"OPUSDT": 0.95, "AUSDT": 20.0}, fl, 5.0)}
    assert orders["OPUSDT"].side == "Buy" and orders["OPUSDT"].qty == Decimal("632.3") and orders["OPUSDT"].reduce_only
    assert orders["AUSDT"].side == "Buy" and orders["AUSDT"].qty == Decimal("5"), "есть 10 × 20 = 200 по текущей цене, до 300 — ещё 5"


def test_leftovers_close_only_own_symbols_missing_from_last_targets(env):
    """Хвост прошлой ребалансировки закрывается следующим часом; чужая позиция (бота) не трогается."""
    store, _ = env
    cli = FakeBybitPortfolio(MONDAY)
    pm.cycle(cli, store, MONDAY - 2 * DAY)
    store.rebalance(MONDAY - 7 * DAY, MONDAY - 7 * DAY + 60_000, {"OLDUSDT": -0.01}, [["OLDUSDT", "Sell", "1"]], [])
    pm.cycle(cli, store, MONDAY + 3 * 60_000)
    cli.prices.update({"OLDUSDT": 100.0, "BOTUSDT": 100.0})
    cli.qty.update({"OLDUSDT": -0.7, "BOTUSDT": 2.0})
    n = len(cli.orders)
    pm.cycle(cli, store, MONDAY + 3_600_000 + 3 * 60_000)
    assert cli.orders[n:] == [("OLDUSDT", "Buy", 0.7, True)], "закрыт ровно хвост, reduce_only"
    assert cli.qty["OLDUSDT"] == 0 and cli.qty["BOTUSDT"] == 2.0
    ev = store.conn.execute("SELECT detail FROM events WHERE kind = 'leftover'").fetchall()
    assert len(ev) == 1 and "OLDUSDT" in ev[0][0]
    pm.cycle(cli, store, MONDAY + 2 * 3_600_000 + 3 * 60_000)
    assert len(cli.orders) == n + 1, "закрытое больше не трогается"


def test_calendar_notice_is_marked_only_after_it_was_sent(env, monkeypatch):
    store, _ = env
    cli = FakeBybitPortfolio(MONDAY)
    sent = []
    monkeypatch.setattr(pm, "notify", lambda text: False)
    at = MONDAY + 9 * 3_600_000                          # 21.09 — контрольная дата, после 08:00 UTC
    pm.cycle(cli, store, at)
    assert store.get("notice:today:2026-09-21") is None, "не ушло — не отмечено"
    monkeypatch.setattr(pm, "notify", lambda text: sent.append(text) or True)
    pm.cycle(cli, store, at + 3_600_000)
    assert store.get("notice:today:2026-09-21") and any("Сегодня, 21.09.2026" in s for s in sent)


def test_orders_respect_exchange_step():
    orders = engine.orders_to_target({"AUSDT": 100.0}, {}, {"AUSDT": 3.0}, {"AUSDT": filters("AUSDT", step="1", min_qty="1")}, 5.0)
    assert orders[0].qty == Decimal("33")


def test_rebalance_window_is_monday_after_two_minutes_until_midnight():
    assert engine.due_rebalance(MONDAY + 60_000, None) is None, "ещё нет 2 минут"
    assert engine.due_rebalance(MONDAY + 3 * 60_000, None) == MONDAY
    assert engine.due_rebalance(MONDAY + 20 * 3_600_000, None) == MONDAY, "повтор в течение понедельника"
    assert engine.due_rebalance(MONDAY + 3 * 60_000, MONDAY) is None, "уже сделана"
    assert engine.due_rebalance(MONDAY + DAY + 3_600_000, None) is None, "вторник — не окно"
    assert engine.next_rebalance(MONDAY - 3 * DAY) == MONDAY and engine.next_rebalance(MONDAY) == MONDAY + 7 * DAY


def test_drawdown_halt_threshold():
    assert not engine.drawdown_halt(12_000, 9_500, 10_000)
    assert engine.drawdown_halt(12_000, 9_499, 10_000) and engine.MAX_DRAWDOWN == 0.25


# --- цикл -------------------------------------------------------------------------------------

class FakeBybitPortfolio:
    def __init__(self, t, step_by_symbol=None):
        self.t = t
        self.prices = {s: 100.0 for s in set(config.SYMBOLS) | set(tt.SYMBOLS)}
        self.qty = {}
        self.equity = 2_000_000.0
        self.orders = []
        self.leverage = {}
        self.fail_symbols = set()
        self.steps = step_by_symbol or {}
        self.equity_reads = []          # очередь ответов кошелька (сбойный ответ, затем нормальный)

    def market_data(self, symbols, t, ages=None):
        return {s: {**series(t, 35, start=100.0, step=self.steps.get(s, 0.01)), "turn30": 1e7, "age_d": 500} for s in symbols}

    def launch_ages_d(self):
        return {}

    def continuation_candidates(self, ages):
        return []

    def positions_qty(self):
        return {s: q for s, q in self.qty.items() if q}

    def positions_usdt(self):
        return {s: q * self.prices[s] for s, q in self.qty.items() if q}

    def get_mark_price(self, s):
        return self.prices[s]

    def get_instrument_filters(self, s):
        return filters(s)

    def set_leverage(self, s, lev):
        self.leverage[s] = lev

    def place_order(self, symbol, side, qty, reduce_only=False, **kw):
        if symbol in self.fail_symbols:
            raise RuntimeError("биржа отклонила")
        self.orders.append((symbol, side, float(qty), reduce_only))
        self.qty[symbol] = self.qty.get(symbol, 0.0) + (float(qty) if side == "Buy" else -float(qty))

    def usdt_equity(self, strict=True):
        return self.equity_reads.pop(0) if self.equity_reads else self.equity

    def settlements(self, start_ms):
        return [{"id": "f1", "symbol": "BTCUSDT", "change": "0.5", "transactionTime": str(self.t)}]


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("PORTFOLIO_DIR", str(tmp_path))
    monkeypatch.setenv("PORTFOLIO_CAPITAL_USDT", "10000")
    monkeypatch.setattr(pm, "notify", lambda text: True)
    import database
    monkeypatch.setattr(database, "get_open_trades", lambda: [])
    return Store(str(tmp_path / "portfolio.db")), tmp_path


def test_start_waits_for_the_bot_journal_and_positions(env, monkeypatch):
    store, _ = env
    cli = FakeBybitPortfolio(MONDAY)
    import database
    monkeypatch.setattr(database, "get_open_trades", lambda: [{"id": 1}])
    pm.cycle(cli, store, MONDAY + 3 * 60_000)
    assert store.get("started_at") is None and cli.orders == []
    monkeypatch.setattr(database, "get_open_trades", lambda: [])
    cli.qty["TIAUSDT"] = -600.0
    pm.cycle(cli, store, MONDAY + 2 * 3_600_000)
    assert store.get("started_at") is None, "позиция бота ещё на счёте"
    cli.qty.clear()
    pm.cycle(cli, store, MONDAY + 3 * 3_600_000)
    assert store.get("started_at") and float(store.get("start_equity")) == 2_000_000.0


def test_rebalance_places_orders_to_target_weights_and_only_once(env):
    store, _ = env
    cli = FakeBybitPortfolio(MONDAY)
    pm.cycle(cli, store, MONDAY - 2 * DAY)                 # старт в субботу — позиций нет
    assert cli.orders == []
    pm.cycle(cli, store, MONDAY + 3 * 60_000)
    assert cli.orders and store.get("last_rebalance_t") == str(MONDAY)
    weights = engine.combined_weights(cli.market_data(pm.symbols(), MONDAY), list(tt.SYMBOLS), list(config.SYMBOLS), MONDAY)
    for s, w in weights.items():
        assert cli.qty.get(s, 0.0) * 100.0 == pytest.approx(w * 10_000, abs=25), s
    assert all(lev == engine.LEVERAGE for lev in cli.leverage.values())
    n = len(cli.orders)
    pm.cycle(cli, store, MONDAY + 5 * 3_600_000)
    assert len(cli.orders) == n, "в тот же понедельник второй раз не торгуем"


def test_start_on_monday_does_not_rebalance_until_next_monday(env):
    """Правило И14: первая ребалансировка — ближайший понедельник ПОСЛЕ запуска (14.09 исполнитель нарушил это)."""
    store, _ = env
    cli = FakeBybitPortfolio(MONDAY)
    pm.cycle(cli, store, MONDAY + 10 * 3_600_000)          # старт в понедельник 10:00
    assert store.get("started_at") and cli.orders == []
    pm.cycle(cli, store, MONDAY + 11 * 3_600_000)
    assert cli.orders == [], "в неделю запуска позиций нет"
    pm.cycle(cli, store, MONDAY + 7 * DAY + 3 * 60_000)
    assert cli.orders and store.get("last_rebalance_t") == str(MONDAY + 7 * DAY)


def rebalance_events(store):
    return store.conn.execute("SELECT COUNT(*) FROM events WHERE kind = 'rebalance'").fetchone()[0]


def test_start_this_week_flag_rebalances_once_with_this_mondays_signals(env, monkeypatch):
    """Поправка 14.09: с флагом — догоняющая ребалансировка в неделю запуска (один раз), дальше — по понедельникам."""
    store, _ = env
    monkeypatch.setenv("PORTFOLIO_START_THIS_WEEK", "true")
    cli = FakeBybitPortfolio(MONDAY)
    pm.cycle(cli, store, MONDAY + 12 * 3_600_000)         # старт в понедельник 12:00 — сразу ордера
    assert cli.orders and store.get("last_rebalance_t") == str(MONDAY) and store.has_rebalance(MONDAY)
    n = len(cli.orders)
    pm.cycle(cli, store, MONDAY + 2 * DAY)                 # среда — ничего
    pm.cycle(cli, store, MONDAY + 3 * DAY)
    assert len(cli.orders) == n
    assert rebalance_events(store) == 1, "догоняющая — один раз, а не каждый цикл"
    pm.cycle(cli, store, MONDAY + 7 * DAY + 3 * 60_000)    # следующий понедельник — штатно
    assert store.get("last_rebalance_t") == str(MONDAY + 7 * DAY) and rebalance_events(store) == 2


def test_start_this_week_flag_is_a_one_off_even_across_restarts(env, monkeypatch):
    """Состояние с прода 14.09: старт уже был, ребалансировок не было — догоняющая делается; повторно — нет."""
    store, _ = env
    monkeypatch.setenv("PORTFOLIO_START_THIS_WEEK", "true")
    cli = FakeBybitPortfolio(MONDAY)
    store.set("started_at", MONDAY + 11 * 3_600_000)
    store.set("start_equity", 2_000_000.0)
    store.set("last_rebalance_t", MONDAY)
    pm.cycle(cli, store, MONDAY + 12 * 3_600_000)
    assert cli.orders, "ребалансировки этой недели не было — догоняем"
    n = len(cli.orders)
    pm.cycle(cli, store, MONDAY + 13 * 3_600_000)
    assert len(cli.orders) == n and rebalance_events(store) == 1, "второй раз не догоняем"


def test_usdt_equity_ignores_demo_coins(monkeypatch):
    from portfolio.client import PortfolioClient
    cli = PortfolioClient(api_key="k", api_secret="s", demo=True)
    monkeypatch.setattr(cli, "wallet", lambda: {"totalEquity": "2051402.55", "coin": [
        {"coin": "BTC", "walletBalance": "15", "equity": "1200000"},
        {"coin": "USDT", "walletBalance": "150000", "unrealisedPnl": "-12.5", "equity": "149990.25"}]})
    assert cli.usdt_equity() == pytest.approx(149_990.25), "поле equity биржи — первично"
    monkeypatch.setattr(cli, "wallet", lambda: {"coin": [{"coin": "USDT", "walletBalance": "100", "unrealisedPnl": "-1"}]})
    assert cli.usdt_equity() == pytest.approx(99.0)


def test_failed_orders_are_retried_next_hour_only_for_those_symbols(env):
    """Аудит 29.09: повтор пересчитывал все цели по новым ценам и дёргал позиции, сдвинувшиеся больше чем на 5 USDT."""
    store, _ = env
    cli = FakeBybitPortfolio(MONDAY)
    pm.cycle(cli, store, MONDAY - DAY)
    cli.fail_symbols = {"BTCUSDT"}
    pm.cycle(cli, store, MONDAY + 3 * 60_000)
    assert store.get("last_rebalance_t") != str(MONDAY), "неделя не закрыта, пока есть непрошедший ордер"
    assert not any(o[0] == "BTCUSDT" for o in cli.orders)
    first = json.loads(store.conn.execute("SELECT weights FROM rebalance_runs").fetchone()[0])
    n = len(cli.orders)
    cli.fail_symbols = set()
    for sym in cli.prices:
        cli.prices[sym] *= 1.2                          # за час всё выросло на 20 %
    cli.steps = {sym: -0.05 for sym in cli.prices}      # и сигналы по новым свечам были бы другими
    pm.cycle(cli, store, MONDAY + 3_600_000 + 3 * 60_000)
    assert store.get("last_rebalance_t") == str(MONDAY)
    new = cli.orders[n:]
    assert [o[0] for o in new] == ["BTCUSDT"], "повторяется только не прошедшее, остальные позиции не трогаются"
    last = json.loads(store.conn.execute("SELECT weights FROM rebalance_runs ORDER BY done_ms DESC").fetchone()[0])
    assert last == first, "цели повтора — те же, что у первого прогона недели"


def test_missing_price_fails_the_symbol_instead_of_silently_skipping_it(env):
    """Аудит 29.09: get_mark_price при сбое даёт 0, монета выпадала из ребалансировки, а неделя считалась сделанной."""
    store, _ = env
    cli = FakeBybitPortfolio(MONDAY)
    pm.cycle(cli, store, MONDAY - DAY)
    real = cli.get_mark_price
    cli.get_mark_price = lambda sym: 0.0 if sym == "ETHUSDT" else real(sym)
    pm.cycle(cli, store, MONDAY + 3 * 60_000)
    assert store.get("last_rebalance_t") != str(MONDAY), "неделя не закрыта"
    failed = json.loads(store.conn.execute("SELECT failed FROM rebalance_runs").fetchone()[0])
    assert [f[0] for f in failed] == ["ETHUSDT"]
    cli.get_mark_price = real
    pm.cycle(cli, store, MONDAY + 3_600_000 + 3 * 60_000)
    assert cli.qty.get("ETHUSDT", 0.0) != 0.0 and store.get("last_rebalance_t") == str(MONDAY)


def test_instrument_error_on_one_symbol_does_not_abort_the_rebalance(env):
    store, _ = env
    cli = FakeBybitPortfolio(MONDAY)
    pm.cycle(cli, store, MONDAY - DAY)
    real = cli.get_instrument_filters

    def flaky(sym):
        if sym == "SOLUSDT":
            raise RuntimeError("нет данных инструмента SOLUSDT")
        return real(sym)
    cli.get_instrument_filters = flaky
    pm.cycle(cli, store, MONDAY + 3 * 60_000)
    assert cli.qty.get("BTCUSDT", 0.0) != 0.0, "остальные монеты доведены"
    failed = json.loads(store.conn.execute("SELECT failed FROM rebalance_runs").fetchone()[0])
    assert [f[0] for f in failed] == ["SOLUSDT"]


def test_order_below_exchange_minimum_after_rounding_is_dust():
    """Шаг 0,1 при цене 40: разница 7 USDT → 0,1 → 4 USDT < 5 — биржа отклонит; такой ордер не ставится."""
    fl = {"AUSDT": filters("AUSDT", step="0.1", min_qty="0.1", min_notional="5")}
    assert engine.orders_to_target({"AUSDT": 7.0}, {}, {"AUSDT": 40.0}, fl, 5.0) == []
    orders = engine.orders_to_target({"AUSDT": 9.0}, {}, {"AUSDT": 40.0}, fl, 5.0)
    assert [o.qty for o in orders] == [Decimal("0.2")], "0,2 × 40 = 8 ≥ 5 — ставится"


def test_rebalance_does_not_touch_foreign_positions(env):
    """Чужая позиция на счёте (бот) не закрывается ребалансировкой, хоть её и нет в целях И14."""
    store, _ = env
    cli = FakeBybitPortfolio(MONDAY)
    pm.cycle(cli, store, MONDAY - DAY)
    cli.prices["BOTUSDT"] = 100.0
    cli.qty["BOTUSDT"] = 3.0
    pm.cycle(cli, store, MONDAY + 3 * 60_000)
    assert cli.qty["BOTUSDT"] == 3.0 and not any(o[0] == "BOTUSDT" for o in cli.orders)


def test_single_bad_equity_read_does_not_halt(env):
    """Остановка необратима: один сбойный ответ кошелька (тут — 0) не должен закончить эксперимент."""
    store, _ = env
    cli = FakeBybitPortfolio(MONDAY)
    pm.cycle(cli, store, MONDAY - DAY)
    pm.cycle(cli, store, MONDAY + 3 * 60_000)
    cli.equity_reads = [0.0]
    pm.cycle(cli, store, MONDAY + 3_600_000)
    assert not store.get("halted") and cli.positions_qty()
    ev = store.conn.execute("SELECT COUNT(*) FROM events WHERE kind = 'drawdown_unconfirmed'").fetchone()[0]
    assert ev == 1


def test_wallet_without_usdt_is_an_error_not_zero(monkeypatch):
    from portfolio.client import PortfolioClient
    cli = PortfolioClient(api_key="k", api_secret="s", demo=True)
    monkeypatch.setattr(cli, "wallet", lambda: {})
    with pytest.raises(RuntimeError):
        cli.usdt_equity()
    assert cli.usdt_equity(strict=False) == 0.0, "до старта пустого субсчёта И18"


def test_portfolio_client_is_pinned_to_demo_whatever_the_bot_mode(monkeypatch):
    """Аудит 29.09: хост И14 выбирал резолвер режима бота — LIVE_TRADING=true увёл бы его на реальные деньги."""
    from portfolio.client import demo_client
    monkeypatch.setenv("LIVE_TRADING", "true")
    monkeypatch.setenv("BYBIT_DEMO", "false")
    monkeypatch.setenv("DRY_RUN", "true")
    monkeypatch.setenv("BYBIT_API_KEY", "k")
    monkeypatch.setenv("BYBIT_API_SECRET", "s")
    cli = demo_client()
    assert cli.environment == "DEMO" and "demo" in cli._base_url
    monkeypatch.setenv("BYBIT_API_KEY", "")
    with pytest.raises(RuntimeError):
        demo_client()
    import inspect
    assert "demo_client()" in inspect.getsource(pm.main), "цикл И14 создаёт клиент через demo_client"


def test_cycle_runs_at_two_minutes_past_the_hour():
    from portfolio import executor
    assert executor.next_cycle_ms(MONDAY) == MONDAY + 2 * 60_000 + 5_000, "понедельник 00:02:05, а не минута старта"
    assert executor.next_cycle_ms(MONDAY + 13 * 60_000) == MONDAY + 3_600_000 + 2 * 60_000 + 5_000
    assert executor.next_cycle_ms(MONDAY + 2 * 60_000 + 5_000) == MONDAY + 3_600_000 + 2 * 60_000 + 5_000
    assert engine.due_rebalance(executor.next_cycle_ms(MONDAY - 1), None) == MONDAY


def test_halt_closes_positions_one_by_one_and_retries_the_rest(env, monkeypatch):
    store, _ = env
    sent = []
    cli = FakeBybitPortfolio(MONDAY)
    pm.cycle(cli, store, MONDAY - DAY)
    pm.cycle(cli, store, MONDAY + 3 * 60_000)
    monkeypatch.setattr(pm, "notify", lambda text: sent.append(text) or True)
    held = sorted(cli.positions_qty())
    cli.fail_symbols = {held[0]}
    cli.equity = 2_000_000.0 - 2_600.0
    pm.cycle(cli, store, MONDAY + DAY)
    assert store.get("halted") and set(cli.positions_qty()) == {held[0]}, "остальные закрыты, несмотря на сбой первой"
    assert any("НЕ ЗАКРЫТО 1" in t for t in sent)
    cli.fail_symbols = set()
    pm.cycle(cli, store, MONDAY + DAY + 3_600_000)
    assert cli.positions_qty() == {} and any("Все позиции закрыты" in t for t in sent[1:])


def test_drawdown_halt_closes_everything_and_stops(env):
    store, tmp = env
    cli = FakeBybitPortfolio(MONDAY)
    pm.cycle(cli, store, MONDAY - DAY)
    pm.cycle(cli, store, MONDAY + 3 * 60_000)
    cli.equity = 2_000_000.0 - 2_600.0
    pm.cycle(cli, store, MONDAY + DAY)
    assert store.get("halted") and cli.positions_qty() == {}
    n = len(cli.orders)
    pm.cycle(cli, store, MONDAY + 7 * DAY + 3 * 60_000)
    assert len(cli.orders) == n, "после остановки — только учёт"
    conn = sqlite3.connect(str(tmp / "portfolio.db"))
    assert conn.execute("SELECT COUNT(*) FROM funding").fetchone()[0] == 1
    assert (tmp / "heartbeat").exists()
    assert json.loads(conn.execute("SELECT positions FROM snapshots ORDER BY ts DESC").fetchone()[0]) == {}


def test_client_market_data_keeps_only_closed_bars_in_c4(monkeypatch):
    from portfolio.client import PortfolioClient
    cli = PortfolioClient(api_key="k", api_secret="s", demo=True)
    rows = [[str(MONDAY - 2 * H4), "10", "0", "0", "11", "0", "0"], [str(MONDAY - H4), "11", "0", "0", "12", "0", "0"],
            [str(MONDAY), "12", "0", "0", "13", "0", "0"]]                     # последний бар ещё идёт
    monkeypatch.setattr(cli, "get_klines", lambda s, i, n: rows)
    d = cli.market_data(["BTCUSDT"], MONDAY)["BTCUSDT"]
    assert d["c4"] == {MONDAY - 2 * H4: 11.0, MONDAY - H4: 12.0}, "close живого бара в сигнал не идёт"
    assert d["o4"][MONDAY] == 12.0 and d["o1"] == {MONDAY: 12.0}


def test_candidates_skip_stocks_etf_commodities_by_exchange_fields(monkeypatch, caplog):
    """Возраст есть только у крипты по признаку биржи; без возраста контракт не кандидат (15.09: SKHYNIX → 110126)."""
    now = int(time.time() * 1000)
    items = [{"symbol": "BTCUSDT", "launchTime": str(now - 500 * mx.DAY_MS), "symbolType": "", "marketRegion": ""},
             {"symbol": "CAPUSDT", "launchTime": str(now - 300 * mx.DAY_MS), "symbolType": "innovation", "marketRegion": ""},
             {"symbol": "SPCXUSDT", "launchTime": str(now - 300 * mx.DAY_MS), "symbolType": "stock", "marketRegion": "US"},
             {"symbol": "SNXXUSDT", "launchTime": str(now - 300 * mx.DAY_MS), "symbolType": "ETF", "marketRegion": "US"},
             {"symbol": "BZUSDT", "launchTime": str(now - 300 * mx.DAY_MS), "symbolType": "commodity", "marketRegion": ""},
             {"symbol": "TSLAUSDT", "launchTime": str(now - 300 * mx.DAY_MS)},
             {"symbol": "NOAGEUSDT", "launchTime": ""},
             {"symbol": "BONDUSDT", "launchTime": str(now - 300 * mx.DAY_MS), "symbolType": "bond", "marketRegion": ""}]
    tickers = [{"symbol": s["symbol"], "turnover24h": "2e9" if s["symbol"] == "BTCUSDT" else "1e9"} for s in items]
    from portfolio.client import PortfolioClient
    cli = PortfolioClient(api_key="k", api_secret="s", demo=True)
    monkeypatch.setattr(cli, "_get", lambda path, params=None, signed=False:
                        {"list": tickers} if path.endswith("/tickers") else {"list": items, "nextPageCursor": ""})
    with caplog.at_level("WARNING", logger="portfolio.client"):
        ages = cli.launch_ages_d()
    assert set(ages) == {"BTCUSDT", "CAPUSDT"}, "акции/ETF/сырьё — по признаку биржи, TSLA — по имени; innovation — крипта"
    assert "bond" in caplog.text and "1" in caplog.text, "новый тип исключён, но не молча"
    assert 499 <= ages["BTCUSDT"] <= 500
    assert cli.continuation_candidates(ages) == ["BTCUSDT", "CAPUSDT"]


def test_client_positions_are_signed_and_valued_at_the_current_price(monkeypatch):
    """Номинал — по текущей цене: вход + нереализованный результат (до 23.09.2026 был номинал входа)."""
    from types import SimpleNamespace
    from portfolio.client import PortfolioClient
    cli = PortfolioClient(api_key="k", api_secret="s", demo=True)
    monkeypatch.setattr(cli, "get_positions", lambda symbol=None: [
        SimpleNamespace(symbol="AUSDT", side="Buy", size=2.0, entry_price=10.0, unrealised_pnl=4.0),
        SimpleNamespace(symbol="BUSDT", side="Sell", size=3.0, entry_price=5.0, unrealised_pnl=-3.0),
        SimpleNamespace(symbol="CUSDT", side="", size=0.0, entry_price=0.0, unrealised_pnl=0.0)])
    assert cli.positions_usdt() == {"AUSDT": 24.0, "BUSDT": -18.0}, "лонг вырос до 12, шорт — цена выросла до 6"
    assert cli.positions_qty() == {"AUSDT": 2.0, "BUSDT": -3.0}


def test_launch_week_catch_up_flags_are_off_in_prod_compose():
    """Разовые поправки 14–15.09: флаги остались включёнными — пропущенный понедельник догонялся бы по устаревшим сигналам."""
    import re
    from pathlib import Path
    compose = (Path(__file__).resolve().parent.parent / "deploy" / "docker-compose.prod.yml").read_text(encoding="utf-8")
    assert not re.search(r'_START_THIS_WEEK:\s*"?(true|1|yes)', compose, re.I)


def test_health_by_heartbeat_age(tmp_path):
    hb = tmp_path / "hb"
    assert not health.check(hb, 1000.0)
    hb.write_text("1000\n", encoding="utf-8")
    assert health.check(hb, 1000.0 + health.MAX_AGE) and not health.check(hb, 1001.0 + health.MAX_AGE)


def test_cycle_failures_alert_the_owner_after_three_in_a_row_and_on_recovery(tmp_path):
    from btcalts import __main__ as bm
    from carry import __main__ as cm
    from portfolio import executor
    import inspect
    store = Store(str(tmp_path / "x.db"))
    sent = []
    note = lambda text: sent.append(text) or True
    for i in range(2):
        executor.cycle_outcome(store, i, "BybitUnavailable: нет ответа", note, "И14")
    assert sent == [], "два сбоя — ещё не повод"
    executor.cycle_outcome(store, 3, "BybitUnavailable: нет ответа", note, "И14")
    executor.cycle_outcome(store, 4, "BybitUnavailable: нет ответа", note, "И14")
    assert len(sent) == 1 and "3 цикла подряд" in sent[0], "одно сообщение на серию"
    executor.cycle_outcome(store, 5, None, note, "И14")
    assert len(sent) == 2 and "снова проходит" in sent[1]
    executor.cycle_outcome(store, 6, None, note, "И14")
    assert len(sent) == 2
    for mod in (pm, bm, cm):
        assert "executor.cycle_outcome(" in inspect.getsource(mod.main), mod.__name__
