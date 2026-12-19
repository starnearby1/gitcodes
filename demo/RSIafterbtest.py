# -*- coding: utf-8 -*-
# FU_test.py V3.6 —— 实盘/模拟盘版
# 在 V3.5 基础上修复：
#   1. check_breakeven 在 entry_price=0 时用当前价恢复 entry_price，隔夜单可正常平仓。
#   2. on_trade 平仓成交后清零 entry_price。
#   3. __init__ 初始化 _open_source。
#   4. on_trade 平仓方向用 trade 的 direction 判断，不依赖 real_net 符号。

from pythongo.base import BaseParams, BaseState, Field
from pythongo.ui import BaseStrategy
from pythongo.utils import KLineGenerator
from pythongo.classdef import TickData, KLineData
from pythongo.infini import send_order
from typing import Optional
import datetime
import time


class Params(BaseParams):
    exchange: str = Field(default="SHFE", title="Exchange")
    instrument_id: str = Field(default="fu2701", title="Instrument")
    boll_period: int = Field(default=20, title="BOLL Period")
    boll_dev: float = Field(default=2.0, title="BOLL Dev")
    boll_m1_period: int = Field(default=5, title="BOLL M1 Period")
    boll_m2_period: int = Field(default=10, title="BOLL M2 Period")
    boll_m_dev: float = Field(default=2.0, title="BOLL M Dev")
    bbi_m1: int = Field(default=3, title="BBI M1")
    bbi_m2: int = Field(default=6, title="BBI M2")
    bbi_m3: int = Field(default=12, title="BBI M3")
    bbi_m4: int = Field(default=24, title="BBI M4")
    rsi1_period: int = Field(default=6, title="RSI1 Period")
    rsi2_period: int = Field(default=12, title="RSI2 Period")
    rsi3_period: int = Field(default=24, title="RSI3 Period")
    rsi_check_start_bar: int = Field(default=10, title="RSI Check Start Bar")
    rsi_check_end_bar: int = Field(default=31, title="RSI Check End Bar")
    rsi_check_second: int = Field(default=40, title="RSI Check Second")
    max_lots: int = Field(default=5, title="最大持仓手数")
    breakeven_offset: int = Field(default=5, title="Breakeven Offset")
    reject_cooldown: int = Field(default=30, title="报错冷却秒数")
    cancel_timeout: int = Field(default=120, title="未成交撤单秒数")


class State(BaseState):
    position: int = Field(default=0, title="真实净持仓")
    boll_up: str = Field(default="0", title="BOLL Up")
    boll_low: str = Field(default="0", title="BOLL Low")
    bbi: str = Field(default="0", title="BBI")
    rsi1: str = Field(default="0", title="RSI1")
    rsi2: str = Field(default="0", title="RSI2")
    rsi3: str = Field(default="0", title="RSI3")
    last_signal: str = Field(default="", title="Last Signal")


