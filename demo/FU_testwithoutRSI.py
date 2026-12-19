# -*- coding: utf-8 -*-
# FU_test.py V2.6
# 在 V2.5 基础上：
#   1. 牛熊线 EMA 替换为 BBI（M1=3, M2=6, M3=12, M4=24，SMA 均值）
#   2. 新增双轨 BOLL（M1=5, M2=10，倍数共用 boll_m_dev=2.0），仅展示不参与信号
#   3. 三兵判断仍用主轨 BOLL（20, 2.0）不变
#   4. State.niu_xiong 改名 State.bbi
#   5. 保留 [KLINE_RAW] 临时诊断日志，确认时间戳约定后删除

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
    # BOLL 主轨
    boll_period: int = Field(default=20, title="BOLL Period")
    boll_dev: float = Field(default=2.0, title="BOLL Dev")
    # BOLL 双轨 M1/M2（仅展示）
    boll_m1_period: int = Field(default=5, title="BOLL M1 Period")
    boll_m2_period: int = Field(default=10, title="BOLL M2 Period")
    boll_m_dev: float = Field(default=2.0, title="BOLL M Dev")
    # BBI
    bbi_m1: int = Field(default=3, title="BBI M1")
    bbi_m2: int = Field(default=6, title="BBI M2")
    bbi_m3: int = Field(default=12, title="BBI M3")
    bbi_m4: int = Field(default=24, title="BBI M4")
    max_lots: int = Field(default=5, title="最大持仓手数")
    breakeven_offset: int = Field(default=5, title="Breakeven Offset")
    reject_cooldown: int = Field(default=30, title="报错冷却秒数")
    cancel_timeout: int = Field(default=120, title="未成交撤单秒数")


class State(BaseState):
    position: int = Field(default=0, title="真实净持仓")
    boll_up: str = Field(default="0", title="BOLL Up")
    boll_low: str = Field(default="0", title="BOLL Low")
    bbi: str = Field(default="0", title="BBI")
    last_signal: str = Field(default="", title="Last Signal")


