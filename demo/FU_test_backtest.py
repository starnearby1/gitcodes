# -*- coding: utf-8 -*-
# 文件名: FU_test_backtest.py
# 用途: 回测专用，时段判断使用数据自带时间，不依赖系统 now()

from pythongo.base import BaseParams, BaseState, Field
from pythongo.ui import BaseStrategy
from pythongo.utils import KLineGenerator
from pythongo.classdef import TickData, KLineData
from pythongo.infini import send_order
from typing import Optional
import datetime


class Params(BaseParams):
    exchange: str = Field(default="SHFE", title="Exchange")
    instrument_id: str = Field(default="fu2701", title="Instrument")
    boll_period: int = Field(default=20, title="BOLL Period")
    boll_dev: float = Field(default=2.0, title="BOLL Dev")
    niu_xiong_period: int = Field(default=20, title="EMA Period")
    open_lots: int = Field(default=5, title="Open Lots")
    breakeven_offset: int = Field(default=15, title="Breakeven Offset")


class State(BaseState):
    position: int = Field(default=0, title="Net Pos")
    boll_up: str = Field(default="0", title="BOLL Up")
    boll_low: str = Field(default="0", title="BOLL Low")
    niu_xiong: str = Field(default="0", title="EMA")
    last_signal: str = Field(default="", title="Last Signal")