class RSIafterbtest(BaseStrategy):
    """燃油1分钟策略 —— 实盘/模拟盘版"""

    _OPEN_TIMES = [(9, 0), (10, 30), (13, 30), (21, 0)]
    _WINDOW_END_TIMES = [(9, 30), (11, 0), (14, 0), (21, 30)]

    def __init__(self) -> None:
        super().__init__()
        self.params_map = Params()
        self.state_map = State()
        self.investor = getattr(self, "investor", "")
        self.kline_generator: Optional[KLineGenerator] = None
        self.kline_opens: list[float] = []
        self.kline_highs: list[float] = []
        self.kline_lows: list[float] = []
        self.kline_closes: list[float] = []
        self.boll_up = 0.0
        self.boll_mid = 0.0
        self.boll_low = 0.0
        self.boll_m1_up = 0.0
        self.boll_m1_mid = 0.0
        self.boll_m1_low = 0.0
        self.boll_m2_up = 0.0
        self.boll_m2_mid = 0.0
        self.boll_m2_low = 0.0
        self.bbi_line = 0.0
        self.bbi_history: list[float] = []
        self.rsi1_closed: list[float] = []
        self.rsi2_closed: list[float] = []
        self.rsi3_closed: list[float] = []
        self.rsi1_cur = 0.0
        self.rsi2_cur = 0.0
        self.rsi3_cur = 0.0
        self._cur_bar_checked: bool = False
        self._cur_bar_index: int = 0
        self.entry_price = 0.0
        self.breakeven_done = False
        self.signal = 0
        self._last_tick_time: Optional[datetime.time] = None
        self._pending_orders: dict = {}
        self._reject_until: float = 0.0
        self._cached_real_net: int = 0
        self._last_pos_query: float = 0.0
        self._handled_window_ends: set = set()
        self._pending_open: Optional[dict] = None
        self._last_red3_ts: float = -9999.0
        self._last_black3_ts: float = -9999.0
        self._3soldier_cooldown: float = 180.0
        self._block_open_until: float = 0.0
        self._last_close_trade_id = None
        self._rsi_close_direction: str = ""
        self._rsi_close_time: float = 0.0
        self._open_this_tick: bool = False
        self._last_open_tick_time: float = 0.0
        self._open_source: str = ""

    @property
    def main_indicator_data(self) -> dict:
        return {
            "BBI": self.bbi_line,
            "BOLL_M1_UP": self.boll_m1_up, "BOLL_M1_MID": self.boll_m1_mid, "BOLL_M1_LOW": self.boll_m1_low,
            "BOLL_M2_UP": self.boll_m2_up, "BOLL_M2_MID": self.boll_m2_mid, "BOLL_M2_LOW": self.boll_m2_low,
            "RSI1": self.rsi1_cur, "RSI2": self.rsi2_cur, "RSI3": self.rsi3_cur,
        }

    @property
    def sub_indicator_data(self) -> dict:
        return {"BOLL_UP": self.boll_up, "BOLL_MID": self.boll_mid, "BOLL_LOW": self.boll_low}

    @property
    def _is_locked(self) -> bool:
        return bool(self._pending_orders) or time.time() < self._reject_until

    def on_start(self) -> None:
        self.kline_generator = KLineGenerator(
            callback=self.on_kline,
            exchange=self.params_map.exchange,
            instrument_id=self.params_map.instrument_id,
            style="M1",
        )
        self.kline_generator.push_history_data()
        super().on_start()
        net = self.get_real_net_pos(force=True)
        if net != 0 and self.entry_price <= 0:
            self.output(f"[START_HOLDING] 启动时有持仓 net={net}，entry_price 待首个 tick 恢复")
        self.output(f"[START] FU_test V3.6 | max_lots={self.params_map.max_lots} "
                    f"breakeven={self.params_map.breakeven_offset} "
                    f"cancel_timeout={self.params_map.cancel_timeout}s")

    def on_stop(self) -> None:
        super().on_stop()
        self.output(f"[STOP] FU_test | pending={self._pending_orders} "
                    f"pending_open={self._pending_open}")

    def get_real_net_pos(self, force: bool = False) -> int:
        now = time.time()
        if not force and now - self._last_pos_query < 1.0:
            return self._cached_real_net
        self._last_pos_query = now
        try:
            kwargs = dict(
                instrument_id=self.params_map.instrument_id,
                hedgeflag="1",
                investor=self.investor,
            )
            try:
                pos = self.get_position(simple=True, **kwargs)
            except TypeError:
                pos = self.get_position(**kwargs)
            if pos is None:
                self._cached_real_net = 0
                return 0
            net = getattr(pos, "net_position", None)
            if net is None:
                net = getattr(pos, "position", None)
            self._cached_real_net = int(net) if net is not None else 0
            return self._cached_real_net
        except Exception as e:
            self.output(f"[WARN] get_position error: {e}")
            return self._cached_real_net

    def _data_time(self, obj) -> Optional[datetime.time]:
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

    def _data_datetime(self, obj) -> Optional[datetime.datetime]:
        for attr in ("datetime", "update_time", "time"):
            val = getattr(obj, attr, None)
            if val is None:
                continue
            if isinstance(val, datetime.datetime):
                return val
            if isinstance(val, datetime.time):
                return datetime.datetime.combine(datetime.date.today(), val)
            if isinstance(val, str):
                for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
                    try:
                        return datetime.datetime.strptime(val, fmt)
                    except ValueError:
                        continue
        return None

    def is_in_open_window(self, t: datetime.time) -> bool:
        now_sec = t.hour * 3600 + t.minute * 60 + t.second
        for oh, om in self._OPEN_TIMES:
            open_sec = oh * 3600 + om * 60
            diff = now_sec - open_sec
            if 4 * 60 <= diff <= 31 * 60:
                return True
        return False

    def is_in_trading_hours(self, t: datetime.time) -> bool:
        sessions = [(datetime.time(9, 0), datetime.time(10, 15)),
                    (datetime.time(10, 30), datetime.time(11, 30)),
                    (datetime.time(13, 30), datetime.time(15, 0)),
                    (datetime.time(21, 0), datetime.time(23, 0))]
        return any(start <= t <= end for start, end in sessions)

    def _cancel_pending(self, oid, info: dict, tag: str) -> None:
        try:
            self.cancel_order(order_id=oid)
            info["cancel_sent"] = True
            self.output(f"[{tag}] id={oid} elapsed={time.time() - info['ts']:.1f}s")
        except Exception as e:
            self.output(f"[CANCEL_EXC] id={oid} tag={tag} {e}")

    def check_order_timeout(self) -> None:
        now = time.time()
        timeout = self.params_map.cancel_timeout
        for oid, info in list(self._pending_orders.items()):
            if info.get("cancel_sent"):
                continue
            if now - info["ts"] >= timeout:
                self._cancel_pending(oid, info, "CANCEL_TIMEOUT")

    def check_window_end_cancel(self, t: datetime.time) -> None:
        now_sec = t.hour * 3600 + t.minute * 60 + t.second
        for eh, em in self._WINDOW_END_TIMES:
            end_sec = eh * 3600 + em * 60
            if 0 <= now_sec - end_sec <= 3 and end_sec not in self._handled_window_ends:
                self._handled_window_ends.add(end_sec)
                for oid, info in list(self._pending_orders.items()):
                    if not info.get("cancel_sent"):
                        self._cancel_pending(oid, info, "WINDOW_END_CANCEL")

    def _calc_rsi_series(self, closes: list[float], period: int) -> Optional[float]:
        if len(closes) < period + 1:
            return None
        gains, losses = [], []
        for i in range(1, len(closes)):
            diff = closes[i] - closes[i - 1]
            if diff > 0:
                gains.append(diff); losses.append(0.0)
            else:
                gains.append(0.0); losses.append(-diff)
        avg_gain = sum(gains[:period]) / period
        avg_loss = sum(losses[:period]) / period
        for i in range(period, len(gains)):
            avg_gain = (avg_gain * (period - 1) + gains[i]) / period
            avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        if avg_loss == 0:
            return 100.0
        rs = avg_gain / avg_loss
        return 100.0 - 100.0 / (1.0 + rs)

    def _update_rsi_on_kline_close(self, close_price: float) -> None:
        closes = self.kline_closes
        for period, closed_list, cur_attr in [
            (self.params_map.rsi1_period, self.rsi1_closed, "rsi1_cur"),
            (self.params_map.rsi2_period, self.rsi2_closed, "rsi2_cur"),
            (self.params_map.rsi3_period, self.rsi3_closed, "rsi3_cur"),
        ]:
            v = self._calc_rsi_series(closes, period)
            if v is not None:
                closed_list.append(v)
                setattr(self, cur_attr, v)
                if len(closed_list) > 100:
                    closed_list.pop(0)

    def _calc_rsi1_with_temp(self, temp_price: float) -> Optional[float]:
        closes = self.kline_closes + [temp_price]
        if len(closes) >= self.params_map.rsi1_period + 1:
            self.output(f"[RSI_CALC] closes_tail={closes[-(self.params_map.rsi1_period + 1):]} temp={temp_price}")
        return self._calc_rsi_series(closes, self.params_map.rsi1_period)

    def _get_bar_index_in_session(self, dt: datetime.datetime) -> int:
        for oh, om in self._OPEN_TIMES:
            open_dt = dt.replace(hour=oh, minute=om, second=0, microsecond=0)
            diff_sec = (dt - open_dt).total_seconds()
            if 0 <= diff_sec < 31 * 60:
                return int(diff_sec // 60) + 1
        return 0

    def _rsi_same_direction_cooldown(self, direction: str) -> bool:
        if not self._rsi_close_direction:
            return False
        if direction != self._rsi_close_direction:
            return False
        return time.time() - self._rsi_close_time < 180.0

    def _check_rsi_on_tick(self, tick: TickData, tick_dt: datetime.datetime) -> None:
        bar_idx = self._get_bar_index_in_session(tick_dt)
        if bar_idx <= 0 or not (self.params_map.rsi_check_start_bar <= bar_idx <= self.params_map.rsi_check_end_bar):
            return

        bar_open_sec = (bar_idx - 1) * 60
        for oh, om in self._OPEN_TIMES:
            open_dt = tick_dt.replace(hour=oh, minute=om, second=0, microsecond=0)
            diff_sec = (tick_dt - open_dt).total_seconds()
            if 0 <= diff_sec < 31 * 60:
                break
        else:
            return

        if self._cur_bar_checked and self._cur_bar_index == bar_idx:
            return

        temp_rsi1 = self._calc_rsi1_with_temp(tick.last_price)
        if temp_rsi1 is None or len(self.rsi1_closed) < 2:
            return

        r_prev2 = self.rsi1_closed[-2]
        r_prev1 = self.rsi1_closed[-1]
        r_cur = temp_rsi1
        if int(tick_dt.second) == self.params_map.rsi_check_second:
            self.output(f"[RSI_40S] bar={bar_idx} prev2={r_prev2:.2f} prev1={r_prev1:.2f} cur={r_cur:.2f}")

        def _trigger(direction: str, reason: str) -> None:
            self.output(f"[RSI_SIGNAL] {direction} bar={bar_idx} {reason} cur={r_cur:.2f}")
            if self._rsi_same_direction_cooldown(direction):
                self.output(f"[RSI_SKIP] {direction} RSI同向冷却中，跳过开仓")
                self._cur_bar_checked = True
                self._cur_bar_index = bar_idx
                return
            self.open_position(direction, tick.last_price, reason, skip_window_check=False,
                               source="rsi")
            self._cur_bar_checked = True
            self._cur_bar_index = bar_idx

        if r_cur > 80:
            _trigger("long", "RSI1_Long_C")
            return
        if r_cur < 20:
            _trigger("short", "RSI1_Short_C")
            return

        if diff_sec < bar_open_sec + self.params_map.rsi_check_second:
            return

        if r_prev2 > 60 and r_prev1 > 60 and r_cur > 60:
            _trigger("long", "RSI1_Long_A")
            return
        if r_prev2 < 30 and r_prev1 < 30 and r_cur < 30:
            _trigger("short", "RSI1_Short_A")
            return

        if r_prev1 > 70 and r_cur > 70:
            _trigger("long", "RSI1_Long_B")
            return
        if r_prev1 < 20 and r_cur < 20:
            _trigger("short", "RSI1_Short_B")
            return

    def on_tick(self, tick: TickData) -> None:
        super().on_tick(tick)
        if self.kline_generator:
            self.kline_generator.tick_to_kline(tick)

        tick_time = self._data_time(tick) or datetime.datetime.now().time()
        tick_dt = self._data_datetime(tick) or datetime.datetime.now()
        self._last_tick_time = tick_time
        self._open_this_tick = False

        self.check_order_timeout()
        self.check_window_end_cancel(tick_time)
        self.check_breakeven(tick)
        self._check_rsi_on_tick(tick, tick_dt)

        real_net = self.get_real_net_pos()
        self.state_map.position = real_net

    def _try_set_pending(self, direction: str, reason: str) -> None:
        if self._pending_open is not None:
            self.output(f"[SIGNAL_IGNORED] {reason} 已有挂起 {self._pending_open['reason']}，先到先得")
            return
        self._pending_open = {"direction": direction, "reason": reason}
        self.output(f"[SIGNAL] {reason} 挂起等下一根开盘")

    def on_kline(self, kline: KLineData) -> None:
        kline_dt = getattr(kline, "datetime", None)
        self.output(f"[KLINE_RAW] t={getattr(kline, 'time', None)} dt={kline_dt} open={kline.open} close={kline.close}")

        if self._pending_open is not None:
            sig = self._pending_open
            self._pending_open = None
            self.output(f"[PENDING_OPEN_EXEC] {sig['reason']} -> 本根open={kline.open}")
            self.open_position(sig["direction"], kline.open, sig["reason"] + "_NextOpen",
                               skip_window_check=False, source="other")

        self.kline_opens.append(kline.open)
        self.kline_highs.append(kline.high)
        self.kline_lows.append(kline.low)
        self.kline_closes.append(kline.close)
        max_need = max(
            self.params_map.boll_period,
            self.params_map.boll_m1_period,
            self.params_map.boll_m2_period,
            self.params_map.bbi_m1, self.params_map.bbi_m2,
            self.params_map.bbi_m3, self.params_map.bbi_m4,
            self.params_map.rsi1_period + 5,
            self.params_map.rsi2_period + 5,
            self.params_map.rsi3_period + 5,
        ) + 5
        if len(self.kline_closes) > max_need:
            for arr in (self.kline_opens, self.kline_highs, self.kline_lows, self.kline_closes, self.bbi_history):
                if arr:
                    arr.pop(0)
        self.update_boll()
        self.update_bbi()
        self.bbi_history.append(self.bbi_line)
        if len(self.bbi_history) > max_need:
            self.bbi_history.pop(0)

        self._update_rsi_on_kline_close(kline.close)
        self._cur_bar_checked = False

        self.state_map.boll_up = f"{self.boll_up:.2f}"
        self.state_map.boll_low = f"{self.boll_low:.2f}"
        self.state_map.bbi = f"{self.bbi_line:.2f}"
        self.state_map.rsi1 = f"{self.rsi1_cur:.2f}"
        self.state_map.rsi2 = f"{self.rsi2_cur:.2f}"
        self.state_map.rsi3 = f"{self.rsi3_cur:.2f}"
        self.widget.recv_kline({
            "kline": kline, "signal": self.signal,
            **self.main_indicator_data, **self.sub_indicator_data,
        })

        if not self.trading:
            return

        kline_time = self._data_time(kline) or datetime.datetime.now().time()
        if self._last_tick_time is None:
            self._last_tick_time = kline_time
        in_window = self.is_in_open_window(kline_time)

        real_net = self.get_real_net_pos()
        self.state_map.position = real_net
        position_full = abs(real_net) >= self.params_map.max_lots

        if in_window and self.bbi_line > 0 and len(self.kline_closes) >= 2 and len(self.bbi_history) >= 2:
            prev_close, cur_close = self.kline_closes[-2], self.kline_closes[-1]
            prev_line = self.bbi_history[-2]
            if prev_close <= prev_line and cur_close > self.bbi_line:
                self.output(f"[BBI_CROSS] long 收盘价={cur_close} 即时下单")
                if not position_full:
                    self.open_position("long", cur_close, "TouchBBI_Long",
                                       skip_window_check=False, source="other")
            elif prev_close >= prev_line and cur_close < self.bbi_line:
                self.output(f"[BBI_CROSS] short 收盘价={cur_close} 即时下单")
                if not position_full:
                    self.open_position("short", cur_close, "TouchBBI_Short",
                                       skip_window_check=False, source="other")

        if len(self.kline_closes) >= 3 and self.boll_up > 0:
            o1, o2, o3 = self.kline_opens[-3], self.kline_opens[-2], self.kline_opens[-1]
            c1, c2, c3 = self.kline_closes[-3], self.kline_closes[-2], self.kline_closes[-1]
            ksec = kline_time.hour * 3600 + kline_time.minute * 60 + kline_time.second
            h3 = self.kline_highs[-1]
            l3 = self.kline_lows[-1]
            self.output(f"[3SOLDIER] o={o1},{o2},{o3} c={c1},{c2},{c3} h3={h3} l3={l3} boll_up={self.boll_up:.2f} boll_low={self.boll_low:.2f} ksec={ksec}")
            if in_window and not position_full:
                if (c1 > o1 and c2 > o2 and c3 > o3 and c3 > c2 and h3 >= self.boll_up):
                    if ksec - self._last_red3_ts >= self._3soldier_cooldown:
                        self._last_red3_ts = ksec
                        self._try_set_pending("long", "Red3_TouchUp")
                    else:
                        self.output(f"[SIGNAL_DEDUP] Red3_TouchUp 距上次 {ksec - self._last_red3_ts:.0f}s < 180s，忽略")
                elif (c1 < o1 and c2 < o2 and c3 < o3 and c3 < c2 and l3 <= self.boll_low):
                    if ksec - self._last_black3_ts >= self._3soldier_cooldown:
                        self._last_black3_ts = ksec
                        self._try_set_pending("short", "Black3_TouchLow")
                    else:
                        self.output(f"[SIGNAL_DEDUP] Black3_TouchLow 距上次 {ksec - self._last_black3_ts:.0f}s < 180s，忽略")

    def _calc_boll(self, period: int, dev: float):
        if len(self.kline_closes) < period:
            return None, None, None
        closes = self.kline_closes[-period:]
        mid = sum(closes) / period
        std = (sum((x - mid) ** 2 for x in closes) / period) ** 0.5
        return mid + dev * std, mid, mid - dev * std

    def update_boll(self) -> None:
        up, mid, low = self._calc_boll(self.params_map.boll_period, self.params_map.boll_dev)
        if mid is not None:
            self.boll_up, self.boll_mid, self.boll_low = up, mid, low
        up, mid, low = self._calc_boll(self.params_map.boll_m1_period, self.params_map.boll_m_dev)
        if mid is not None:
            self.boll_m1_up, self.boll_m1_mid, self.boll_m1_low = up, mid, low
        up, mid, low = self._calc_boll(self.params_map.boll_m2_period, self.params_map.boll_m_dev)
        if mid is not None:
            self.boll_m2_up, self.boll_m2_mid, self.boll_m2_low = up, mid, low

    def update_bbi(self) -> None:
        periods = [self.params_map.bbi_m1, self.params_map.bbi_m2,
                   self.params_map.bbi_m3, self.params_map.bbi_m4]
        need = max(periods)
        if len(self.kline_closes) < need:
            return
        mas = [sum(self.kline_closes[-p:]) / p for p in periods]
        self.bbi_line = sum(mas) / len(mas)

    def open_position(self, direction: str, price: float, reason: str,
                      skip_window_check: bool = False, source: str = "other") -> None:
        if not self.trading:
            return
        if self._open_this_tick:
            self.output(f"[SKIP] 本tick已开仓 {reason}")
            return
        if time.time() < self._block_open_until:
            self.output(f"[SKIP] 平仓冷却中 {reason}")
            return
        if time.time() < self._reject_until:
            self.output(f"[SKIP_COOLDOWN] {reason} 冷却剩余={self._reject_until - time.time():.1f}s，不发单")
            return

        real_net = self.get_real_net_pos(force=True)
        if abs(real_net) >= self.params_map.max_lots:
            self.output(f"[SKIP] 持仓已达上限 {real_net}，拒绝开仓")
            return
        can_open = self.params_map.max_lots - abs(real_net)
        if can_open <= 0:
            return

        check_time = self._last_tick_time or datetime.datetime.now().time()
        if not self.is_in_trading_hours(check_time):
            self.output(f"[SKIP] 非交易时段 time={check_time}")
            return
        if not skip_window_check and not self.is_in_open_window(check_time):
            self.output(f"[SKIP] 非开仓窗口 time={check_time}")
            return

        order_dir = "0" if direction == "long" else "1"
        self.output(f"[ORDER_REQ] {reason} dir={direction} lots={can_open} price={price} real_net={real_net} src={source}")
        try:
            order_id = send_order(
                strategy_id=self.strategy_id,
                exchange=self.params_map.exchange,
                instrument_id=self.params_map.instrument_id,
                volume=can_open,
                price=price,
                direction=order_dir,
                order_type="0",
                investor=self.investor,
                hedgeflag="1",
                offset="0",
                market=False,
                memo=f"FU_test_{reason}",
            )
        except Exception as e:
            self.output(f"[ORDER_EXC] {e}")
            self._reject_until = time.time() + self.params_map.reject_cooldown
            return
        self.output(f"[ORDER_RSP] order_id={order_id}")
        if order_id != -1:
            self._pending_orders[order_id] = {"ts": time.time(), "cancel_sent": False}
            self.entry_price = price
            self.breakeven_done = False
            self.signal = 1 if direction == "long" else -1
            self.state_map.last_signal = reason
            self._open_source = source
            self._open_this_tick = True
            self._cached_real_net = real_net + (can_open if direction == "long" else -can_open)
            self._last_pos_query = 0
            self.output(f"[OPEN_OK] {direction} {can_open}@{price}")
        else:
            self._reject_until = time.time() + 1.0

    def on_order(self, order) -> None:
        super().on_order(order)
        oid = getattr(order, "order_id", None)
        status = str(getattr(order, "status", ""))
        self.output(f"[STATUS_RAW] {repr(status)} | id={oid}")
        self.output(f"[ORDER] id={oid} status={status}")
        terminal = ("全部成交", "已撤", "拒单", "部成已撤", "废单", "错误")
        is_terminal = any(k in status for k in terminal) or status in ("5", "8", "9", "10")
        if is_terminal and oid in self._pending_orders:
            self._pending_orders.pop(oid, None)
            self.output(f"[UNLOCK] id={oid} status={status}")
        if ("拒" in status or "错误" in status or ("撤" in status and "全部成交" not in status)):
            self._reject_until = time.time() + self.params_map.reject_cooldown
            self.output(f"[COOLDOWN] {self.params_map.reject_cooldown}s")

    def on_trade(self, trade) -> None:
        super().on_trade(trade)
        oid = getattr(trade, "order_id", None)
        trade_id = getattr(trade, "trade_id", None)
        self.signal = 0
        self._last_pos_query = 0

        offset = str(getattr(trade, "offset", ""))
        direction = str(getattr(trade, "direction", ""))
        is_close = bool(offset) and (offset != "0") and ("平" in offset or offset in ("1", "2", "3", "4"))

        if is_close and self._pending_open is not None:
            cleared = self._pending_open
            self._pending_open = None
            self.output(f"[PENDING_CLEAR] 平仓成交，作废平仓前挂起信号 {cleared['reason']}")

        real_net = self.get_real_net_pos(force=True)
        self.output(f"[TRADE] id={oid} dir={direction} offset={offset} "
                    f"price={trade.price} vol={trade.volume} real_net_after={real_net} "
                    f"pending={list(self._pending_orders.keys())}")

        if is_close:
            self._cached_real_net = 0
            self._last_pos_query = 0
            self._pending_orders.clear()
            if trade_id != self._last_close_trade_id:
                self._last_close_trade_id = trade_id
                self._block_open_until = time.time() + 1.0
                self._reject_until = max(self._reject_until, time.time() + 1.0)
                # 平仓方向用 trade.direction 判断：卖平(1/卖/sell)平的是多单，买平(0/买/buy)平的是空单
                is_sell = direction in ("1", "卖", "sell")
                prev_dir = "long" if is_sell else "short"
                self.entry_price = 0.0
                if getattr(self, "_open_source", "") == "rsi":
                    self._rsi_close_direction = prev_dir
                    self._rsi_close_time = time.time()
                    self.output(f"[RSI_CLOSE_COOLDOWN] RSI {prev_dir} 平仓，同向冷却 3 分钟")
                self.output("[UNLOCK_ALL] 平仓成交，强制净持仓归零，清空挂单锁，冷却 1 秒")
        else:
            self._cached_real_net = real_net
            self._last_pos_query = 0

    def on_error(self, error) -> None:
        super().on_error(error)
        self.output(f"[ERROR] {error}")
        self._pending_orders.clear()
        self._reject_until = time.time() + self.params_map.reject_cooldown

    def check_breakeven(self, tick: TickData) -> None:
        real_net = self.get_real_net_pos(force=True)
        if real_net == 0:
            return

        price = tick.last_price
        offset = self.params_map.breakeven_offset

        tick_time = self._data_time(tick) or datetime.datetime.now().time()
        tick_sec = tick_time.hour * 3600 + tick_time.minute * 60 + tick_time.second
        is_session_open = False
        for oh, om in self._OPEN_TIMES:
            open_sec = oh * 3600 + om * 60
            if 0 <= tick_sec - open_sec <= 60:
                is_session_open = True
                break

        if self.entry_price <= 0:
            self.entry_price = price
            self.output(f"[ENTRY_PRICE_RECOVER] entry_price=0，用当前价恢复 entry={self.entry_price} real_net={real_net}")
            return

        self.output(f"[BREAKEVEN_CHECK] entry={self.entry_price} price={price} real_net={real_net} done={self.breakeven_done}")

        if is_session_open:
            if real_net > 0 and price >= self.entry_price + offset:
                self.output(f"[SESSION_OPEN_CLOSE] long 开盘首分钟盈利平仓 entry={self.entry_price} price={price}")
                self.breakeven_done = True
                self.close_all("SessionOpenLongClose", real_net)
                return
            if real_net < 0 and price <= self.entry_price - offset:
                self.output(f"[SESSION_OPEN_CLOSE] short 开盘首分钟盈利平仓 entry={self.entry_price} price={price}")
                self.breakeven_done = True
                self.close_all("SessionOpenShortClose", real_net)
                return

        if self.breakeven_done:
            return

        if real_net > 0 and price >= self.entry_price + offset:
            self.breakeven_done = True
            self.close_all("LongBreakeven", real_net)
        elif real_net < 0 and price <= self.entry_price - offset:
            self.breakeven_done = True
            self.close_all("ShortBreakeven", real_net)

    def close_all(self, reason: str, real_net: int) -> None:
        if real_net == 0:
            return
        volume = abs(real_net)
        order_dir = "sell" if real_net > 0 else "buy"
        self.output(f"[CLOSE_REQ] {reason} volume={volume} dir={order_dir} real_net={real_net}")
        try:
            order_id = self.auto_close_position(
                exchange=self.params_map.exchange,
                instrument_id=self.params_map.instrument_id,
                volume=volume,
                price=0,
                order_direction=order_dir,
                order_type="GFD",
                investor=self.investor,
                hedgeflag="1",
                shfe_close_first=False,
                market=True,
                memo=f"FU_test_{reason}",
            )
        except Exception as e:
            self.output(f"[CLOSE_EXC] {e}")
            self.breakeven_done = False
            self._reject_until = time.time() + 1.0
            return
        self.output(f"[CLOSE_RSP] order_id={order_id}")
        if order_id is not None and order_id != -1:
            self._pending_orders[order_id] = {"ts": time.time(), "cancel_sent": False}
            self.output(f"[CLOSE_OK] {volume}lots")
        else:
            self.breakeven_done = False
            self._reject_until = time.time() + 1.0
            self.output(f"[CLOSE_FAIL] order_id={order_id}，冷却1s")