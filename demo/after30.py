# -*- coding: utf-8 -*-
# after30.py V3.28.1 —— 独立测试版
# 在 V3.28 基础上：
#   on_order 平仓限价单撤单/拒单终态时重置 breakeven_done=False，允许下一 tick 重新触发平仓。
#   解决限价单不成交超时撤单后 breakeven_done 残留 True 导致仓卡住的问题。
# 其余逻辑与 V3.28 一致。

from pythongo.base import BaseParams, BaseState, Field
from pythongo.ui import BaseStrategy
from pythongo.utils import KLineGenerator
from pythongo.classdef import TickData, KLineData
from pythongo.infini import send_order
from typing import Optional
import datetime
import time
import os
import json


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


class after30(BaseStrategy):
    """燃油1分钟策略 —— 追踪止盈 1/5/7/10 + 限价平仓不破 entry + 撤单重置"""

    _OPEN_TIMES = [(9, 0), (10, 30), (13, 30), (21, 0)]
    _WINDOW_END_TIMES = [(9, 30), (11, 0), (14, 0), (21, 30)]
    _OPEN_WINDOW_MIN = 31
    _BAR_WINDOW_MIN = 31
    _SESSION_OPEN_MIN = 1
    _CLOSE_OFFSETS = ("1", "2", "3", "4", "平", "平仓", "close", "Close", "CLOSE")
    _REJECT_COOLDOWN_SEC = 5.0
    _CLOSE_REJECT_COOLDOWN_SEC = 2.0
    _BREAKEVEN_RELAX_MIN = 20
    _BREAKEVEN_RELAX_OFFSET = 1
    _BBI_EARLY_MIN = 30
    _BBI_LATE_FOLLOW_BARS = 4
    _NO_OPEN_LAST_MIN = 15
    _TRAIL_LEVELS = (1, 5, 7, 10)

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
        self._last_tick_price = 0.0
        self._pending_orders: dict = {}
        self._pending_open_orders: dict = {}
        self._reject_until: float = 0.0
        self._cached_real_net: int = 0
        self._cached_total_pos: int = 0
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
        self._in_session_open_minute: bool = False
        self._open_vol_sum: int = 0
        self._open_amt_sum: float = 0.0
        self._opening_order_ids: set = set()
        self._close_order_ids: set = set()
        self._close_reject_cooldown = self._CLOSE_REJECT_COOLDOWN_SEC
        self._high_since_entry = 0.0
        self._low_since_entry = 0.0
        self._open_time = 0.0
        self._breakeven_relaxed = False
        self._last_pos_debug_ts = 0.0
        self._orphan_close_sent = False
        self._bi_armed_dir: str = ""
        self._bi_armed_remain: int = 0
        self._trail_level = 0
        self._trail_dir = ""
        self._close_limit_order_id = None
        self._close_limit_price = 0.0
        _state_dir = os.environ.get("PYTHONGO_STATE_DIR", os.path.join(os.getcwd(), "pythongo_state"))
        try:
            os.makedirs(_state_dir, exist_ok=True)
        except Exception:
            _state_dir = os.getcwd()
        _safe_investor = str(self.investor or "default").replace("/", "_").replace("\\", "_")
        self._state_file = os.path.join(
            _state_dir,
            f"state_after30_{self.params_map.exchange}_{self.params_map.instrument_id}_{_safe_investor}.json"
        )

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
        return (bool(self._pending_orders)
                or time.time() < self._reject_until
                or time.time() < self._block_open_until)

    def _pending_open_inflight(self) -> int:
        return sum(self._pending_open_orders.values())

    # ---------- 本地持久化 ----------
    def _save_state(self) -> None:
        try:
            data = {
                "entry_price": self.entry_price,
                "high_since_entry": self._high_since_entry,
                "low_since_entry": self._low_since_entry,
                "breakeven_done": self.breakeven_done,
                "open_time": self._open_time,
                "trail_level": self._trail_level,
                "trail_dir": self._trail_dir,
                "ts": time.time(),
            }
            with open(self._state_file, "w", encoding="utf-8") as f:
                json.dump(data, f)
        except Exception as e:
            self.output(f"[WARN] _save_state error: {e}")

    def _load_state(self) -> Optional[dict]:
        try:
            if not os.path.exists(self._state_file):
                return None
            with open(self._state_file, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            self.output(f"[WARN] _load_state error: {e}")
            return None

    def _clear_state(self) -> None:
        try:
            if os.path.exists(self._state_file):
                os.remove(self._state_file)
        except Exception as e:
            self.output(f"[WARN] _clear_state error: {e}")

    # ---------- 时间工具 ----------
    def _parse_dt(self, obj) -> Optional[datetime.datetime]:
        for attr in ("datetime", "update_time", "time"):
            val = getattr(obj, attr, None)
            if val is None:
                continue
            if isinstance(val, datetime.datetime):
                return val
            if isinstance(val, datetime.time):
                return datetime.datetime.combine(datetime.date.today(), val)
            if isinstance(val, str):
                for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f",
                            "%H:%M:%S", "%H:%M:%S.%f", "%H:%M"):
                    try:
                        dt = datetime.datetime.strptime(val, fmt)
                        if "%Y" not in fmt:
                            dt = datetime.datetime.combine(datetime.date.today(), dt.time())
                        return dt
                    except ValueError:
                        continue
        return None

    def _data_time(self, obj) -> Optional[datetime.time]:
        dt = self._parse_dt(obj)
        return dt.time() if dt else None

    def _data_datetime(self, obj) -> Optional[datetime.datetime]:
        return self._parse_dt(obj)

    @staticmethod
    def _sec_of(t: datetime.time) -> int:
        return t.hour * 3600 + t.minute * 60 + t.second

    def _sec_from_open(self, dt: datetime.datetime, max_min: int) -> Optional[int]:
        for oh, om in self._OPEN_TIMES:
            diff = (dt - dt.replace(hour=oh, minute=om, second=0, microsecond=0)).total_seconds()
            if 0 <= diff < max_min * 60:
                return int(diff)
        return None

    def is_in_open_window(self, t: datetime.time) -> bool:
        return self.is_in_trading_hours(t)

    def is_in_trading_hours(self, t: datetime.time) -> bool:
        sessions = [(datetime.time(9, 0), datetime.time(10, 15)),
                    (datetime.time(10, 30), datetime.time(11, 30)),
                    (datetime.time(13, 30), datetime.time(15, 0)),
                    (datetime.time(21, 0), datetime.time(23, 0))]
        return any(start <= t <= end for start, end in sessions)

    def is_in_no_open_tail(self, t: datetime.time) -> bool:
        tails = [(datetime.time(10, 0), datetime.time(10, 15)),
                 (datetime.time(11, 15), datetime.time(11, 30)),
                 (datetime.time(14, 45), datetime.time(15, 0)),
                 (datetime.time(22, 45), datetime.time(23, 0))]
        return any(start <= t <= end for start, end in tails)

    def _is_early_bbi(self, kline_dt: datetime.datetime) -> bool:
        d = self._sec_from_open(kline_dt, self._BAR_WINDOW_MIN)
        return d is not None and d < self._BBI_EARLY_MIN * 60

    # ---------- 生命周期 ----------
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
        total = self.get_total_pos(force=True)
        self._log_pos_debug()
        if net != 0 and self.entry_price <= 0:
            saved = self._load_state()
            if saved and saved.get("entry_price", 0) > 0:
                self.entry_price = float(saved["entry_price"])
                self._high_since_entry = float(saved.get("high_since_entry", self.entry_price))
                self._low_since_entry = float(saved.get("low_since_entry", self.entry_price))
                self.breakeven_done = bool(saved.get("breakeven_done", False))
                self._open_time = float(saved.get("open_time", 0.0))
                self._trail_level = int(saved.get("trail_level", 0))
                self._trail_dir = str(saved.get("trail_dir", ""))
                if net != 0 and self.breakeven_done:
                    self.output(f"[START_HOLDING] 检测到 done=True 但仍有持仓 net={net}，重置 done=False 允许重试")
                    self.breakeven_done = False
                    self._save_state()
                self.output(f"[START_HOLDING] 有持仓 net={net} total={total}，本地文件恢复 entry={self.entry_price:.1f} "
                            f"high={self._high_since_entry:.1f} low={self._low_since_entry:.1f} "
                            f"done={self.breakeven_done} open_time={self._open_time:.0f} "
                            f"trail_level={self._trail_level} trail_dir={self._trail_dir}")
            else:
                avg = self._pos_avg_price()
                if avg > 0:
                    self.entry_price = avg
                    self._high_since_entry = avg
                    self._low_since_entry = avg
                    self._save_state()
                    self.output(f"[START_HOLDING] 有持仓 net={net} total={total}，柜台均价 entry={avg:.1f}")
                else:
                    self.output(f"[START_HOLDING] 有持仓 net={net} total={total}，本地/柜台均无均价，等首个tick恢复")
        elif net == 0 and total == 0:
            self._clear_state()
        elif net == 0 and total > 0:
            self.output(f"[START_HOLDING] 异常：net=0 但 total={total}，有多空并存/残留，等 tick 处理")
        self.output(f"[START] after30 V3.28.1 | state_file={self._state_file} | 限价平仓不破entry+撤单重置")

    def on_stop(self) -> None:
        super().on_stop()
        self.output(f"[STOP] after30 | pending={self._pending_orders} "
                    f"pending_open={self._pending_open} entry={self.entry_price:.1f} trail={self._trail_level}")

    # ---------- 持仓 ----------
    def _log_pos_debug(self) -> None:
        try:
            pos = self.get_position(
                instrument_id=self.params_map.instrument_id,
                hedgeflag="1",
                investor=self.investor,
            )
            long_p = short_p = None
            if pos is not None:
                lp = getattr(pos, "long", None)
                sp = getattr(pos, "short", None)
                if lp is not None:
                    long_p = getattr(lp, "position", None)
                if sp is not None:
                    short_p = getattr(sp, "position", None)
            self.output(f"[POS_DEBUG] long={long_p} short={short_p} "
                        f"net={getattr(pos, 'net_position', None) if pos is not None else None} "
                        f"total={self._cached_total_pos}")
        except Exception as e:
            self.output(f"[POS_DEBUG] error: {e}")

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

    def get_total_pos(self, force: bool = False) -> int:
        now = time.time()
        if not force and now - self._last_pos_query < 1.0:
            return self._cached_total_pos
        self._last_pos_query = now
        try:
            pos = self.get_position(
                instrument_id=self.params_map.instrument_id,
                hedgeflag="1",
                investor=self.investor,
            )
            if pos is None:
                self._cached_total_pos = 0
                return 0
            total = 0
            for side in ("long", "short"):
                p = getattr(pos, side, None)
                if p is not None:
                    v = getattr(p, "position", None)
                    if v is None:
                        v = getattr(p, "total_position", None)
                    try:
                        total += int(v) if v is not None else 0
                    except (TypeError, ValueError):
                        pass
            self._cached_total_pos = total
            return self._cached_total_pos
        except Exception as e:
            self.output(f"[WARN] get_total_pos error: {e}")
            return self._cached_total_pos

    def _pos_avg_price(self) -> float:
        try:
            pos = self.get_position(
                instrument_id=self.params_map.instrument_id,
                hedgeflag="1",
                investor=self.investor,
            )
            if pos is None:
                return 0.0
            net = getattr(pos, "net_position", 0) or 0
            if net > 0:
                p = getattr(pos, "long", None)
            elif net < 0:
                p = getattr(pos, "short", None)
            else:
                return 0.0
            if p is None:
                return 0.0
            for attr in ("open_avg_price", "position_avg_price"):
                val = getattr(p, attr, None)
                if val is not None:
                    try:
                        v = float(val)
                        if v > 0:
                            return v
                    except (TypeError, ValueError):
                        continue
            return 0.0
        except Exception as e:
            self.output(f"[WARN] _pos_avg_price error: {e}")
            return 0.0

    # ---------- 撤单 ----------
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
        now_sec = self._sec_of(t)
        for eh, em in self._WINDOW_END_TIMES:
            end_sec = eh * 3600 + em * 60
            if 0 <= now_sec - end_sec <= 3 and end_sec not in self._handled_window_ends:
                self._handled_window_ends.add(end_sec)
                for oid, info in list(self._pending_orders.items()):
                    if not info.get("cancel_sent"):
                        self._cancel_pending(oid, info, "WINDOW_END_CANCEL")

    # ---------- RSI ----------
    def _calc_rsi_series(self, closes: list[float], period: int) -> Optional[float]:
        if len(closes) < period + 1:
            return None
        diffs = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
        gains = [d if d > 0 else 0.0 for d in diffs]
        losses = [-d if d < 0 else 0.0 for d in diffs]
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
        for period, closed_list, cur_attr in [
            (self.params_map.rsi1_period, self.rsi1_closed, "rsi1_cur"),
            (self.params_map.rsi2_period, self.rsi2_closed, "rsi2_cur"),
            (self.params_map.rsi3_period, self.rsi3_closed, "rsi3_cur"),
        ]:
            v = self._calc_rsi_series(self.kline_closes, period)
            if v is not None:
                closed_list.append(v)
                setattr(self, cur_attr, v)
                if len(closed_list) > 100:
                    closed_list.pop(0)

    def _calc_rsi1_with_temp(self, temp_price: float) -> Optional[float]:
        closes = self.kline_closes + [temp_price]
        return self._calc_rsi_series(closes, self.params_map.rsi1_period)

    def _get_bar_index_in_session(self, dt: datetime.datetime) -> int:
        d = self._sec_from_open(dt, self._BAR_WINDOW_MIN)
        return d // 60 + 1 if d is not None else 0

    def _rsi_same_direction_cooldown(self, direction: str) -> bool:
        if not self._rsi_close_direction or direction != self._rsi_close_direction:
            return False
        return time.time() - self._rsi_close_time < 180.0

    def _make_new_extreme(self, direction: str) -> bool:
        if len(self.kline_closes) < 3:
            return False
        prev2 = self.kline_closes[-3:-1]
        cur_close = self.kline_closes[-1]
        if direction == "long":
            prev_high = max(prev2)
            return cur_close > prev_high and self._last_tick_price > prev_high
        else:
            prev_low = min(prev2)
            return cur_close < prev_low and self._last_tick_price < prev_low

    def _check_rsi_on_tick(self, tick: TickData, tick_dt: datetime.datetime) -> None:
        bar_idx = self._get_bar_index_in_session(tick_dt)
        if bar_idx <= 0 or not (self.params_map.rsi_check_start_bar <= bar_idx <= self.params_map.rsi_check_end_bar):
            return
        if self._cur_bar_checked and self._cur_bar_index == bar_idx:
            return

        temp_rsi1 = self._calc_rsi1_with_temp(tick.last_price)
        if temp_rsi1 is None or len(self.rsi1_closed) < 2:
            return

        r_prev2, r_prev1, r_cur = self.rsi1_closed[-2], self.rsi1_closed[-1], temp_rsi1
        if int(tick_dt.second) == self.params_map.rsi_check_second:
            self.output(f"[RSI_40S] bar={bar_idx} prev2={r_prev2:.2f} prev1={r_prev1:.2f} cur={r_cur:.2f}")

        def _trigger(direction: str, reason: str) -> None:
            self.output(f"[RSI_SIGNAL] {direction} bar={bar_idx} {reason} cur={r_cur:.2f}")
            if self._rsi_same_direction_cooldown(direction):
                self.output(f"[RSI_SKIP] {direction} RSI同向冷却中，跳过开仓")
                self._cur_bar_checked = True
                self._cur_bar_index = bar_idx
                return
            if (self._rsi_close_direction and direction == self._rsi_close_direction
                    and not self._make_new_extreme(direction)):
                self.output(f"[RSI_SKIP] {direction} 第二组未创新{'高' if direction == 'long' else '低'}，跳过")
                self._cur_bar_checked = True
                self._cur_bar_index = bar_idx
                return
            self.open_position(direction, tick.last_price, reason, skip_window_check=False, source="rsi")
            self._cur_bar_checked = True
            self._cur_bar_index = bar_idx

        if r_cur > 80:
            _trigger("long", "RSI1_Long_C"); return
        if r_cur < 20:
            _trigger("short", "RSI1_Short_C"); return

        bar_open_sec = (bar_idx - 1) * 60
        d = self._sec_from_open(tick_dt, self._BAR_WINDOW_MIN)
        if d is None or d < bar_open_sec + self.params_map.rsi_check_second:
            return

        if r_prev2 > 60 and r_prev1 > 60 and r_cur > 60:
            _trigger("long", "RSI1_Long_A"); return
        if r_prev2 < 30 and r_prev1 < 30 and r_cur < 30:
            _trigger("short", "RSI1_Short_A"); return
        if r_prev1 > 70 and r_cur > 70:
            _trigger("long", "RSI1_Long_B"); return
        if r_prev1 < 20 and r_cur < 20:
            _trigger("short", "RSI1_Short_B"); return

    # ---------- 追踪止盈与平仓 ----------
    def _update_extremes(self, price: float) -> None:
        if self._high_since_entry <= 0:
            self._high_since_entry = price
            self._low_since_entry = price
        else:
            self._high_since_entry = max(self._high_since_entry, price)
            self._low_since_entry = min(self._low_since_entry, price)

    def _close_orphan_positions(self) -> None:
        if self._orphan_close_sent:
            return
        try:
            pos = self.get_position(
                instrument_id=self.params_map.instrument_id,
                hedgeflag="1",
                investor=self.investor,
            )
            if pos is None:
                return
            long_v = 0
            short_v = 0
            lp = getattr(pos, "long", None)
            sp = getattr(pos, "short", None)
            if lp is not None:
                long_v = int(getattr(lp, "position", 0) or 0)
            if sp is not None:
                short_v = int(getattr(sp, "position", 0) or 0)
            if long_v <= 0 and short_v <= 0:
                return
            self._orphan_close_sent = True
            self.output(f"[POS_ORPHAN_CLOSE] net=0 但 long={long_v} short={short_v}，尝试平掉")
            if long_v > 0:
                try:
                    self.auto_close_position(
                        exchange=self.params_map.exchange,
                        instrument_id=self.params_map.instrument_id,
                        volume=long_v, price=0, order_direction="sell",
                        order_type="GFD", investor=self.investor, hedgeflag="1",
                        shfe_close_first=False, market=True, memo="FU_orphan_long_close",
                    )
                except Exception as e:
                    self.output(f"[POS_ORPHAN_CLOSE] long 平仓异常: {e}")
            if short_v > 0:
                try:
                    self.auto_close_position(
                        exchange=self.params_map.exchange,
                        instrument_id=self.params_map.instrument_id,
                        volume=short_v, price=0, order_direction="buy",
                        order_type="GFD", investor=self.investor, hedgeflag="1",
                        shfe_close_first=False, market=True, memo="FU_orphan_short_close",
                    )
                except Exception as e:
                    self.output(f"[POS_ORPHAN_CLOSE] short 平仓异常: {e}")
        except Exception as e:
            self.output(f"[POS_ORPHAN_CLOSE] error: {e}")

    def check_breakeven(self, tick: TickData) -> None:
        real_net = self.get_real_net_pos()
        total_pos = self.get_total_pos()
        if real_net == 0:
            if total_pos > 0:
                self.output(f"[POS_ORPHAN] net=0 但 total={total_pos}，有多空并存/残留")
                self._close_orphan_positions()
            return

        price = tick.last_price

        if self.entry_price <= 0:
            saved = self._load_state()
            if saved and saved.get("entry_price", 0) > 0:
                self.entry_price = float(saved["entry_price"])
                self._high_since_entry = float(saved.get("high_since_entry", self.entry_price))
                self._low_since_entry = float(saved.get("low_since_entry", self.entry_price))
                self.breakeven_done = bool(saved.get("breakeven_done", False))
                self._open_time = float(saved.get("open_time", 0.0))
                self._trail_level = int(saved.get("trail_level", 0))
                self._trail_dir = str(saved.get("trail_dir", ""))
                self.output(f"[ENTRY_PRICE_RECOVER] entry={self.entry_price:.1f} (本地文件) "
                            f"high={self._high_since_entry:.1f} low={self._low_since_entry:.1f} real_net={real_net}")
                return
            avg = self._pos_avg_price()
            self.entry_price = avg if avg > 0 else price
            self._high_since_entry = self.entry_price
            self._low_since_entry = self.entry_price
            if self._open_time <= 0:
                self._open_time = time.time()
            src = "柜台均价" if avg > 0 else "首个tick价"
            self._save_state()
            self.output(f"[ENTRY_PRICE_RECOVER] entry={self.entry_price} ({src}) real_net={real_net}")
            return

        if self.breakeven_done:
            return

        self._update_extremes(price)

        if (not self._breakeven_relaxed and self._open_time > 0
                and time.time() - self._open_time >= self._BREAKEVEN_RELAX_MIN * 60):
            self._breakeven_relaxed = True
            self.output(f"[BREAKEVEN_RELAX] 持仓满{self._BREAKEVEN_RELAX_MIN}分钟未平，"
                        f"武装线 {self.params_map.breakeven_offset}→{self._BREAKEVEN_RELAX_OFFSET}")
        arm_line = self._BREAKEVEN_RELAX_OFFSET if self._breakeven_relaxed else self.params_map.breakeven_offset

        long_hit = False
        short_hit = False
        hit_reason = ""

        if real_net > 0 and price > self.entry_price:
            if price >= self.entry_price + 10:
                if self._trail_level != 10:
                    self._trail_level = 10
                    self._trail_dir = "long"
                    self.output(f"[TRAIL_UP] long 档位→10 当前价={price}")
                    self._save_state()
            elif price >= self.entry_price + 7:
                if self._trail_level < 7:
                    self._trail_level = 7
                    self._trail_dir = "long"
                    self.output(f"[TRAIL_UP] long 档位→7 当前价={price}")
                    self._save_state()
            elif price >= self.entry_price + 5:
                if self._trail_level < 5 and self._trail_level != 1:
                    self._trail_level = 5
                    self._trail_dir = "long"
                    self.output(f"[TRAIL_UP] long 档位→5 当前价={price}")
                    self._save_state()
            elif price >= self.entry_price + arm_line:
                if self._trail_level == 0:
                    self._trail_level = arm_line
                    self._trail_dir = "long"
                    self.output(f"[TRAIL_ARM] long 武装 档位={arm_line} 当前价={price}")
                    self._save_state()
            if self._trail_level == 10:
                long_hit = True
                hit_reason = "LongTrail10"
            elif self._trail_level > 0 and price <= self.entry_price + self._trail_level:
                long_hit = True
                hit_reason = f"LongTrail{self._trail_level}"

        elif real_net < 0 and price < self.entry_price:
            if price <= self.entry_price - 10:
                if self._trail_level != 10:
                    self._trail_level = 10
                    self._trail_dir = "short"
                    self.output(f"[TRAIL_UP] short 档位→10 当前价={price}")
                    self._save_state()
            elif price <= self.entry_price - 7:
                if self._trail_level < 7:
                    self._trail_level = 7
                    self._trail_dir = "short"
                    self.output(f"[TRAIL_UP] short 档位→7 当前价={price}")
                    self._save_state()
            elif price <= self.entry_price - 5:
                if self._trail_level < 5 and self._trail_level != 1:
                    self._trail_level = 5
                    self._trail_dir = "short"
                    self.output(f"[TRAIL_UP] short 档位→5 当前价={price}")
                    self._save_state()
            elif price <= self.entry_price - arm_line:
                if self._trail_level == 0:
                    self._trail_level = arm_line
                    self._trail_dir = "short"
                    self.output(f"[TRAIL_ARM] short 武装 档位={arm_line} 当前价={price}")
                    self._save_state()
            if self._trail_level == 10:
                short_hit = True
                hit_reason = "ShortTrail10"
            elif self._trail_level > 0 and price >= self.entry_price - self._trail_level:
                short_hit = True
                hit_reason = f"ShortTrail{self._trail_level}"

        if not (long_hit or short_hit):
            return

        self.breakeven_done = True
        self._save_state()
        if real_net > 0:
            limit_price = self.entry_price + self._trail_level
        else:
            limit_price = self.entry_price - self._trail_level
        self.output(f"[CLOSE_TRIGGER] {hit_reason} entry={self.entry_price} price={price} "
                    f"trail={self._trail_level} limit={limit_price:.1f} real_net={real_net}")
        self.close_all(hit_reason, real_net, limit_price=limit_price)

    def close_all(self, reason: str, real_net: int, limit_price: float = 0.0) -> None:
        if real_net == 0:
            return
        volume = abs(real_net)
        order_dir = "sell" if real_net > 0 else "buy"
        if limit_price <= 0:
            limit_price = self._last_tick_price
        self.output(f"[CLOSE_REQ] {reason} volume={volume} dir={order_dir} "
                    f"limit={limit_price:.1f} real_net={real_net}")
        try:
            order_id = self.auto_close_position(
                exchange=self.params_map.exchange,
                instrument_id=self.params_map.instrument_id,
                volume=volume,
                price=limit_price,
                order_direction=order_dir,
                order_type="GFD",
                investor=self.investor,
                hedgeflag="1",
                shfe_close_first=False,
                market=False,
                memo=f"FU_test_{reason}",
            )
        except Exception as e:
            self.output(f"[CLOSE_EXC] {e}")
            self.breakeven_done = False
            self._save_state()
            self._reject_until = time.time() + 1.0
            return
        self.output(f"[CLOSE_RSP] order_id={order_id}")
        if order_id is not None and order_id != -1:
            self._pending_orders[order_id] = {"ts": time.time(), "cancel_sent": False}
            self._close_order_ids.add(order_id)
            self._close_limit_order_id = order_id
            self._close_limit_price = limit_price
            self.output(f"[CLOSE_OK] {volume}lots limit={limit_price:.1f}")
        else:
            self.breakeven_done = False
            self._save_state()
            self._reject_until = time.time() + 1.0
            self.output(f"[CLOSE_FAIL] order_id={order_id}，冷却1s")

    # ---------- Tick ----------
    def on_tick(self, tick: TickData) -> None:
        super().on_tick(tick)
        if self.kline_generator:
            self.kline_generator.tick_to_kline(tick)

        now = datetime.datetime.now()
        dt = self._data_datetime(tick) or now
        tick_time = dt.time()
        self._last_tick_time = tick_time
        self._last_tick_price = tick.last_price
        self._open_this_tick = False

        self.check_order_timeout()
        self.check_window_end_cancel(tick_time)
        self.check_breakeven(tick)
        self._check_rsi_on_tick(tick, dt)

        self.state_map.position = self.get_real_net_pos()

        if time.time() - self._last_pos_debug_ts >= 10.0:
            self._last_pos_debug_ts = time.time()
            self._log_pos_debug()

    # ---------- 开仓 ----------
    def _try_set_pending(self, direction: str, reason: str) -> None:
        if self._pending_open is not None:
            self.output(f"[SIGNAL_IGNORED] {reason} 已有挂起 {self._pending_open['reason']}，先到先得")
            return
        self._pending_open = {"direction": direction, "reason": reason}
        self.output(f"[SIGNAL] {reason} 挂起等下一根开盘")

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

        total_pos = self.get_total_pos(force=True)
        inflight = self._pending_open_inflight()
        used = total_pos + inflight
        if used >= self.params_map.max_lots:
            self.output(f"[SKIP] 持仓上限（总持仓{total_pos}+在途{inflight}）>={self.params_map.max_lots}，拒绝开仓")
            return
        can_open = self.params_map.max_lots - used
        if can_open <= 0:
            return

        check_time = self._last_tick_time or datetime.datetime.now().time()
        if not self.is_in_trading_hours(check_time):
            self.output(f"[SKIP] 非交易时段 time={check_time}")
            return
        if self.is_in_no_open_tail(check_time):
            self.output(f"[SKIP] 交易时段末15分钟禁开 time={check_time} reason={reason}")
            return
        if not skip_window_check and not self.is_in_open_window(check_time):
            self.output(f"[SKIP] 非开仓窗口 time={check_time}")
            return

        order_dir = "0" if direction == "long" else "1"
        self.output(f"[ORDER_REQ] {reason} dir={direction} lots={can_open} price={price} "
                    f"total_pos={total_pos} inflight={inflight} src={source}")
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
            self._reject_until = time.time() + self._REJECT_COOLDOWN_SEC
            return
        self.output(f"[ORDER_RSP] order_id={order_id}")
        if order_id != -1:
            self._pending_orders[order_id] = {"ts": time.time(), "cancel_sent": False}
            self._pending_open_orders[order_id] = can_open
            self.entry_price = price
            self._high_since_entry = price
            self._low_since_entry = price
            self.breakeven_done = False
            self._open_time = time.time()
            self._breakeven_relaxed = False
            self._trail_level = 0
            self._trail_dir = ""
            self.signal = 1 if direction == "long" else -1
            self.state_map.last_signal = reason
            self._open_source = source
            self._open_this_tick = True
            self._cached_real_net = self._cached_real_net + (can_open if direction == "long" else -can_open)
            self._cached_total_pos = total_pos + can_open
            self._last_pos_query = time.time()
            self._open_vol_sum = 0
            self._open_amt_sum = 0.0
            self._opening_order_ids.add(order_id)
            self._save_state()
            self.output(f"[OPEN_OK] {direction} {can_open}@{price}")
        else:
            self._reject_until = time.time() + 1.0

    # ---------- KLine ----------
    def _handle_bbi_late(self, kline_time: datetime.time, bbi: float,
                         o: float, h: float, l: float, c: float,
                         position_full: bool) -> None:
        if self._bi_armed_remain > 0:
            self._bi_armed_remain -= 1
            armed = self._bi_armed_dir
            if armed == "long":
                if c > bbi and o > bbi and l > bbi:
                    self.output(f"[BBI_LATE] 多头武装后顺势做多（开{o} 高{h} 低{l} 收{c} > BBI {bbi:.2f}）")
                    if not position_full:
                        self.open_position("long", c, "BBI_LateFollow_Long",
                                           skip_window_check=False, source="other")
                    self._bi_armed_remain = 0
                    return
                if c < bbi and o < bbi and h < bbi:
                    self.output(f"[BBI_LATE] 多头武装后回踩做空（开{o} 收{c} 高{h} < BBI {bbi:.2f}）")
                    if not position_full:
                        self.open_position("short", c, "BBI_LatePullback_Short",
                                           skip_window_check=False, source="other")
                    self._bi_armed_remain = 0
                    return
            else:
                if c < bbi and o < bbi and h < bbi:
                    self.output(f"[BBI_LATE] 空头武装后顺势做空（开{o} 收{c} 高{h} < BBI {bbi:.2f}）")
                    if not position_full:
                        self.open_position("short", c, "BBI_LateFollow_Short",
                                           skip_window_check=False, source="other")
                    self._bi_armed_remain = 0
                    return
                if c > bbi and o > bbi and l > bbi:
                    self.output(f"[BBI_LATE] 空头武装后回踩做多（开{o} 收{c} 低{l} > BBI {bbi:.2f}）")
                    if not position_full:
                        self.open_position("long", c, "BBI_LatePullback_Long",
                                           skip_window_check=False, source="other")
                    self._bi_armed_remain = 0
                    return
            if self._bi_armed_remain <= 0:
                self.output(f"[BBI_LATE] 武装 {armed} 第2~5根内未触发，解除武装")
                self._bi_armed_dir = ""
            return

        touched = (l <= bbi <= h)
        if not touched:
            return
        prev_close = self.kline_closes[-2] if len(self.kline_closes) >= 2 else c
        dir_ = "long" if prev_close <= bbi else "short"
        self._bi_armed_dir = dir_
        self._bi_armed_remain = self._BBI_LATE_FOLLOW_BARS
        self.output(f"[BBI_LATE_ARM] 开盘30分钟后首根穿越动作 dir={dir_} "
                    f"（prev_close={prev_close:.1f} BBI={bbi:.2f} 本根 H={h} L={l}），"
                    f"武装第2~5根共{self._BBI_LATE_FOLLOW_BARS}根")

    def on_kline(self, kline: KLineData) -> None:
        kline_time = self._data_time(kline) or datetime.datetime.now().time()
        kdt = self._parse_dt(kline)
        if kdt is not None:
            d = self._sec_from_open(kdt, self._SESSION_OPEN_MIN)
            self._in_session_open_minute = d is not None and d <= self._SESSION_OPEN_MIN * 60
        else:
            self._in_session_open_minute = False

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
            for arr in (self.kline_opens, self.kline_highs, self.kline_lows, self.kline_closes):
                if arr:
                    arr.pop(0)
        self.update_boll()
        self.update_bbi()
        self.bbi_history.append(self.bbi_line)
        if len(self.bbi_history) > max_need:
            self.bbi_history.pop(0)

        self._update_rsi_on_kline_close(kline.close)
        self._cur_bar_checked = False

        for name, val in [("boll_up", self.boll_up), ("boll_low", self.boll_low),
                          ("bbi", self.bbi_line), ("rsi1", self.rsi1_cur),
                          ("rsi2", self.rsi2_cur), ("rsi3", self.rsi3_cur)]:
            setattr(self.state_map, name, f"{val:.2f}")
        self.widget.recv_kline({
            "kline": kline, "signal": self.signal,
            **self.main_indicator_data, **self.sub_indicator_data,
        })

        if not self.trading:
            return

        if self._last_tick_time is None:
            self._last_tick_time = kline_time
        in_window = self.is_in_open_window(kline_time)

        total_pos = self.get_total_pos()
        self.state_map.position = self.get_real_net_pos()
        position_full = total_pos + self._pending_open_inflight() >= self.params_map.max_lots

        if in_window and self.bbi_line > 0 and len(self.kline_closes) >= 2 and len(self.bbi_history) >= 2:
            prev_close, cur_close = self.kline_closes[-2], self.kline_closes[-1]
            prev_line = self.bbi_history[-2]
            cross_up = prev_close <= prev_line and cur_close > self.bbi_line
            cross_down = prev_close >= prev_line and cur_close < self.bbi_line
            self.output(f"[BBI_DEBUG] t={kline_time} prev_close={prev_close} prev_line={prev_line:.2f} "
                        f"cur_close={cur_close} cur_line={self.bbi_line:.2f} "
                        f"cross_up={cross_up} cross_down={cross_down}")

            if kdt is not None and self._is_early_bbi(kdt):
                if cross_up:
                    self.output(f"[BBI_CROSS] long 收盘价={cur_close} 即时下单")
                    if not position_full:
                        self.open_position("long", cur_close, "TouchBBI_Long",
                                           skip_window_check=False, source="other")
                elif cross_down:
                    self.output(f"[BBI_CROSS] short 收盘价={cur_close} 即时下单")
                    if not position_full:
                        self.open_position("short", cur_close, "TouchBBI_Short",
                                           skip_window_check=False, source="other")
            else:
                if len(self.kline_highs) >= 1 and len(self.kline_lows) >= 1:
                    self._handle_bbi_late(
                        kline_time, self.bbi_line,
                        self.kline_opens[-1], self.kline_highs[-1],
                        self.kline_lows[-1], self.kline_closes[-1],
                        position_full
                    )

        if len(self.kline_closes) >= 3 and self.boll_up > 0:
            o1, o2, o3 = self.kline_opens[-3], self.kline_opens[-2], self.kline_opens[-1]
            c1, c2, c3 = self.kline_closes[-3], self.kline_closes[-2], self.kline_closes[-1]
            ksec = self._sec_of(kline_time)
            h3 = self.kline_highs[-1]
            l3 = self.kline_lows[-1]
            if in_window and not position_full:
                if (c1 > o1 and c2 > o2 and c3 > o3 and c3 > c2 and h3 >= self.boll_up):
                    if ksec - self._last_red3_ts >= self._3soldier_cooldown:
                        self._last_red3_ts = ksec
                        self._try_set_pending("long", "Red3_TouchUp")
                elif (c1 < o1 and c2 < o2 and c3 < o3 and c3 < c2 and l3 <= self.boll_low):
                    if ksec - self._last_black3_ts >= self._3soldier_cooldown:
                        self._last_black3_ts = ksec
                        self._try_set_pending("short", "Black3_TouchLow")

    # ---------- 指标 ----------
    def _calc_boll(self, period: int, dev: float):
        if len(self.kline_closes) < period:
            return None, None, None
        closes = self.kline_closes[-period:]
        mid = sum(closes) / period
        std = (sum((x - mid) ** 2 for x in closes) / period) ** 0.5
        return mid + dev * std, mid, mid - dev * std

    def update_boll(self) -> None:
        for prefix, period, dev in [
            ("boll", self.params_map.boll_period, self.params_map.boll_dev),
            ("boll_m1", self.params_map.boll_m1_period, self.params_map.boll_m_dev),
            ("boll_m2", self.params_map.boll_m2_period, self.params_map.boll_m_dev),
        ]:
            up, mid, low = self._calc_boll(period, dev)
            if mid is not None:
                setattr(self, f"{prefix}_up", up)
                setattr(self, f"{prefix}_mid", mid)
                setattr(self, f"{prefix}_low", low)

    def update_bbi(self) -> None:
        periods = [self.params_map.bbi_m1, self.params_map.bbi_m2,
                   self.params_map.bbi_m3, self.params_map.bbi_m4]
        need = max(periods)
        if len(self.kline_closes) < need:
            return
        mas = [sum(self.kline_closes[-p:]) / p for p in periods]
        self.bbi_line = sum(mas) / len(mas)

    # ---------- 委托/成交 ----------
    def on_order(self, order) -> None:
        super().on_order(order)
        oid = getattr(order, "order_id", None)
        status = str(getattr(order, "status", ""))
        terminal = ("全部成交", "已撤", "拒单", "部成已撤", "废单", "错误")
        is_terminal = any(k in status for k in terminal) or status in ("5", "8", "9", "10")
        if is_terminal and oid in self._pending_orders:
            self._pending_orders.pop(oid, None)
            self._pending_open_orders.pop(oid, None)
            # V3.28.1：平仓限价单撤单/拒单 → 重置 breakeven_done，允许下一 tick 重新触发
            if oid in self._close_order_ids and oid == self._close_limit_order_id:
                if ("撤" in status or "拒" in status or "错误" in status or "废" in status
                        or status in ("5", "8", "9", "10")):
                    self.breakeven_done = False
                    self._save_state()
                    self.output(f"[CLOSE_LIMIT_CANCELLED] 平仓限价单 id={oid} 撤单/拒单，重置 breakeven_done")
            self.output(f"[UNLOCK] id={oid} status={status} inflight={self._pending_open_inflight()}")

    def _is_close_offset(self, offset: str) -> bool:
        if not offset or offset == "0":
            return False
        return offset in self._CLOSE_OFFSETS or "平" in offset

    def on_trade(self, trade) -> None:
        super().on_trade(trade)
        oid = getattr(trade, "order_id", None)
        trade_id = getattr(trade, "trade_id", None)
        self.signal = 0
        self._last_pos_query = 0

        offset = str(getattr(trade, "offset", ""))
        direction = str(getattr(trade, "direction", ""))
        is_close = self._is_close_offset(offset)

        if is_close and self._pending_open is not None:
            cleared = self._pending_open
            self._pending_open = None
            self.output(f"[PENDING_CLEAR] 平仓成交，作废平仓前挂起信号 {cleared['reason']}")

        real_net = self.get_real_net_pos(force=True)
        total_pos = self.get_total_pos(force=True)

        if is_close:
            is_sell = direction in ("1", "卖", "sell", "Sell", "SELL")
            prev_dir = "long" if is_sell else "short"
            pnl_points = (trade.price - self.entry_price) * (1 if prev_dir == "long" else -1) \
                if self.entry_price > 0 else 0.0
            self.output(f"[TRADE_CLOSE] id={oid} dir={direction} offset={offset} "
                        f"entry={self.entry_price:.1f} exit={trade.price} vol={trade.volume} "
                        f"pnl_points={pnl_points:+.1f} real_net_after={real_net} total_after={total_pos}")

            self._last_pos_query = 0
            if real_net != 0 or total_pos != 0:
                self._cached_real_net = real_net
                self._cached_total_pos = total_pos
                self.output(f"[CLOSE_PARTIAL] 仍有余仓 net={real_net} total={total_pos}，保留 entry/极值/挂单锁")
                return
            self._cached_real_net = 0
            self._cached_total_pos = 0
            self._pending_orders.clear()
            self._pending_open_orders.clear()
            self._opening_order_ids.clear()
            self._close_order_ids.clear()
            self._close_limit_order_id = None
            if trade_id != self._last_close_trade_id:
                self._last_close_trade_id = trade_id
                self._block_open_until = time.time() + 1.0
                self._reject_until = max(self._reject_until, time.time() + 1.0)
                self.entry_price = 0.0
                self._high_since_entry = 0.0
                self._low_since_entry = 0.0
                self._open_time = 0.0
                self._breakeven_relaxed = False
                self.breakeven_done = False
                self._trail_level = 0
                self._trail_dir = ""
                self._clear_state()
                if getattr(self, "_open_source", "") == "rsi":
                    self._rsi_close_direction = prev_dir
                    self._rsi_close_time = time.time()
                    self.output(f"[RSI_CLOSE_COOLDOWN] RSI {prev_dir} 平仓，同向冷却 3 分钟")
                self.output("[UNLOCK_ALL] 平仓成交，强制净持仓归零，清空挂单锁，冷却 1 秒")
        else:
            if oid in self._pending_open_orders:
                self._pending_open_orders[oid] -= int(trade.volume)
                if self._pending_open_orders[oid] <= 0:
                    self._pending_open_orders.pop(oid, None)
            if oid in self._opening_order_ids:
                self._open_vol_sum += int(trade.volume)
                self._open_amt_sum += trade.price * int(trade.volume)
                if self._open_vol_sum > 0:
                    old_entry = self.entry_price
                    self.entry_price = self._open_amt_sum / self._open_vol_sum
                    if abs(self.entry_price - old_entry) > 1e-9:
                        self.output(f"[ENTRY_UPDATE] entry {old_entry:.1f} -> {self.entry_price:.1f} "
                                    f"(vol={self._open_vol_sum})")
                    self._high_since_entry = max(self._high_since_entry, trade.price)
                    self._low_since_entry = min(self._low_since_entry, trade.price) \
                        if self._low_since_entry > 0 else trade.price
                    self._save_state()
            self.output(f"[TRADE_OPEN] id={oid} dir={direction} offset={offset} "
                        f"price={trade.price} vol={trade.volume} real_net_after={real_net} "
                        f"total_after={total_pos} entry={self.entry_price:.1f} "
                        f"inflight={self._pending_open_inflight()}")
            self._cached_real_net = real_net
            self._cached_total_pos = total_pos
            self._last_pos_query = 0

    def on_error(self, error) -> None:
        super().on_error(error)
        self.output(f"[ERROR] {error}")
        err_oid = None
        if isinstance(error, dict):
            err_oid = error.get("orderID") or error.get("order_id")
        is_close_reject = err_oid is not None and err_oid in self._close_order_ids
        is_open_reject = err_oid is not None and err_oid in self._opening_order_ids
        self._pending_orders.clear()
        if is_close_reject:
            self.breakeven_done = False
            self._save_state()
            self._reject_until = time.time() + self._close_reject_cooldown
            self.output(f"[CLOSE_REJECT_COOLDOWN] 平仓单被拒，冷却 {self._close_reject_cooldown}s 后重试")
        else:
            if is_open_reject:
                self.entry_price = 0.0
                self._high_since_entry = 0.0
                self._low_since_entry = 0.0
                self.breakeven_done = False
                self._open_time = 0.0
                self._breakeven_relaxed = False
                self._trail_level = 0
                self._trail_dir = ""
                self._open_this_tick = False
                self._cached_real_net = 0
                self._cached_total_pos = 0
                self._last_pos_query = 0
                self._open_vol_sum = 0
                self._open_amt_sum = 0.0
                self._opening_order_ids.discard(err_oid)
                self._pending_open_orders.pop(err_oid, None)
                self._clear_state()
                self.output(f"[OPEN_REJECT_ROLLBACK] 开仓单被拒，回滚 entry/持仓缓存")
            self._reject_until = time.time() + self._REJECT_COOLDOWN_SEC
            self.output(f"[COOLDOWN] {self._REJECT_COOLDOWN_SEC}s")