class FU_test_backtest(BaseStrategy):
    """燃油1分钟策略 - 回测版"""

    def __init__(self) -> None:
        super().__init__()
        self.params_map = Params()
        self.state_map = State()
        self.kline_generator: Optional[KLineGenerator] = None
        self.kline_opens: list[float] = []
        self.kline_highs: list[float] = []
        self.kline_lows: list[float] = []
        self.kline_closes: list[float] = []
        self.boll_up = 0.0
        self.boll_mid = 0.0
        self.boll_low = 0.0
        self.niu_xiong_line = 0.0
        self.net_pos = 0
        self.entry_price = 0.0
        self.breakeven_done = False
        self.last_tick_key: str = ""
        self._probe_done = False

    def on_start(self) -> None:
        self.kline_generator = KLineGenerator(
            callback=self.on_kline,
            exchange=self.params_map.exchange,
            instrument_id=self.params_map.instrument_id,
            style="M1",
        )
        self.kline_generator.push_history_data()
        super().on_start()
        self.output(f"[START_BT] inst={self.params_map.instrument_id}")

    def on_stop(self) -> None:
        super().on_stop()
        self.output(f"[STOP_BT] final_net_pos={self.net_pos}")

    # ---------- 回测时间提取：只用数据自带字段 ----------
    def _bt_time(self, obj) -> Optional[datetime.time]:
        for attr in ("datetime", "update_time", "time"):
            val = getattr(obj, attr, None)
            if val is None:
                continue
            if isinstance(val, datetime.datetime):
                return val.time()
            if isinstance(val, datetime.time):
                return val
            if isinstance(val, str):
                for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f",
                            "%H:%M:%S", "%H:%M:%S.%f", "%H:%M"):
                    try:
                        return datetime.datetime.strptime(val, fmt).time()
                    except ValueError:
                        continue
        return None

    def _probe(self, obj, tag: str) -> None:
        if self._probe_done:
            return
        self._probe_done = True
        try:
            attrs = {k: v for k, v in getattr(obj, "__dict__", {}).items()
                     if any(s in k.lower() for s in ("time", "date", "day"))}
            self.output(f"[BT_PROBE_{tag}] {attrs}")
        except Exception as e:
            self.output(f"[BT_PROBE_{tag}_ERR] {e}")

    def _in_window(self, t: Optional[datetime.time]) -> bool:
        # 回测里如果取不到时间，默认放行，避免 0 成交
        if t is None:
            return True
        windows = [
            (datetime.time(21, 0), datetime.time(21, 30)),
            (datetime.time(9, 0), datetime.time(9, 30)),
            (datetime.time(10, 30), datetime.time(11, 0)),
            (datetime.time(13, 30), datetime.time(14, 0)),
        ]
        return any(start <= t <= end for start, end in windows)

    def on_tick(self, tick: TickData) -> None:
        super().on_tick(tick)
        if self.kline_generator:
            self.kline_generator.tick_to_kline(tick)
        self._probe(tick, "TICK")
        self.check_breakeven(tick)

        if not self.trading or self.net_pos != 0:
            return
        if not self._in_window(self._bt_time(tick)):
            return
        if self.niu_xiong_line <= 0:
            return

        tick_key = f"{getattr(tick, 'action_day', '')}_{getattr(tick, 'update_time', '')}_{tick.last_price}"
        if tick_key == self.last_tick_key:
            return
        self.last_tick_key = tick_key

        price = tick.last_price
        if price <= 0:
            return
        if price >= self.niu_xiong_line:
            self.open_position("long", price, "TouchEMA_Long")
        elif price <= self.niu_xiong_line:
            self.open_position("short", price, "TouchEMA_Short")

    def on_kline(self, kline: KLineData) -> None:
        self.kline_opens.append(kline.open)
        self.kline_highs.append(kline.high)
        self.kline_lows.append(kline.low)
        self.kline_closes.append(kline.close)

        max_need = max(self.params_map.boll_period, self.params_map.niu_xiong_period) + 5
        if len(self.kline_closes) > max_need:
            for arr in (self.kline_opens, self.kline_highs, self.kline_lows, self.kline_closes):
                arr.pop(0)

        self.update_boll()
        self.update_niu_xiong()
        self.state_map.position = self.net_pos
        self.state_map.boll_up = f"{self.boll_up:.2f}"
        self.state_map.boll_low = f"{self.boll_low:.2f}"
        self.state_map.niu_xiong = f"{self.niu_xiong_line:.2f}"

        if not self.trading or self.net_pos != 0:
            return
        if not self._in_window(self._bt_time(kline)):
            return
        if len(self.kline_closes) < 3 or self.boll_up <= 0:
            return

        o1, o2, o3 = self.kline_opens[-3], self.kline_opens[-2], self.kline_opens[-1]
        c1, c2, c3 = self.kline_closes[-3], self.kline_closes[-2], self.kline_closes[-1]
        red_three = (c1 > o1) and (c2 > o2) and (c3 > o3)
        black_three = (c1 < o1) and (c2 < o2) and (c3 < o3)

        if red_three and any(c >= self.boll_up for c in (c1, c2, c3)):
            self.open_position("long", kline.close, "Red3_TouchUp")
        elif black_three and any(c <= self.boll_low for c in (c1, c2, c3)):
            self.open_position("short", kline.close, "Black3_TouchLow")

    def update_boll(self) -> None:
        p = self.params_map.boll_period
        if len(self.kline_closes) < p:
            return
        closes = self.kline_closes[-p:]
        mid = sum(closes) / p
        std = (sum((x - mid) ** 2 for x in closes) / p) ** 0.5
        self.boll_mid = mid
        self.boll_up = mid + self.params_map.boll_dev * std
        self.boll_low = mid - self.params_map.boll_dev * std

    def update_niu_xiong(self) -> None:
        p = self.params_map.niu_xiong_period
        if len(self.kline_closes) < p:
            return
        mult = 2.0 / (p + 1)
        ema = self.kline_closes[0]
        for price in self.kline_closes[1:]:
            ema = (price - ema) * mult + ema
        self.niu_xiong_line = ema

    def open_position(self, direction: str, price: float, reason: str) -> None:
        if not self.trading or self.net_pos != 0:
            return
        lots = self.params_map.open_lots
        order_dir = "0" if direction == "long" else "1"
        self.output(f"[BT_ORDER_REQ] {reason} dir={direction} lots={lots} price={price}")
        order_id = send_order(
            strategy_id=self.strategy_id,
            exchange=self.params_map.exchange,
            instrument_id=self.params_map.instrument_id,
            volume=lots,
            price=price,
            direction=order_dir,
            order_type="0",
            investor="sim",
            hedgeflag="1",
            offset="0",
            market=False,
            memo=f"FU_test_{reason}",
        )
        self.output(f"[BT_ORDER_RSP] order_id={order_id}")
        if order_id != -1:
            self.entry_price = price
            self.breakeven_done = False
            self.state_map.last_signal = reason
            self.output(f"[BT_OPEN_OK] {direction} {lots}@{price}")
        else:
            self.output(f"[BT_OPEN_FAIL] {reason} order_id=-1")

    def on_order(self, order) -> None:
        super().on_order(order)
        self.output(f"[BT_ORDER] id={order.order_id} status={order.status} left={getattr(order, 'volume_left', '')}")

    def on_trade(self, trade) -> None:
        super().on_trade(trade)
        if trade.offset == "0":
            if trade.direction == "0":
                self.net_pos += trade.volume
            else:
                self.net_pos -= trade.volume
        else:
            if trade.direction == "1":
                self.net_pos -= trade.volume
            else:
                self.net_pos += trade.volume
        self.state_map.position = self.net_pos
        self.output(f"[BT_TRADE] id={getattr(trade, 'order_id', '')} dir={trade.direction} "
                    f"offset={trade.offset} price={trade.price} vol={trade.volume} net={self.net_pos}")

    def on_error(self, error) -> None:
        super().on_error(error)
        self.output(f"[BT_ERROR] {error}")

    def check_breakeven(self, tick: TickData) -> None:
        if self.net_pos == 0 or self.breakeven_done or self.entry_price <= 0:
            return
        price = tick.last_price
        offset = self.params_map.breakeven_offset
        if self.net_pos > 0 and price >= self.entry_price + offset:
            self.breakeven_done = True
            self.output(f"[BT_BREAKEVEN] long entry={self.entry_price} price={price}")
            self.close_all("LongBreakeven")
        elif self.net_pos < 0 and price <= self.entry_price - offset:
            self.breakeven_done = True
            self.output(f"[BT_BREAKEVEN] short entry={self.entry_price} price={price}")
            self.close_all("ShortBreakeven")

    def close_all(self, reason: str) -> None:
        if self.net_pos == 0:
            return
        volume = abs(self.net_pos)
        order_dir = "1" if self.net_pos > 0 else "0"
        order_id = send_order(
            strategy_id=self.strategy_id,
            exchange=self.params_map.exchange,
            instrument_id=self.params_map.instrument_id,
            volume=volume,
            price=0,
            direction=order_dir,
            order_type="1",
            investor="sim",
            hedgeflag="1",
            offset="1",
            market=True,
            memo=f"FU_test_{reason}",
        )
        self.output(f"[BT_CLOSE_RSP] order_id={order_id} | {reason}")