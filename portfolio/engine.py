"""
Чистая логика И14: целевые веса из сигналов И4 и И3, ордера до цели, окно ребалансировки,
стоп по просадке. Без обращения к бирже — проверяется тестами на числах.
"""
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from collections.abc import Mapping, Sequence
from typing import Any

from backtest import momentum_xs as mx
from backtest import trend_ts as tt
from execution.order_executor import round_qty

# Множители ног из правила И14 (поправка 14.12.2026 — решение владельца после 13-недельной проверки):
# нога И17а снята из живого портфеля (разброс 14,55 %/нед., −26,3 % за 13 нед., просадка 40,2 %), остаётся
# только на бумажном наблюдении; двуногий портфель И4 + И3 снижен с риска 40 % (2,01 / 1,01) до 20 % годовых.
K_TREND = 1.00
K_MOMENTUM = 0.50
K_CONTINUATION = 0.0
TREND_LOOKBACK_D = 30
MOMENTUM_LOOKBACK_D = 28
# И17а: 30 контрактов с наибольшим средним дневным оборотом за 30 дней среди крипто-контрактов старше 100 дней;
# признак — доходность за последние сутки; лонг 5 лучших / шорт 5 худших по 10 % капитала.
CONT_TOP = 30
CONT_BASKET = 5
CONT_WEIGHT = 0.10
CONT_MIN_TURNOVER = 2_000_000.0
CONT_MIN_AGE_D = 100
LEVERAGE = 5
MAX_DRAWDOWN = 0.25                 # доля капитала — стоп по правилу
MIN_ORDER_FRACTION = 0.002          # разница меньше 0,2 % капитала (и не меньше MIN_ORDER_FLOOR) — не торгуется
MIN_ORDER_FLOOR = 5.0


def min_order_usdt(capital: float) -> float:
    return max(MIN_ORDER_FLOOR, MIN_ORDER_FRACTION * capital)
REBALANCE_DELAY_MS = 2 * 60_000     # ордера через 2 минуты после 00:00 UTC понедельника
WEEK_MS = mx.WEEK_MS


@dataclass
class Order:
    symbol: str
    side: str          # Buy | Sell
    qty: Decimal
    reduce_only: bool


def continuation_universe(data: Mapping[str, dict], candidates: Sequence[str]) -> list[str]:
    """top30 кандидатов по среднему дневному обороту за 30 дней (data[s]["turn30"]) среди старше 100 дней."""
    ok = [(d["turn30"], s) for s in candidates if (d := data.get(s)) and d.get("age_d", 0) >= CONT_MIN_AGE_D
          and d.get("turn30", 0.0) >= CONT_MIN_TURNOVER]
    ok.sort(reverse=True)
    return [s for _, s in ok[:CONT_TOP]]


def continuation_weights(data: Mapping[str, dict], candidates: Sequence[str], t: int) -> dict[str, float]:
    """И17а: доходность за последние сутки по закрытым 4h-барам; лонг 5 лучших / шорт 5 худших по CONT_WEIGHT."""
    scores = {}
    for s in continuation_universe(data, candidates):
        c4 = data[s]["c4"]
        a, b = c4.get(t - mx.H4_MS - mx.DAY_MS), c4.get(t - mx.H4_MS)
        if a and b and data[s]["o4"].get(t):
            scores[s] = b / a - 1
    if len(scores) < 2 * CONT_BASKET:
        return {}
    ranked = sorted(scores, key=lambda s: scores[s])
    return {**{s: CONT_WEIGHT for s in ranked[-CONT_BASKET:]}, **{s: -CONT_WEIGHT for s in ranked[:CONT_BASKET]}}


def combined_weights(data: dict[str, dict], trend_symbols: Sequence[str], momentum_symbols: Sequence[str],
                     t: int, continuation_candidates: Sequence[str] = ()) -> dict[str, float]:
    """
    Вес монеты в долях капитала: K_TREND × вес И4 + K_MOMENTUM × вес И3 + K_CONTINUATION × вес И17а.
    t_next = t — у И4 он нужен только для проверки цены выхода, которой вживую ещё нет.
    """
    weights: dict[str, float] = {}
    for s, w in tt.targets(data, trend_symbols, t, t, TREND_LOOKBACK_D).items():
        weights[s] = weights.get(s, 0.0) + K_TREND * w
    pick = mx.baskets(data, momentum_symbols, t, MOMENTUM_LOOKBACK_D)
    if pick is not None:
        for s in pick[0]:
            weights[s] = weights.get(s, 0.0) + K_MOMENTUM * mx.WEIGHT
        for s in pick[1]:
            weights[s] = weights.get(s, 0.0) - K_MOMENTUM * mx.WEIGHT
    if K_CONTINUATION:
        for s, w in continuation_weights(data, continuation_candidates, t).items():
            weights[s] = weights.get(s, 0.0) + K_CONTINUATION * w
    return {s: w for s, w in weights.items() if abs(w) > 1e-12}