class FU_testwoRSI(BaseStrategy):
    """燃油1分钟策略 - 持仓上限5手，委托终态才解锁"""

    _OPEN_TIMES = [(9, 0), (10, 30), (13, 30), (21, 0)]
    _WINDOW_END_TIMES = [(9, 30), (11, 0), (14, 0), (21, 30)]

    def __init__(self) -> None:
        super().__init__()
        self.params_map = Params()
        self.state_map = State()
        self.kline_generator: Optional[KLineGenerator] = None
        self.kline_opens: list[float] = []
        self.kline_highs: list[float] = []
        self.kline_lows: list[float] = []
        self.kline_closes: list[float] = []
        # BOLL 主轨
        self.boll_up = 0.0
        self.boll_mid = 0.0
        self.boll_low = 0.0
        # BOLL 双轨 M1/M2
        self.boll_m1_up = 0.0
        self.boll_m1_mid = 0.0
        self.boll_m1_low = 0.0
        self.boll_m2_up = 0.0
        self.boll_m2_mid = 0.0
        self.boll_m2_low = 0.0
        # BBI
        self.bbi_line = 0.0
        self.bbi_history: list[float] = []
        self.entry_price = 0.0
        self.breakeven_done = False
        self.signal = 0
        self._last_tick_time: Optional[datetime.time] = None
        self._pending_orders: dict = {}
        self._reject_until: float = 0.0
        self._cached_real_net: int = 0
        self._last_pos_query: float = 0.0
        self._handled_window_ends: set = set()
        # 待下一根K线开盘执行的信号（单槽，先到先得）
        self._pending_open: Optional[dict] = None
        # 三兵信号去重：同方向 3 分钟内不重复触发（按信号出现计时）
        self._last_red3_ts: float = -9999.0
        self._last_black3_ts: float = -9999.0
        self._3soldier_cooldown: float = 180.0

    @property
    def main_indicator_data(self) -> dict:
        return {
            "BBI": self.bbi_line,
            "BOLL_M1_UP": self.boll_m1_up,
            "BOLL_M1_MID": self.boll_m1_mid,
            "BOLL_M1_LOW": self.boll_m1_low,
            "BOLL_M2_UP": self.boll_m2_up,
            "BOLL_M2_MID": self.boll_m2_mid,
            "BOLL_M2_LOW": self.boll_m2_low,
        }

    @property
    def sub_indicator_data(self) -> dict:
        return {
            "BOLL_UP": self.boll_up,
            "BOLL_MID": self.boll_mid,
            "BOLL_LOW": self.boll_low,
        }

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
        self.output(f"[START] FU_test V2.6 | max_lots={self.params_map.max_lots} "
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
            if net is not None:
                self._cached_real_net = int(net)
                return self._cached_real_net
            p = getattr(pos, "position", None)
            if p is not None:
                self._cached_real_net = int(p)
                return self._cached_real_net
            self._cached_real_net = 0
            return 0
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

    def is_in_open_window(self, t: datetime.time) -> bool:
        now_sec = t.hour * 3600 + t.minute * 60 + t.second
        for oh, om in self._OPEN_TIMES:
            open_sec = oh * 3600 + om * 60
            diff = now_sec - open_sec
            if 4 * 60 <= diff <= 30 * 60:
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

    def on_tick(self, tick: TickData) -> None:
        super().on_tick(tick)
        if self.kline_generator:
            self.kline_generator.tick_to_kline(tick)

        tick_time = self._data_time(tick) or datetime.datetime.now().time()
        self._last_tick_time = tick_time

        self.check_order_timeout()
        self.check_window_end_cancel(tick_time)

        self.check_breakeven(tick)

        real_net = self.get_real_net_pos()
        self.state_map.position = real_net

    def _try_set_pending(self, direction: str, reason: str) -> None:
        """单槽先到先得：已有挂起信号则不覆盖"""
        if self._pending_open is not None:
            self.output(f"[SIGNAL_IGNORED] {reason} 已有挂起 {self._pending_open['reason']}，先到先得")
            return
        self._pending_open = {"direction": direction, "reason": reason}
        self.output(f"[SIGNAL] {reason} 挂起等下一根开盘")

    def on_kline(self, kline: KLineData) -> None:
        # 0) 临时诊断：确认 KLineGenerator 时间戳约定（开始 or 结束），确认后删除
        self.output(f"[KLINE_RAW] t={getattr(kline, 'time', None)} "
                    f"dt={getattr(kline, 'datetime', None)} open={kline.open} close={kline.close}")

        # 1) 先执行上一根挂起的信号：用本根K线开盘价下单，跳过窗口校验
        if self._pending_open is not None:
            sig = self._pending_open
            self._pending_open = None
            self.output(f"[PENDING_OPEN_EXEC] {sig['reason']} -> 本根open={kline.open}")
            self.open_position(sig["direction"], kline.open, sig["reason"] + "_NextOpen",
                               skip_window_check=True)

        # 2) 更新K线序列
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
        ) + 5
        if len(self.kline_closes) > max_need:
            for arr in (self.kline_opens, self.kline_highs, self.kline_lows, self.kline_closes,
                        self.bbi_history):
                if arr:
                    arr.pop(0)
        self.update_boll()
        self.update_bbi()
        self.bbi_history.append(self.bbi_line)
        if len(self.bbi_history) > max_need:
            self.bbi_history.pop(0)

        self.state_map.boll_up = f"{self.boll_up:.2f}"
        self.state_map.boll_low = f"{self.boll_low:.2f}"
        self.state_map.bbi = f"{self.bbi_line:.2f}"
        self.widget.recv_kline({
            "kline": kline, "signal": self.signal,
            **self.main_indicator_data, **self.sub_indicator_data,
        })

        # 3) 收盘后判断信号
        if not self.trading:
            return
        real_net = self.get_real_net_pos()
        self.state_map.position = real_net
        if abs(real_net) >= self.params_map.max_lots:
            return
        kline_time = self._data_time(kline) or datetime.datetime.now().time()
        if self._last_tick_time is None:
            self._last_tick_time = kline_time
        # 窗口外产生的信号不挂起（边界外已挂起的仍会执行）
        if not self.is_in_open_window(kline_time):
            return

        # --- BBI 穿越：每次穿越都触发，按本根收盘价即时下单 ---
        if (self.bbi_line > 0 and len(self.kline_closes) >= 2
                and len(self.bbi_history) >= 2):
            prev_close = self.kline_closes[-2]
            cur_close = self.kline_closes[-1]
            prev_line = self.bbi_history[-2]
            if prev_close <= prev_line and cur_close > self.bbi_line:
                self.output(f"[BBI_CROSS] long 收盘价={cur_close} 即时下单")
                self.open_position("long", cur_close, "TouchBBI_Long",
                                   skip_window_check=False)
            elif prev_close >= prev_line and cur_close < self.bbi_line:
                self.output(f"[BBI_CROSS] short 收盘价={cur_close} 即时下单")
                self.open_position("short", cur_close, "TouchBBI_Short",
                                   skip_window_check=False)

        # --- 红三兵/黑三兵：挂起到下一根开盘执行，同方向3分钟内不重复（按信号出现计时）---
        if len(self.kline_closes) < 3 or self.boll_up <= 0:
            return
        o1, o2, o3 = self.kline_opens[-3], self.kline_opens[-2], self.kline_opens[-1]
        c1, c2, c3 = self.kline_closes[-3], self.kline_closes[-2], self.kline_closes[-1]

        ksec = kline_time.hour * 3600 + kline_time.minute * 60 + kline_time.second

        if (c1 > o1 and c2 > o2 and c3 > o3) and any(c >= self.boll_up for c in (c1, c2, c3)):
            if ksec - self._last_red3_ts >= self._3soldier_cooldown:
                self._last_red3_ts = ksec
                self._try_set_pending("long", "Red3_TouchUp")
            else:
                self.output(f"[SIGNAL_DEDUP] Red3_TouchUp 距上次 {ksec - self._last_red3_ts:.0f}s < 180s，忽略")
        elif (c1 < o1 and c2 < o2 and c3 < o3) and any(c <= self.boll_low for c in (c1, c2, c3)):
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
                      skip_window_check: bool = False) -> None:
        if not self.trading:
            return
        # 冷却期仍拦（防连续报错刷单）
        if time.time() < self._reject_until:
            self.output(f"[SKIP_COOLDOWN] {reason} 冷却剩余={self._reject_until - time.time():.1f}s，不发单")
            return
        # 不再因 _pending_orders 非空而拦：所有信号都真实发起，成交靠先来后到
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
        self.output(f"[ORDER_REQ] {reason} dir={direction} lots={can_open} price={price} real_net={real_net}")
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
            self.output(f"[OPEN_OK] {direction} {can_open}@{price}")
        else:
            self._reject_until = time.time() + self.params_map.reject_cooldown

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
        self.signal = 0
        self._last_pos_query = 0

        # 平仓成交判断：本柜台 开仓 offset=0，平仓 offset=3（非0即平仓）
        offset = str(getattr(trade, "offset", ""))
        direction = str(getattr(trade, "direction", ""))
        is_close = (offset != "0") or ("平" in offset)

        if is_close and self._pending_open is not None:
            cleared = self._pending_open
            self._pending_open = None
            self.output(f"[PENDING_CLEAR] 平仓成交，作废平仓前挂起信号 {cleared['reason']}")

        real_net = self.get_real_net_pos(force=True)
        self.output(f"[TRADE] id={oid} dir={direction} offset={offset} "
                    f"price={trade.price} vol={trade.volume} real_net_after={real_net} "
                    f"pending={list(self._pending_orders.keys())}")

    def on_error(self, error) -> None:
        super().on_error(error)
        self.output(f"[ERROR] {error}")
        self._pending_orders.clear()
        self._reject_until = time.time() + self.params_map.reject_cooldown

    def check_breakeven(self, tick: TickData) -> None:
        if self.breakeven_done or self.entry_price <= 0:
            return
        if time.time() < self._reject_until:
            return
        real_net = self.get_real_net_pos()
        if real_net == 0:
            return
        price = tick.last_price
        offset = self.params_map.breakeven_offset
        if real_net > 0 and price >= self.entry_price + offset:
            self.breakeven_done = True
            self.close_all("LongBreakeven", real_net)
        elif real_net < 0 and price <= self.entry_price - offset:
            self.breakeven_done = True
            self.close_all("ShortBreakeven", real_net)

    def close_all(self, reason: str, real_net: int) -> None:
        if real_net == 0 or self._is_locked:
            return
        if time.time() < self._reject_until:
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
            self._reject_until = time.time() + self.params_map.reject_cooldown
            return
        self.output(f"[CLOSE_RSP] order_id={order_id}")
        if order_id is not None and order_id != -1:
            self._pending_orders[order_id] = {"ts": time.time(), "cancel_sent": False}
            self.output(f"[CLOSE_OK] {volume}lots")
        else:
            self.breakeven_done = False
            self._reject_until = time.time() + self.params_map.reject_cooldown
            self.output(f"[CLOSE_FAIL] order_id={order_id}，冷却{self.params_map.reject_cooldown}s")