def orders_to_target(targets_usdt: Mapping[str, float], positions_qty: Mapping[str, float],
                     marks: Mapping[str, float], filters: Mapping[str, Any], min_order: float) -> list[Order]:
    """
    Ордера, доводящие позиции (подписанный ОБЪЁМ в монетах) до целей (подписанный номинал, USDT).
    Позиция оценивается по текущей цене mark. Цель 0 — закрытие reduce_only ТОЧНЫМ объёмом позиции;
    иначе разница меньше min_order или минимума биржи — пропуск.

    До 21.09.2026 сюда шёл номинал по цене ВХОДА, а объём ордера считался по текущей цене: при сдвиге
    цены закрытие выбывшей монеты оставляло хвост (21.09 у И14 — 8 позиций вне целей), а доводка
    остальных целей ошибалась на изменение цены с момента входа.
    """
    out: list[Order] = []
    for s in sorted(set(targets_usdt) | set(positions_qty)):
        target, qty_have = targets_usdt.get(s, 0.0), positions_qty.get(s, 0.0)
        mark, f = marks.get(s), filters.get(s)
        if abs(target) < 1e-9:
            if qty_have:
                out.append(close_order(s, qty_have))
            continue
        delta = target - qty_have * (mark or 0.0)
        if not mark or f is None or abs(delta) < max(min_order, float(getattr(f, "min_notional", 0) or 0)):
            continue
        qty, err = round_qty(abs(delta) / mark, f)
        if err or qty <= 0:
            continue
        if float(qty) * mark < float(getattr(f, "min_notional", 0) or 0):
            # Округление вниз до шага увело ордер под минимум биржи: он был бы отклонён — и так каждый час
            # (шаг 0,1 при цене 40: разница 7 USDT → 0,1 → 4 USDT < 5). Это пыль, а не непрошедший ордер.
            continue
        out.append(Order(s, "Buy" if delta > 0 else "Sell", qty, reduce_only=False))
    return out


def untradeable(targets_usdt: Mapping[str, float], marks: Mapping[str, float], filters: Mapping[str, object]) -> list[str]:
    """
    Монеты с ненулевой целью, которые нельзя довести без цены (mark ≤ 0 — клиент так сообщает о сбое)
    или параметров инструмента. До 29.09 orders_to_target молча их пропускал, и неделя считалась сделанной.
    """
    return sorted(s for s, v in targets_usdt.items()
                  if abs(v) >= 1e-9 and (not (marks.get(s) or 0) > 0 or filters.get(s) is None))


def close_order(symbol: str, qty_have: float) -> Order:
    """Закрытие позиции целиком: объём — ровно размер позиции (он уже кратен шагу биржи), reduce_only."""
    return Order(symbol, "Sell" if qty_have > 0 else "Buy", Decimal(str(abs(qty_have))), reduce_only=True)


def leftover_orders(positions_qty: Mapping[str, float], last_weights: Mapping[str, float], traded: set) -> list[Order]:
    """
    Хвосты: позиции по монетам, которыми исполнитель торговал раньше, но которых нет в целях последней
    ребалансировки, — закрыть точным объёмом. Чужие монеты (не из журнала исполнителя) не трогаются:
    И14 живёт на счёте бота.
    """
    return [close_order(s, q) for s, q in sorted(positions_qty.items()) if q and s in traded and s not in last_weights]


def next_rebalance(now_ms: int) -> int:
    """Ближайший понедельник 00:00 UTC строго после now_ms."""
    return mx.mondays(now_ms + 1, now_ms + 1 + WEEK_MS)[0]


def monday_of(now_ms: int) -> int:
    """Понедельник 00:00 UTC недели, в которую попадает now_ms."""
    d = datetime.fromtimestamp(now_ms / 1000, UTC)
    monday = (d - timedelta(days=d.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    return int(monday.timestamp() * 1000)


def due_rebalance(now_ms: int, last_done_t: int | None) -> int | None:
    """
    Момент t понедельника, чью ребалансировку пора выполнить: последний понедельник ≤ now, если
    прошло ≥ REBALANCE_DELAY_MS, тот же день (UTC) ещё идёт и она ещё не сделана. Иначе None.
    """
    t = monday_of(now_ms)
    if now_ms - t < REBALANCE_DELAY_MS or now_ms - t >= mx.DAY_MS or (last_done_t is not None and last_done_t >= t):
        return None
    return t


def drawdown_halt(peak_equity: float, equity: float, capital: float) -> bool:
    return peak_equity - equity > MAX_DRAWDOWN * capital
