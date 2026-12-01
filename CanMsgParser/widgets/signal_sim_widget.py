# widgets/signal_sim_widget.py
"""信号模拟上报页（重构）：通过「连接状态」页提供的通道/波特率连接 PCAN，
周期性发送「已选信号列表」中的信号报文。

核心设计——按报文 ID 分组（修复「同帧信号互相覆盖/交替上报」）：
- 添加信号后，表格以「报文组（顶层）+ 组内信号（子层）」的树形展示；
  同一 CAN ID 的多个信号归入同一个报文组，不再平铺为独立行。
- 每个报文组有【独立的发送周期】（组行上的 SpinBox 控制），组内所有信号
  按该周期填入【同一帧】一次性编码发送，从根本上杜绝逐信号各发一帧导致
  的取值来回切换（例如 0x3E3 的 A/B 两个信号会一起出现在同一帧里）。
- 组级「发送/停止」按钮控制单个报文组；顶部「开始/停止模拟上报」一键控制全部。
- 信号行不再提供「单信号模拟」按钮（那正是覆盖问题的根源），操作列改为
  「移除该信号」；从组中移除最后一个信号时该报文组自动消失。
- 支持【手工原始报文】：除按 DBC 编码的报文组外，可用「＋ 原始报文」新建一个
  任意 ID 的报文组（如 0x112），逐字节编辑原始数据（长度优先按 DBC 识别，
  识别不到默认 8 字节；下拉档位 8/16/32/64/128 字节），该组不经 DBC 编码，
  直接把用户填写的字节原样发出。原始字节在组内「数据」子行里编辑，该行首列
  跨列，可占满整行宽度显示完整字节串。⚠️ CAN FD 单帧上限 64 字节，128 档位
  仅供本地编辑，发送时会被明确拦下。

通道/波特率不再由本页设置，统一由「连接状态」页提供（set_connection）。
"""
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QSplitter, QPushButton, QLabel,
    QMessageBox, QAbstractItemView, QListWidget, QListWidgetItem,
    QTableWidget, QTableWidgetItem, QSpinBox, QCheckBox,
    QLineEdit, QPlainTextEdit, QHeaderView, QComboBox, QTreeWidget,
    QTreeWidgetItem, QInputDialog,
)
from PyQt6.QtCore import Qt, QSize, QTimer, QThread, pyqtSignal
from PyQt6.QtGui import QColor

import can
import re
import threading
import time

from core.can_utils import (
    load_dbc, DEFAULT_CHANNEL, DEFAULT_BITRATE, DEFAULT_INTERFACE_TYPE,
)
from core.can_connection import CanConnectionManager
from widgets.del_key_filter import DelKeyFilter
from widgets.elided_tooltip import ElidedListWidget
from core.can_data import MessageDef, SignalDef
from utils.ui_scale import dp
from widgets.item_payload import get_payload, set_payload


# 列索引（分组树：顶层=报文组，子层=信号）
COL_SIG = 0        # 信号名 / 报文组标题
COL_FORMULA = 1    # 换算公式 / 组信号数概览
COL_VALUE = 2      # 模拟值下拉 / 组周期 SpinBox
COL_MANUAL = 3     # 手动值 / —
COL_RAMP = 4       # 自动递增 CheckBox / —
COL_STATUS = 5     # 状态 / 组状态
COL_DETAIL = 6     # 详情 / —
COL_ACTION = 7     # 操作（信号：移除 / 组：发送·停止）
NUM_COLS = 8

# 原始报文「数据长度」下拉的默认档位（按需求只列这五档）。
# ⚠️ 128 字节不属于 CAN / CAN FD：ISO 11898-1 规定 FD 单帧最大 payload 为 64
# 字节（128 已是 CAN XL 范畴）。该档位仅用于本地编辑/粘贴超长数据，真正上线
# 时会被 _SimSendWorker._send_raw 拦下并给出明确提示，不会悄悄截断。
RAW_DLC_CHOICES = (8, 16, 32, 64, 128)
# CAN FD 单帧可发送的最大字节数（硬上限）
CAN_FD_MAX_BYTES = 64
# 合法 CAN / CAN FD 数据长度：下拉档位之外的长度（如经典帧 4 字节）不强行
# 改成 8 —— DBC 识别或粘贴数据落到这些值时，临时补进下拉以免改变帧内容。
LEGAL_DLC = (1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 20, 24, 32, 48, 64)
# 原始数据编辑的上限（= 下拉最大档位）：超过即拒绝解析
MAX_RAW_BYTES = max(RAW_DLC_CHOICES)


def _dlc_items_for(dlc: int) -> list[int]:
    """下拉项：五个默认档位 + 当前长度（不在档位内时补进去，保持选中可见）。"""
    items = list(RAW_DLC_CHOICES)
    if dlc and dlc not in items:
        items.append(dlc)
        items.sort()
    return items


def _parse_hex_bytes(text: str) -> bytes | None:
    """把用户输入解析为字节序列，失败返回 None。

    接受三种书写方式（大小写、0x 前缀均可）：
    - 空格/逗号分隔："00 11 22" / "0x00,0x11"
    - 连续十六进制："001122"
    - 混合："0011 22aa"
    """
    raw = (text or "").strip()
    if not raw:
        return bytes()
    # 去掉 0x/0X 前缀与常见分隔符（空格、逗号、制表符、连字符）
    cleaned = raw.replace("0x", "").replace("0X", "")
    for sep in (" ", ",", "\t", "-", "\n", "\r", "_"):
        cleaned = cleaned.replace(sep, "")
    if not cleaned:
        return bytes()
    if len(cleaned) % 2 != 0:
        return None
    try:
        return bytes.fromhex(cleaned)
    except ValueError:
        return None


def _hex_text(data: bytes) -> str:
    """字节序列 -> 逐字节空格分隔的大写十六进制文本。"""
    return " ".join(f"{b:02X}" for b in data)


class _HexEditor(QPlainTextEdit):
    """原始字节编辑器：多行 + 自动换行，一屏能看全 64 / 128 字节。

    对外保持 QLineEdit 风格的 ``text()`` / ``setText()`` 与 ``editingFinished``
    信号，使解析逻辑不必区分控件类型：
    - ``textChanged`` 由使用方接「边输入边解析」的防抖逻辑；
    - 失去焦点时发 ``editingFinished``（QPlainTextEdit 本身没有该信号）。
    """

    editingFinished = pyqtSignal()

    def __init__(self, text: str = "", parent=None):
        super().__init__(parent)
        self.setPlainText(text)
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        # Tab 交给焦点链（在多行编辑框里插入制表符没有意义）
        self.setTabChangesFocus(True)
        # 水平方向不滚动：靠自动换行显示完整字节串
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setFixedHeight(dp(54))

    def text(self) -> str:
        return self.toPlainText()

    def setText(self, text: str):
        self.setPlainText(text)

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self.editingFinished.emit()


def _signal_range(sig) -> tuple[int, int]:
    """返回该信号原始值的可表示范围 [lo, hi]（根据位宽与符号位）。"""
    length = getattr(sig, "length", 64) or 64
    if getattr(sig, "is_signed", False):
        return -(2 ** (length - 1)), 2 ** (length - 1) - 1
    return 0, 2 ** length - 1


def _encode_sim_frame(dbc, frame_id: int, values: dict):
    """按报文 ID 编码一帧，返回 (data, raw_signals)；异常由调用方处理。

    cantools 的 msg.encode() 要求提供报文中【全部】信号，否则对缺失信号直接
    抛 KeyError。本工具常只模拟上报一帧中的部分信号，因此先以各信号可表示
    范围的安全默认值填满整帧，再用 values 覆盖（负 offset 钳制到下限，避免
    无符号信号被负默认值填满）。

    values 形如 {(msg_name, sig_name): raw}。
    """
    msg = dbc.get_message_by_frame_id(frame_id)
    raw_signals = {}
    for s in msg.signals:
        lo, hi = _signal_range(s)
        dflt = int(s.offset) if s.offset else 0
        if dflt < lo:
            dflt = lo
        elif dflt > hi:
            dflt = hi
        raw_signals[s.name] = dflt
    for key, raw in values.items():
        raw_signals[key[1]] = raw
    data = msg.encode(raw_signals, scaling=False, strict=False)
    return data, raw_signals


class _SimSendWorker(QThread):
    """模拟上报发送线程：按各报文组周期编码并发送，不依赖主线程事件循环。

    为什么需要独立线程：主线程 QTimer 在 Windows 拖动 / 缩放窗口（系统进入
    modal move/size loop）期间不再派发 timeout，导致模拟上报暂停、松手后才
    继续。把周期发送移入本线程后与主线程事件循环解耦，拖窗口时持续上报。

    线程安全说明：
    - 值快照 _values 与组状态 _groups 均由 _lock 保护，主线程写、本线程读；
    - 复用 CanConnectionManager 持有的共享总线（PEAK 同一物理通道同进程只能
      Initialize 一次，不能另开 bus）。该总线已被收帧线程 recv、主线程 send
      同时使用，本线程仅追加一个发送方，不引入新的访问类型；
    - dispatch() 会同步回调各监听者，而监听者均为 worker 对象（内部用锁 +
      信号回主线程），与收帧线程的既有调用方式一致。
    """

    sent = pyqtSignal(int, str)    # (frame_id, data_hex)
    error = pyqtSignal(int, str)   # (frame_id, 错误文本)

    def __init__(self, manager, parent=None):
        super().__init__(parent)
        self._manager = manager
        self._dbc = None
        self._lock = threading.Lock()
        self._values = {}   # {(msg_name, sig_name): raw}
        self._groups = {}   # {frame_id: {"keys": [...], "cycle": 秒, "enabled": bool}}
        # {frame_id: {"data": bytes, "cycle": 秒, "enabled": bool}} —— 原始报文组，
        # 不经 DBC 编码，直接按用户填写的字节发送
        self._raw_groups = {}
        self._running = False

    # ── 以下由主线程调用，更新共享状态（锁保护） ──

    def set_dbc(self, dbc):
        with self._lock:
            self._dbc = dbc

    def set_values(self, values: dict):
        with self._lock:
            self._values = dict(values)

    def set_group(self, frame_id: int, keys: list, cycle_ms: int, enabled: bool):
        with self._lock:
            self._groups[frame_id] = {
                "keys": list(keys),
                "cycle": max(int(cycle_ms), 10) / 1000.0,
                "enabled": enabled,
            }

    def set_group_enabled(self, frame_id: int, enabled: bool):
        with self._lock:
            g = self._groups.get(frame_id)
            if g is not None:
                g["enabled"] = enabled

    def remove_group(self, frame_id: int):
        with self._lock:
            self._groups.pop(frame_id, None)

    # ── 原始报文组（不依赖 DBC） ──

    def set_raw_group(self, frame_id: int, data: bytes, cycle_ms: int,
                      enabled: bool):
        """登记 / 更新一个原始报文组（发送线程按 data 原样发出）。"""
        with self._lock:
            self._raw_groups[frame_id] = {
                "data": bytes(data),
                "cycle": max(int(cycle_ms), 10) / 1000.0,
                "enabled": enabled,
            }

    def set_raw_group_enabled(self, frame_id: int, enabled: bool):
        with self._lock:
            g = self._raw_groups.get(frame_id)
            if g is not None:
                g["enabled"] = enabled

    def remove_raw_group(self, frame_id: int):
        with self._lock:
            self._raw_groups.pop(frame_id, None)

    def stop(self):
        self._running = False

    # ── 线程主体 ──

    def prepare(self):
        """启动前复位运行标志（主线程在 start() 之前调用）。

        注意：不能在 run() 开头设置该标志——那会与「启动后立即 stop()」形成
        竞态：主线程先置 False，线程随后又置 True，导致线程永不停下，进程退出
        时 QThread 被销毁而崩溃（且 stop() 形同失效）。
        """
        self._running = True

    def run(self):
        # 到期时刻按 (类型, frame_id) 记账：原始报文组与 DBC 信号组允许使用同一
        # ID，若只用 frame_id 做键会互相顶掉对方的调度时刻。
        next_due = {}   # {(kind, frame_id): 下次到期时刻(time.monotonic)}
        try:
            while self._running:
                now = time.monotonic()
                with self._lock:
                    dbc = self._dbc
                    values = dict(self._values)
                    active = {
                        ("dbc", fid): (list(g["keys"]), g["cycle"])
                        for fid, g in self._groups.items() if g["enabled"]
                    }
                    raw_active = {
                        ("raw", fid): (g["data"], g["cycle"])
                        for fid, g in self._raw_groups.items() if g["enabled"]
                    }
                wait = 0.05
                for key, (keys, cycle) in active.items():
                    due = next_due.get(key, 0.0)
                    if now >= due:
                        self._send_one(dbc, key[1], keys, values)
                        next_due[key] = now + cycle
                    else:
                        wait = min(wait, max(0.001, due - now))
                for key, (data, cycle) in raw_active.items():
                    due = next_due.get(key, 0.0)
                    if now >= due:
                        self._send_raw(key[1], data)
                        next_due[key] = now + cycle
                    else:
                        wait = min(wait, max(0.001, due - now))
                # 睡眠上限 50ms：既由 next_due 保证各周期精度（最小 10ms），
                # 也让 stop() 能在短时间内被响应退出。
                time.sleep(min(wait, 0.05))
        except Exception as e:  # noqa: BLE001
            # 线程内未捕获异常会逃逸出 QThread.run() 并直接终止整个进程，
            # 这里必须兜底：上报错误并让线程干净退出。
            self.error.emit(-1, f"发送线程异常: {e}")
        finally:
            self._running = False

    def _send_one(self, dbc, frame_id: int, keys: list, values: dict):
        """线程内编码并发送一帧（值取自快照，不访问任何 Qt 控件）。"""
        if dbc is None or self._manager is None:
            return
        try:
            bus = self._manager.get_bus()
            if bus is None:
                return
            frame_values = {k: values[k] for k in keys if k in values}
            data, _raw = _encode_sim_frame(dbc, frame_id, frame_values)
            frame = can.Message(
                arbitration_id=frame_id,
                data=data,
                is_extended_id=frame_id > 0x7FF,
                is_fd=len(data) > 8,
            )
            bus.send(frame)
            # 发送侧主动 fan-out：PCAN 不回环自身发出的帧，收帧线程收不到，
            # 故在此投递，保证自己模拟的信号也能在监控页/报文页实时显示。
            self._manager.dispatch(frame)
            self.sent.emit(frame_id, " ".join(f"{b:02X}" for b in data))
        except Exception as e:  # noqa: BLE001
            self.error.emit(frame_id, str(e))

    def _send_raw(self, frame_id: int, data: bytes):
        """线程内直接发送一帧原始报文（不经 DBC 编码）。

        数据长度 > 8 时按 CAN FD 帧发送（is_fd=True）。两种前置拦截（都是
        「明确报错」而不是丢给后端抛 ctypes 异常，那种错误信息用户看不懂）：
        - 超过 CAN FD 上限 64 字节：物理上无法发送（下拉里的 128 档位仅供
          本地编辑/粘贴），直接回报长度超限；
        - 后端因长度不足抛异常（典型场景：连接层以经典 CAN 建链，> 8 字节
          会在后端缓冲区赋值处溢出）：把原始异常包成可读说明再上报。这里不
          按 bus.protocol 预判 CAN FD —— virtual 等后端同样报 CAN_20 却能
          承载任意长度，预判会误伤离线测试。
        """
        if self._manager is None:
            return
        try:
            bus = self._manager.get_bus()
            if bus is None:
                return
            n = len(data)
            if n > CAN_FD_MAX_BYTES:
                self.error.emit(
                    frame_id,
                    f"数据长度 {n} 字节超过 CAN FD 上限 {CAN_FD_MAX_BYTES} 字节，"
                    f"总线无法发送",
                )
                return
            frame = can.Message(
                arbitration_id=frame_id,
                data=bytes(data),
                is_extended_id=frame_id > 0x7FF,
                is_fd=n > 8,
            )
            try:
                bus.send(frame)
            except Exception as e:  # noqa: BLE001
                if n > 8:
                    self.error.emit(
                        frame_id,
                        f"发送 {n} 字节帧失败（当前通道可能未启用 CAN FD）: {e}",
                    )
                    return
                raise
            self._manager.dispatch(frame)
            self.sent.emit(frame_id, " ".join(f"{b:02X}" for b in data))
        except Exception as e:  # noqa: BLE001
            self.error.emit(frame_id, str(e))


class SignalSimWidget(QWidget):
    """信号模拟上报页"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._messages: list[MessageDef] = []
        self._dbc = None
        self._dbc_path: str = ""
        self._interface_type = DEFAULT_INTERFACE_TYPE
        self._channel = DEFAULT_CHANNEL
        self._bitrate = DEFAULT_BITRATE
        self._manager: CanConnectionManager | None = None  # 进程内共享连接
        self._sending = False
        self._sel_signals: set = set()  # {(msg_name, sig_name)}
        # key -> 信号行数据（详见 _add_signal_row）
        self._row_data: dict = {}
        # 信号名 -> Excel 矩阵值库(SignalValueInfo)，用于枚举下拉与范围 mock
        self._value_db: dict = {}
        # frame_id -> 报文组信息：
        # {
        #   "msg_name": str,
        #   "keys": list[(msg_name, sig_name)],
        #   "cycle": int,            # 组周期(ms)
        #   "timer": QTimer|None,
        #   "sending": bool,
        #   "item": QTreeWidgetItem,       # 组行
        #   "cycle_spin": QSpinBox,        # 组周期控件
        #   "status_item": QTreeWidgetItem,# 组状态单元
        #   "send_btn": QPushButton,       # 组发送/停止按钮
        # }
        self._groups: dict = {}
        # frame_id -> 原始报文组信息（不经 DBC 编码，直接发用户填写的字节）：
        # {
        #   "frame_id": int,
        #   "msg_name": str,             # DBC 中同 ID 报文名（可空）
        #   "dlc": int,                  # 当前数据长度
        #   "data": bytes,               # 当前原始数据
        #   "cycle": int,                # 组周期(ms)
        #   "sending": bool,
        #   "item": QTreeWidgetItem,     # 组行
        #   "cycle_spin": QSpinBox,      # 组周期控件
        #   "dlc_combo": QComboBox,      # 数据长度选择
        #   "data_item": QTreeWidgetItem,# 组内「数据」子行（首列跨列）
        #   "data_edit": _HexEditor,     # 原始数据（逐字节十六进制，多行自动换行）
        #   "status_item": QTreeWidgetItem,  # 组状态单元（原始报文组无信号子行，
        #                                    # 状态直接写在组行自身的状态列）
        #   "send_btn": QPushButton,     # 发送/停止
        #   "error": str,                # 最近一次数据校验错误（空串表示合法）
        # }
        # 与 _groups 分开存放：原始报文组没有 DBC 信号，不参与「所有信号」展开、
        # 值快照与整帧编码等逻辑，混在一起会污染按信号组遍历的每一条路径。
        self._raw_groups: dict = {}
        # 发送日志：frame_id -> 行号 / frame_id -> 已发送计数
        self._log_rows: dict = {}
        self._log_counts: dict = {}
        # 周期发送线程（懒创建）：把发送与主线程事件循环解耦，避免拖动 /
        # 切换窗口期间 modal move loop 阻塞主线程 QTimer 导致上报暂停。
        self._worker: _SimSendWorker | None = None
        # 最近一次值收集结果（发送出错时用于反推非法信号）
        self._last_values: dict = {}
        # 原始数据编辑的防抖解析：边输入边解析，但不在半截十六进制时标红
        self._raw_edit_timer = QTimer(self)
        self._raw_edit_timer.setSingleShot(True)
        self._raw_edit_timer.setInterval(350)
        self._raw_edit_timer.timeout.connect(self._on_raw_edit_timeout)
        self._raw_edit_pending: int | None = None
        self._setup_ui()

    def _setup_ui(self):
        layout = QHBoxLayout(self)
        layout.setContentsMargins(dp(4), dp(4), dp(4), dp(4))

        splitter = QSplitter(Qt.Orientation.Horizontal)

        # ─── 左侧：已选信号列表 ───
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(dp(5))
        left_layout.addWidget(QLabel("已选信号（可删除）:"))
        # ElidedListWidget：行文本被截断时，悬停显示完整内容
        self._sel_list = ElidedListWidget()
        self._sel_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._sel_list.setAlternatingRowColors(True)
        left_layout.addWidget(self._sel_list, stretch=1)
        sel_bar = QHBoxLayout()
        self._remove_btn = QPushButton("移除选中")
        self._remove_btn.clicked.connect(self._remove_selected)
        sel_bar.addWidget(self._remove_btn)
        self._clear_btn = QPushButton("清空")
        self._clear_btn.clicked.connect(self._clear_selected)
        sel_bar.addWidget(self._clear_btn)
        left_layout.addLayout(sel_bar)
        splitter.addWidget(left)

        # Delete 键移除选中的已选信号（等价于「移除选中」按钮）
        self._del_filter = DelKeyFilter(self._sel_list, self._remove_selected)

        # ─── 右侧：控制 + 数值表 + 日志 ───
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(dp(5))

        ctrl = QHBoxLayout()
        ctrl.setSpacing(dp(6))
        self._status_label = QLabel("未连接")
        self._status_label.setStyleSheet("color: #9090a0;")
        ctrl.addWidget(self._status_label)
        ctrl.addStretch()
        # 新建原始报文组：不依赖 DBC，直接编辑并发送原始字节
        self._raw_add_btn = QPushButton("＋ 原始报文")
        self._raw_add_btn.setProperty("class", "compact")
        self._raw_add_btn.setToolTip(
            "新建一个手工原始报文组（如 0x112）：\n"
            "数据长度优先按 DBC 中同 ID 报文自动识别，识别不到默认为 8 字节，\n"
            "可在组行的「数据长度」下拉中改为 8 / 16 / 32 / 64 / 128 字节，\n"
            "然后在展开的「数据」子行里逐字节编辑原始数据并发送。\n"
            "注意：CAN FD 单帧上限 64 字节，128 字节只能本地编辑、无法发送。"
        )
        self._raw_add_btn.clicked.connect(self._on_add_raw_frame)
        ctrl.addWidget(self._raw_add_btn)
        self._start_btn = QPushButton("开始模拟上报")
        self._start_btn.setProperty("class", "primary")
        self._start_btn.clicked.connect(self._on_start_stop)
        ctrl.addWidget(self._start_btn)
        right_layout.addLayout(ctrl)

        self._value_table = QTreeWidget()
        self._value_table.setColumnCount(NUM_COLS)
        self._value_table.setRootIsDecorated(True)
        self._value_table.setHeaderLabels([
            "信号 / 报文组", "换算公式 / 信号数", "模拟值 / 组周期",
            "手动值 / 所有信号", "自动递增", "状态 / 组状态", "详情", "操作",
        ])
        hdr = self._value_table.header()
        hdr.setSectionResizeMode(COL_SIG, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(COL_FORMULA, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(COL_VALUE, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(COL_MANUAL, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(COL_RAMP, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(COL_STATUS, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(COL_DETAIL, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(COL_ACTION, QHeaderView.ResizeMode.Fixed)
        self._value_table.setColumnWidth(COL_SIG, dp(200))
        self._value_table.setColumnWidth(COL_VALUE, dp(150))
        # 组行的「所有信号」勾选框也放在该列，宽度需容得下四字 + 指示器
        self._value_table.setColumnWidth(COL_MANUAL, dp(100))
        self._value_table.setColumnWidth(COL_DETAIL, 160)
        # 原始报文组在该列放「发送/停止 + 删除」两个按钮，故留出双按钮宽度
        self._value_table.setColumnWidth(COL_ACTION, dp(108))
        self._value_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._value_table.setAlternatingRowColors(True)
        # 行高：setItemWidget 放入的控件高度 = 行高 - 上下 padding。
        # 原来 min-height:24px + padding:5px 只给下拉框留 24px，而 QComboBox
        # 的 sizeHint 高度就有 25px，被压扁 1px 导致选中后文字上下被切。
        # 这里把 min-height 提到 30px（控件可用 30px，比 sizeHint 富余 5px）。
        self._value_table.setStyleSheet(
            "QTreeWidget::item { min-height: 30px; padding: 5px 6px; }"
        )
        right_layout.addWidget(self._value_table, stretch=2)

        right_layout.addWidget(QLabel("发送日志:"))
        self._log_list = QTableWidget()
        self._log_list.setColumnCount(3)
        self._log_list.setHorizontalHeaderLabels(["ID", "Data", "发送计数"])
        self._log_list.setColumnWidth(0, dp(90))
        self._log_list.setColumnWidth(1, dp(260))
        self._log_list.setColumnWidth(2, dp(72))
        self._log_list.setAlternatingRowColors(True)
        right_layout.addWidget(self._log_list, stretch=1)

        splitter.addWidget(right)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 3)
        splitter.setSizes([300, 900])
        layout.addWidget(splitter)

    # ────────────────────── 公共接口 ──────────────────────

    def set_messages(self, messages: list[MessageDef]):
        self._messages = messages

    def set_dbc_path(self, dbc_path: str):
        self._dbc_path = dbc_path
        self._dbc = None
        if dbc_path:
            db, _err = load_dbc(dbc_path)
            self._dbc = db

    def set_connection(self, interface_type: str, channel: str, bitrate: int):
        """由「连接状态」页注入设备类型/通道/波特率（本页不再自带控件）"""
        self._interface_type = interface_type
        self._channel = channel
        self._bitrate = bitrate

    def set_connection_manager(self, manager: CanConnectionManager):
        """注入进程内共享连接管理器（总线由它统一持有，本页只取用不自建）"""
        self._manager = manager

    def set_value_db(self, db: dict):
        """注入 Excel 矩阵值库（dict[信号名, SignalValueInfo]）。

        供「连接状态」页在加载矩阵 xls 后调用，刷新已添加信号的模拟值下拉，
        使枚举下拉与「范围边界 mock」立即可见；未加载 xls 时传入空字典即可。
        """
        self._value_db = db or {}
        self._refresh_value_combos()

    def _refresh_value_combos(self):
        """xls 加载后，用最新值库重建每一行的模拟值下拉（尽量保留原选择）。"""
        for key, rd in self._row_data.items():
            combo = rd["value_combo"]
            prev = combo.currentData()
            choices = self._choices_of(key)
            combo.blockSignals(True)
            combo.clear()
            if choices:
                for raw_val, desc in choices.items():
                    combo.addItem(f"{raw_val} - {desc}", raw_val)
            combo.addItem("手动模拟", "__manual__")
            idx = combo.findData(prev) if prev is not None else -1
            combo.setCurrentIndex(idx if idx >= 0 else 0)
            combo.blockSignals(False)
            self._on_value_mode_changed(key)

    def add_selected_signals(self, signals: list):
        """由「信号分组」窗分发按钮添加信号（去重，保留已输入数值）。

        已在「原始报文」里手工创建的 ID 不接受其信号：同一 ID 若同时存在原始报文
        组与信号报文组，两帧会按各自周期交错发出、互相覆盖，表现为「填的信号值
        没生效」。这里跳过并提示，由用户决定删哪一侧。
        """
        blocked = []
        allowed = []
        for key in signals:
            fid = self._frame_id_of(key[0])
            if fid is not None and fid in self._raw_groups:
                blocked.append(fid)
                continue
            allowed.append(key)
        if blocked:
            ids = "、".join(f"0x{f:03X}" for f in sorted(set(blocked)))
            QMessageBox.information(
                self, "提示",
                f"以下 ID 已存在手工原始报文组，本次不添加其信号：\n{ids}\n"
                f"如需按 DBC 信号模拟，请先删除对应的原始报文组（组行「✕」）。",
            )
        new = [(m, s) for m, s in allowed if (m, s) not in self._sel_signals]
        if not new:
            return
        for key in new:
            self._sel_signals.add(key)
        # 延迟追加新行（保留已有行的用户输入值）
        QTimer.singleShot(0, lambda: self._add_table_rows(new))

    # ────────────────────── 查找辅助 ──────────────────────

    def _find_sig_def(self, msg_name: str, sig_name: str) -> SignalDef | None:
        for m in self._messages:
            if m.name == msg_name:
                for s in m.signals:
                    if s.name == sig_name:
                        return s
        return None

    def _frame_id_of(self, msg_name: str) -> int | None:
        for m in self._messages:
            if m.name == msg_name:
                return m.frame_id
        return None

    def _dbc_cycle_of(self, frame_id: int) -> int:
        if self._dbc is not None:
            try:
                ct = self._dbc.get_message_by_frame_id(frame_id).cycle_time
                if ct and ct > 0:
                    return int(ct)
            except Exception:  # noqa: BLE001
                pass
        return 100

    # ────────────────────── 表格行构建 ──────────────────────

    def _formula_text(self, sdef: SignalDef) -> str:
        scale = sdef.scale
        offset = sdef.offset
        if scale == 1 and offset == 0:
            return "x"
        if scale == 1:
            return f"x+{offset}" if offset > 0 else f"x{offset}"
        if offset == 0:
            return f"x*{scale}"
        return f"x*{scale}+{offset}" if offset > 0 else f"x*{scale}{offset}"

    def _all_keys_of_frame(self, frame_id: int) -> list:
        """该 CAN ID 报文在 DBC 中的全部信号 key（按 DBC 顺序）。"""
        for m in self._messages:
            if m.frame_id == frame_id:
                return [(m.name, s.name) for s in m.signals]
        return []

    def _mark_row_extra(self, key: tuple, extra: bool):
        """标记某行是否为「所有信号」展开出来的补充行（置灰以区别于已选信号）。"""
        rd = self._row_data.get(key)
        if rd is None:
            return
        rd["extra"] = extra
        item = rd["status_item"]
        item.setForeground(COL_SIG, QColor("#9090a0" if extra else "#e0e0e0"))
        item.setToolTip(
            COL_SIG,
            "「所有信号」展开的补充信号：可修改模拟值并随整帧发送，\n"
            "取消勾选「所有信号」后会被移除（不影响已选信号）。" if extra else "",
        )

    def _add_table_rows(self, keys: list, extra: bool = False):
        for key in keys:
            if key in self._row_data:
                # 已存在的行：若它原本是补充行、现在被用户正式选中，则恢复正常样式
                if not extra:
                    self._mark_row_extra(key, False)
                continue
            msg_name, sig_name = key
            sdef = self._find_sig_def(msg_name, sig_name)
            frame_id = self._frame_id_of(msg_name)
            lo = sdef.min_val if sdef else 0.0
            hi = sdef.max_val if sdef else 100.0
            unit = sdef.unit if sdef else ""
            dbc_cycle = self._dbc_cycle_of(frame_id) if frame_id is not None else 100

            # ── 报文组：首次出现该 frame_id 时创建组行 ──
            grp = self._groups.get(frame_id)
            if grp is None:
                grp_item = QTreeWidgetItem(self._value_table)
                grp_item.setText(COL_SIG, f"报文组 0x{frame_id:03X}  {msg_name}")
                set_payload(grp_item, frame_id)
                # 组周期（组内所有信号共享）
                cycle_spin = QSpinBox()
                cycle_spin.setRange(10, 5000)
                cycle_spin.setValue(dbc_cycle)
                cycle_spin.setSuffix(" ms")
                cycle_spin.valueChanged.connect(
                    lambda _v, f=frame_id: self._on_group_cycle_changed(f)
                )
                self._value_table.setItemWidget(grp_item, COL_VALUE, cycle_spin)
                # 「所有信号」：勾选后展开该报文在 DBC 中的全部信号供修改模拟值，
                # 取消勾选则仅保留用户已选信号（补充行连同其取值一并移除）。
                all_chk = QCheckBox("所有信号")
                all_chk.setToolTip(
                    "勾选：显示该报文的全部信号，均可修改模拟值并随整帧发送\n"
                    "取消：仅保留你已选择的信号"
                )
                all_chk.toggled.connect(
                    lambda ck, f=frame_id: self._on_show_all_toggled(f, ck)
                )
                self._value_table.setItemWidget(grp_item, COL_MANUAL, all_chk)
                grp_status = QTreeWidgetItem(grp_item)
                grp_status.setText(COL_STATUS, "停止")
                grp_btn = QPushButton("发送")
                grp_btn.setFixedHeight(dp(20))
                grp_btn.setStyleSheet(
                    "QPushButton{padding:1px 4px;font-size:11px;}"
                )
                grp_btn.clicked.connect(
                    lambda _checked, f=frame_id: self._toggle_group(f)
                )
                self._value_table.setItemWidget(grp_item, COL_ACTION, grp_btn)
                grp = {
                    "msg_name": msg_name, "keys": [], "cycle": dbc_cycle,
                    "timer": None, "sending": False, "item": grp_item,
                    "cycle_spin": cycle_spin, "status_item": grp_status,
                    "send_btn": grp_btn,
                    "all_chk": all_chk, "show_all": False,
                }
                self._groups[frame_id] = grp
            grp["keys"].append(key)

            # ── 信号子行 ──
            row = QTreeWidgetItem(grp["item"])
            row.setText(COL_SIG, f"{sig_name}  ({msg_name})")
            set_payload(row, key)

            row.setText(COL_FORMULA, self._formula_text(sdef) if sdef else "")
            row.setText(COL_DETAIL, "")
            # 若该报文组已在发送中（如监控进行中加入同 ID 新信号），新行状态
            # 应同步为「发送中」，而非错误的「停止」（Bug3 修复）
            row.setText(COL_STATUS, "发送中" if grp["sending"] else "停止")
            row.setForeground(
                COL_STATUS, QColor("#44CC44" if grp["sending"] else "#888888")
            )

            # 模拟值：枚举下拉（来自信号矩阵 choices）+ 「手动模拟」项。
            choices = self._choices_of(key)
            value_combo = QComboBox()
            if choices:
                for raw_val, desc in choices.items():
                    value_combo.addItem(f"{raw_val} - {desc}", raw_val)
            value_combo.addItem("手动模拟", "__manual__")
            value_combo.setCurrentIndex(0)
            value_combo.currentIndexChanged.connect(
                lambda _i, k=key: self._on_value_mode_changed(k)
            )
            self._value_table.setItemWidget(row, COL_VALUE, value_combo)

            manual_edit = QLineEdit()
            manual_edit.setPlaceholderText("手动原始值(支持0x)")
            # 手动值编辑完成后刷新发送线程的值快照。拖动窗口期间用户不会改值，
            # 快照保持不动，发送线程据此持续上报（这正是本次修复的关键）。
            manual_edit.editingFinished.connect(
                lambda: self._sync_values_to_worker(mark_errors=True)
            )
            self._value_table.setItemWidget(row, COL_MANUAL, manual_edit)

            ramp_chk = QCheckBox()
            ramp_chk.setEnabled(hi > lo)
            self._value_table.setItemWidget(row, COL_RAMP, ramp_chk)

            remove_btn = QPushButton("移除")
            remove_btn.setFixedHeight(dp(20))
            remove_btn.setMaximumWidth(dp(56))
            remove_btn.setStyleSheet(
                "QPushButton{padding:1px 4px;font-size:11px;}"
            )
            remove_btn.clicked.connect(
                lambda _checked, k=key: self._remove_one_signal(k)
            )
            self._value_table.setItemWidget(row, COL_ACTION, remove_btn)

            self._row_data[key] = {
                "sdef": sdef, "frame_id": frame_id, "unit": unit,
                "value_combo": value_combo, "manual_edit": manual_edit,
                "ramp_chk": ramp_chk, "status_item": row,
                "detail_item": row, "grp_item": grp["item"],
                "extra": extra,
            }
            # 补充行置灰，与用户已选信号区分
            if extra:
                self._mark_row_extra(key, True)
                # 无枚举可选的补充信号会落到「手动模拟」，若留空则每次发送都
                # 报“请填写手动值”并刷红一片。这里预填 0，用户可再改。
                if not choices:
                    manual_edit.setText("0")
            # 初始化手动值输入框可用状态（默认选枚举时禁用）
            self._on_value_mode_changed(key)
        # 信号加入本页后默认展开所属报文组，用户可直接看到组内信号行
        # （同一组只展开一次，避免逐行重复触发布局）
        expanded = set()
        for key in keys:
            rd = self._row_data.get(key)
            if rd is None or rd["frame_id"] in expanded:
                continue
            expanded.add(rd["frame_id"])
            rd["grp_item"].setExpanded(True)
        self._refresh_group_summaries()
        self._refresh_sel_list()
        # 组正在发送时，把更新后的 keys 与取值同步给发送线程，否则新信号
        # 虽显示「发送中」，其取值会被旧的 keys 白名单过滤掉而不生效
        self._resync_group_to_worker(
            {self._row_data[k]["frame_id"] for k in keys if k in self._row_data}
        )
        # 新增信号不改变发送状态（未开始发送），但确保按钮与实际状态一致
        self._refresh_send_button()

    def _on_show_all_toggled(self, frame_id: int, checked: bool):
        """报文组「所有信号」勾选框：展开/收起该报文的全部 DBC 信号。

        - 勾选：把该报文中尚未显示的信号作为「补充行」加入组内，可正常修改
          模拟值 / 手动值 / 自动递增，并随整帧一起发送；
        - 取消：只移除补充行，用户已选信号及其已填模拟值原样保留。
        """
        grp = self._groups.get(frame_id)
        if grp is None:
            return
        grp["show_all"] = checked
        if checked:
            extras = [
                k for k in self._all_keys_of_frame(frame_id)
                if k not in self._row_data
            ]
            if extras:
                self._add_table_rows(extras, extra=True)
                grp["item"].setExpanded(True)
                return
        else:
            extras = [k for k in list(grp["keys"]) if k not in self._sel_signals]
            if extras:
                self._remove_rows(set(extras))
                return
        self._refresh_group_summaries()

    def _refresh_group_summaries(self):
        """刷新各报文组的「信号数」概览列，便于一眼看清组内信号。"""
        for fid, grp in self._groups.items():
            n = len(grp["keys"])
            extra = sum(1 for k in grp["keys"] if k not in self._sel_signals)
            grp["item"].setText(
                COL_FORMULA,
                f"{n} 个信号（含 {extra} 补充）" if extra else f"{n} 个信号",
            )

    def _on_group_cycle_changed(self, frame_id: int):
        """组周期 SpinBox 变化时同步到组的周期值；运行中修改即时生效
        （组 timer 每次 timeout 复用最新 grp[\"cycle\"] 作为启动间隔）。"""
        grp = self._groups.get(frame_id)
        if grp is not None:
            grp["cycle"] = grp["cycle_spin"].value()
            if self._worker is not None:
                # enabled 传当前发送状态：仅更新周期，不改变启停
                self._worker.set_group(
                    frame_id, grp["keys"], grp["cycle"], grp["sending"]
                )

    def _refresh_sel_list(self):
        self._sel_list.blockSignals(True)
        self._sel_list.clear()
        for msg_name, sig_name in sorted(self._sel_signals):
            item = QListWidgetItem(f"{sig_name}  ({msg_name})")
            set_payload(item, (msg_name, sig_name))
            self._sel_list.addItem(item)
        self._sel_list.blockSignals(False)

    def _destroy_group(self, frame_id: int):
        """销毁整个报文组：停发、清理组内所有行（含「所有信号」补充行）。"""
        grp = self._groups.pop(frame_id, None)
        if grp is None:
            return
        # 先屏蔽「所有信号」勾选框的信号：销毁组会连带删除该控件，
        # 避免析构过程中回调 _on_show_all_toggled 造成重入。
        chk = grp.get("all_chk")
        if chk is not None:
            try:
                chk.blockSignals(True)
            except RuntimeError:  # 控件已被 Qt 释放
                pass
        # 通知发送线程移除该组（周期发送已不依赖主线程 QTimer）
        if self._worker is not None:
            self._worker.remove_group(frame_id)
        grp["sending"] = False
        for k in list(grp["keys"]):
            self._row_data.pop(k, None)
        idx = self._value_table.indexOfTopLevelItem(grp["item"])
        if idx >= 0:
            self._value_table.takeTopLevelItem(idx)

    def _remove_rows(self, keys: set):
        affected = set()   # 受影响报文 ID，用于末尾同步发送线程的组定义
        for key in keys:
            rd = self._row_data.pop(key, None)
            if rd is None:
                continue
            affected.add(rd["frame_id"])
            grp = self._groups.get(rd["frame_id"])
            if grp is not None and key in grp["keys"]:
                grp["keys"].remove(key)
            # 从树中移除信号子行
            grp_item = rd.get("grp_item")
            if grp_item is not None:
                for ci in range(grp_item.childCount()):
                    child = grp_item.child(ci)
                    if get_payload(child) == key:
                        grp_item.takeChild(ci)
                        break
        # 组内已无「用户已选」信号时整组销毁：否则勾了「所有信号」的组在用户
        # 移除掉自己选的信号后，会只剩补充行留在表里空转、甚至继续参与发送。
        for fid in list(self._groups.keys()):
            if not any(k in self._sel_signals for k in self._groups[fid]["keys"]):
                self._destroy_group(fid)
        self._refresh_group_summaries()
        # 组仍在发送时同步 keys，避免已移除的信号继续按快照里的旧值发出
        self._resync_group_to_worker(affected)
        # 移除信号可能删掉正在发送的报文组，需按实际状态刷新顶部按钮
        self._refresh_send_button()

    def _remove_one_signal(self, key: tuple):
        """信号行「移除」按钮：从所在报文组移除该信号。"""
        self._sel_signals.discard(key)
        self._remove_rows({key})
        self._refresh_sel_list()

    def _remove_selected(self):
        keys = {get_payload(item) for item in self._sel_list.selectedItems()}
        if not keys:
            return
        self._sel_signals -= keys
        self._remove_rows(keys)
        self._refresh_sel_list()

    def clear_selected_signals(self):
        """清空已选信号（供「替换」模式分发使用：先清空再填入整组信号）。

        与「清空」按钮一致：只清除信号报文组，保留手工创建的原始报文组。
        """
        self._clear_selected()

    def _clear_selected(self):
        """清空「已选信号」及其报文组；手工原始报文组不受影响。"""
        self._stop_all()
        # 逐组销毁而不是 _value_table.clear()：后者会连原始报文组的行一起删掉，
        # 而原始报文是用户手写的原始数据，不应被「清空已选信号」误删。
        for fid in list(self._groups.keys()):
            self._destroy_group(fid)
        self._sel_signals.clear()
        self._row_data.clear()
        self._groups.clear()
        self._refresh_sel_list()
        self._refresh_send_button()

    # ────────────────────── 原始报文组（手工）──────────────────────

    def _on_add_raw_frame(self):
        """「＋ 原始报文」按钮：输入帧 ID 后新建一个手工原始报文组。"""
        text, ok = QInputDialog.getText(
            self, "新建原始报文",
            "帧 ID（十六进制，如 0x112 / 0x18FF50E5）:",
        )
        if not ok:
            return
        raw = (text or "").strip()
        if not raw:
            return
        try:
            frame_id = int(raw, 16)
        except ValueError:
            QMessageBox.warning(self, "帧 ID 无效", f"无法解析帧 ID: {raw}")
            return
        if not 0 <= frame_id <= 0x1FFFFFFF:
            QMessageBox.warning(
                self, "帧 ID 无效", "帧 ID 必须在 0x0 ~ 0x1FFFFFFF 之间"
            )
            return
        if frame_id in self._raw_groups:
            QMessageBox.information(
                self, "提示", f"原始报文 0x{frame_id:03X} 已存在"
            )
            return
        if frame_id in self._groups:
            QMessageBox.information(
                self, "提示",
                f"0x{frame_id:03X} 已存在按 DBC 分组的信号报文组，\n"
                f"请先移除该报文组后再新建原始报文（同一 ID 不能同时存在两类组）。",
            )
            return
        self._create_raw_group(frame_id)
        self._refresh_send_button()

    def _detect_dlc(self, frame_id: int) -> tuple[int, str]:
        """识别该 ID 的数据长度：优先 DBC（cantools），其次已加载的报文定义。

        返回 (dlc, 报文名)。识别不到时报文名为空、长度回落为 8 字节，由用户
        在下拉框中手动选择（默认档位 8/16/32/64/128）。识别到的长度只要是
        合法 CAN 长度（如经典帧 4 字节）就原样保留，不会被强行改成 8 —— 那会
        直接改变要发送的帧内容。
        """
        if self._dbc is not None:
            try:
                msg = self._dbc.get_message_by_frame_id(frame_id)
                length = getattr(msg, "length", None)
                if isinstance(length, int) and length > 0:
                    return length, getattr(msg, "name", "") or ""
            except Exception:  # noqa: BLE001 — DBC 中无此 ID
                pass
        for m in self._messages:
            if getattr(m, "frame_id", None) == frame_id:
                dlc = getattr(m, "dlc", 0) or 0
                if dlc > 0:
                    return int(dlc), getattr(m, "name", "") or ""
        return 8, ""

    def _create_raw_group(self, frame_id: int):
        """在报文表里创建一个原始报文组（ID 已校验，长度自动识别）。

        组行只放周期 / 数据长度 / 状态 / 操作；原始数据编辑框放在组内子行，
        并把该行首列设为跨列（setFirstColumnSpanned），从而占满整行宽度 ——
        详情列只有 160px，64 字节要横向滚动才看得全。
        """
        dlc, msg_name = self._detect_dlc(frame_id)
        # 识别到的长度可能不是合法 CAN 长度（异常 DBC），此时回落 8 字节
        if dlc not in LEGAL_DLC:
            dlc = 8
        cycle = self._dbc_cycle_of(frame_id)

        grp_item = QTreeWidgetItem(self._value_table)
        title = f"原始报文 0x{frame_id:03X}"
        if msg_name:
            title += f"  {msg_name}"
        grp_item.setText(COL_SIG, title)
        set_payload(grp_item, frame_id)
        grp_item.setText(COL_FORMULA, f"原始数据（{dlc} 字节）")
        grp_item.setToolTip(
            COL_SIG,
            "手工原始报文：数据不经 DBC 编码，按下方填写的字节原样发送。\n"
            "长度优先按 DBC 中同 ID 报文自动识别，可在「数据长度」列手动修改。\n"
            "原始字节在展开后的「数据」子行里编辑（跨整行显示）。",
        )

        cycle_spin = QSpinBox()
        cycle_spin.setRange(10, 5000)
        cycle_spin.setValue(cycle)
        cycle_spin.setSuffix(" ms")
        cycle_spin.valueChanged.connect(
            lambda _v, f=frame_id: self._on_raw_cycle_changed(f)
        )
        self._value_table.setItemWidget(grp_item, COL_VALUE, cycle_spin)

        dlc_combo = QComboBox()
        self._refill_dlc_combo(dlc_combo, dlc)
        dlc_combo.setToolTip(
            "该报文的数据长度。\n"
            "下拉档位：8 / 16 / 32 / 64 / 128 字节；粘贴或 DBC 识别到的其它"
            "合法长度会临时补入本下拉。\n"
            "注意：CAN FD 单帧上限为 64 字节，128 字节仅用于本地编辑，"
            "无法上总线。"
        )
        dlc_combo.currentIndexChanged.connect(
            lambda _i, f=frame_id: self._on_raw_dlc_changed(f)
        )
        self._value_table.setItemWidget(grp_item, COL_MANUAL, dlc_combo)

        # 状态直接写在组行的状态列（原始报文组无信号子行，不必再挂状态子行）
        grp_item.setText(COL_STATUS, "停止")
        grp_item.setForeground(COL_STATUS, QColor("#888888"))

        send_btn = QPushButton("发送")
        send_btn.setFixedHeight(dp(20))
        send_btn.setStyleSheet("QPushButton{padding:1px 4px;font-size:11px;}")
        send_btn.clicked.connect(
            lambda _c, f=frame_id: self._toggle_raw_group(f)
        )
        del_btn = QPushButton("✕")
        del_btn.setFixedHeight(dp(20))
        del_btn.setMaximumWidth(dp(26))
        del_btn.setToolTip("删除该原始报文组")
        del_btn.setStyleSheet("QPushButton{padding:1px 2px;font-size:11px;}")
        del_btn.clicked.connect(
            lambda _c, f=frame_id: self._remove_raw_group(f)
        )
        btn_box = QWidget()
        btn_layout = QHBoxLayout(btn_box)
        btn_layout.setContentsMargins(0, 0, 0, 0)
        btn_layout.setSpacing(dp(3))
        btn_layout.addWidget(send_btn)
        btn_layout.addWidget(del_btn)
        self._value_table.setItemWidget(grp_item, COL_ACTION, btn_box)

        # ── 组内「数据」子行：首列跨列，编辑框占满整行 ──
        data_item = QTreeWidgetItem(grp_item)
        data_item.setFirstColumnSpanned(True)
        data_item.setSizeHint(COL_SIG, QSize(0, dp(58)))
        data_edit = _HexEditor(_hex_text(bytes(dlc)))
        data_edit.setPlaceholderText(
            "逐字节十六进制，如 00 11 22 ...（支持 001122 / 0x00,0x11 写法）"
        )
        data_edit.setToolTip(
            "直接编辑该报文的原始字节：支持“00 11 22”“001122”“0x00,0x11”写法。\n"
            "输入长度与「数据长度」不一致时，若长度本身合法会自动切换长度；\n"
            "编辑过程中不完整的输入不会被打红，失焦或开始发送时才做完整校验。"
        )
        data_edit.editingFinished.connect(
            lambda f=frame_id: self._on_raw_data_edited(f)
        )
        # 边输入边解析（防抖）：只在不完整时保持静默，避免边打边标红
        data_edit.textChanged.connect(
            lambda f=frame_id: self._on_raw_edit_changed(f)
        )
        data_box = QWidget()
        data_box_layout = QHBoxLayout(data_box)
        data_box_layout.setContentsMargins(dp(2), dp(2), dp(2), dp(2))
        data_box_layout.setSpacing(dp(6))
        data_box_layout.addWidget(QLabel("数据:"))
        data_box_layout.addWidget(data_edit, 1)
        self._value_table.setItemWidget(data_item, COL_SIG, data_box)

        self._raw_groups[frame_id] = {
            "frame_id": frame_id,
            "msg_name": msg_name,
            "dlc": dlc,
            "data": bytes(dlc),
            "cycle": cycle,
            "sending": False,
            "item": grp_item,
            "cycle_spin": cycle_spin,
            "dlc_combo": dlc_combo,
            "data_item": data_item,
            "data_edit": data_edit,
            "status_item": grp_item,
            "send_btn": send_btn,
            "error": "",
        }
        # 新建即可见：默认展开，用户能直接看到并编辑数据子行
        grp_item.setExpanded(True)
        self._status_label.setText(f"已新建原始报文 0x{frame_id:03X}（{dlc} 字节）")

    @staticmethod
    def _dlc_label(n: int) -> str:
        return f"{n} 字节"

    def _refill_dlc_combo(self, combo: QComboBox, dlc: int):
        """按「默认档位 + 当前长度」重建下拉项，并选中 dlc（屏蔽信号）。"""
        combo.blockSignals(True)
        combo.clear()
        for n in _dlc_items_for(dlc):
            combo.addItem(self._dlc_label(n), n)
        idx = combo.findData(dlc)
        combo.setCurrentIndex(idx if idx >= 0 else 0)
        combo.blockSignals(False)

    def _set_hex_text(self, grp: dict, text: str):
        """程序化回填编辑器文本（屏蔽 textChanged，避免再次触发解析）。"""
        edit = grp["data_edit"]
        edit.blockSignals(True)
        edit.setText(text)
        edit.blockSignals(False)

    def _on_raw_edit_changed(self, frame_id: int):
        """编辑中：启动防抖解析（只有完整且合法时才写入数据并同步发送线程）。"""
        self._raw_edit_pending = frame_id
        self._raw_edit_timer.start()

    def _on_raw_edit_timeout(self):
        """防抖到期：静默解析一次（不完整输入不标红，避免边打边闪红）。"""
        frame_id = self._raw_edit_pending
        self._raw_edit_pending = None
        if frame_id is None:
            return
        self._on_raw_data_edited(frame_id, quiet=True)

    def _set_raw_status(self, frame_id: int, text: str, color: str):
        """设置原始报文组的状态文本与颜色。"""
        grp = self._raw_groups.get(frame_id)
        if grp is None:
            return
        grp["status_item"].setText(COL_STATUS, text)
        grp["status_item"].setForeground(COL_STATUS, QColor(color))

    def _refresh_raw_status(self, frame_id: int):
        """按「长度是否超限 + 是否发送中」刷新状态列。

        128 字节档位可选但发不出去：这里在状态列直接标「超限」，用户不必等到
        点「发送」被弹窗拦下才知道。
        """
        grp = self._raw_groups.get(frame_id)
        if grp is None:
            return
        n = len(grp["data"])
        if n > CAN_FD_MAX_BYTES:
            self._set_raw_status(frame_id, "超限", "#FFA500")
            grp["item"].setToolTip(
                COL_STATUS,
                f"{n} 字节超过 CAN FD 单帧上限 {CAN_FD_MAX_BYTES} 字节，无法发送。\n"
                f"请在「数据长度」中改为 64 字节及以下。",
            )
            return
        grp["item"].setToolTip(COL_STATUS, "")
        if grp["sending"]:
            self._set_raw_status(frame_id, "发送中", "#44CC44")
        else:
            self._set_raw_status(frame_id, "停止", "#888888")

    def _on_raw_cycle_changed(self, frame_id: int):
        """原始报文组周期变化：同步到组并推送发送线程（运行中即时生效）。"""
        grp = self._raw_groups.get(frame_id)
        if grp is None:
            return
        grp["cycle"] = grp["cycle_spin"].value()
        self._sync_raw_group_to_worker(frame_id)

    def _on_raw_dlc_changed(self, frame_id: int):
        """数据长度下拉变化：裁剪/补零当前数据以匹配新长度。"""
        grp = self._raw_groups.get(frame_id)
        if grp is None:
            return
        dlc = grp["dlc_combo"].currentData()
        try:
            dlc = int(dlc)
        except (TypeError, ValueError):
            return
        old = grp["data"]
        if len(old) < dlc:
            new_data = old + bytes(dlc - len(old))
        else:
            new_data = old[:dlc]
        grp["dlc"] = dlc
        grp["data"] = new_data
        grp["error"] = ""
        self._set_hex_text(grp, _hex_text(new_data))
        grp["item"].setText(COL_FORMULA, f"原始数据（{dlc} 字节）")
        self._refresh_raw_status(frame_id)
        self._sync_raw_group_to_worker(frame_id)

    def _on_raw_data_edited(self, frame_id: int, quiet: bool = False) -> bool:
        """解析原始数据输入框并写回组数据；返回数据是否合法。

        - 内容非法 / 长度非法（非合法 CAN、CAN FD 长度）时置红并不改数据；
        - 长度变化且本身合法时，自动同步「数据长度」下拉，避免用户还要再点一次；
        - quiet=True（编辑过程中的防抖解析）：非法输入**不标红、不改状态**，
          因为用户可能才敲了一半；失焦或开始发送时会再走一次严格校验。
        """
        grp = self._raw_groups.get(frame_id)
        if grp is None:
            return False
        text = grp["data_edit"].text()
        data = _parse_hex_bytes(text)
        if data is None:
            grp["error"] = "非法的十六进制数据"
        elif not data:
            grp["error"] = "原始数据不能为空"
        elif len(data) > MAX_RAW_BYTES:
            grp["error"] = (
                f"数据长度 {len(data)} 字节超过上限 {MAX_RAW_BYTES} 字节"
            )
        elif len(data) != grp["dlc"]:
            if len(data) in LEGAL_DLC:
                grp["dlc"] = len(data)
                combo = grp["dlc_combo"]
                # 长度不在默认档位内（如经典帧 4 字节）：先补进下拉再选中，
                # 否则 setCurrentIndex(findData(...)) 会落到 -1 导致下拉空白
                if combo.findData(len(data)) < 0:
                    self._refill_dlc_combo(combo, len(data))
                combo.blockSignals(True)
                combo.setCurrentIndex(combo.findData(len(data)))
                combo.blockSignals(False)
                grp["item"].setText(
                    COL_FORMULA, f"原始数据（{len(data)} 字节）"
                )
                grp["error"] = ""
            else:
                grp["error"] = (
                    f"数据长度 {len(data)} 字节不是合法 CAN/CAN FD 长度"
                    f"（可选: {', '.join(str(n) for n in LEGAL_DLC)}）"
                )
        else:
            grp["error"] = ""

        if grp["error"]:
            if quiet:
                # 编辑中：保留上一次合法数据与状态，不刷红也不弹提示
                return False
            grp["status_item"].setText(COL_STATUS, "错误")
            grp["status_item"].setForeground(COL_STATUS, QColor("#FF4444"))
            grp["item"].setToolTip(COL_STATUS, grp["error"])
            return False

        grp["data"] = data
        # 规范化显示（统一大写、逐字节空格分隔）。屏蔽 textChanged 后再回填，
        # 否则会再次触发防抖解析（虽能收敛，但白白多跑一轮）。
        normalized = _hex_text(data)
        if text != normalized:
            self._set_hex_text(grp, normalized)
        grp["item"].setToolTip(COL_STATUS, "")
        self._refresh_raw_status(frame_id)
        self._sync_raw_group_to_worker(frame_id)
        return True

    def _sync_raw_group_to_worker(self, frame_id: int):
        """把原始报文组的数据/周期/启停状态推送到发送线程。

        超限长度（> 64 字节）不上总线：这里显式把 enable 置 False，否则发送
        线程会按周期反复尝试、每帧刷一次错。
        """
        if self._worker is None:
            return
        grp = self._raw_groups.get(frame_id)
        if grp is None:
            return
        sendable = len(grp["data"]) <= CAN_FD_MAX_BYTES
        self._worker.set_raw_group(
            frame_id, grp["data"], grp["cycle"], grp["sending"] and sendable
        )

    def _toggle_raw_group(self, frame_id: int):
        grp = self._raw_groups.get(frame_id)
        if grp is None:
            return
        if grp["sending"]:
            self._stop_raw_group(frame_id)
        else:
            self._start_raw_group(frame_id)

    def _start_raw_group(self, frame_id: int):
        """启动单个原始报文组的周期发送（不依赖 DBC）。"""
        grp = self._raw_groups.get(frame_id)
        if grp is None or grp["sending"]:
            return
        # 输入框可能还有未提交的改动（未失焦）：先按当前文本重新解析
        if not self._on_raw_data_edited(frame_id):
            QMessageBox.warning(
                self, "提示",
                f"0x{frame_id:03X} 的原始数据无效：{grp['error']}",
            )
            return
        # 128 字节档位只允许本地编辑：CAN FD 单帧上限 64 字节，发送前拦下
        if len(grp["data"]) > CAN_FD_MAX_BYTES:
            QMessageBox.warning(
                self, "无法发送",
                f"0x{frame_id:03X} 的数据长度为 {len(grp['data'])} 字节，超过 "
                f"CAN FD 单帧上限 {CAN_FD_MAX_BYTES} 字节。\n"
                f"请在「数据长度」中改为 64 字节及以下，或缩短原始数据。",
            )
            return
        if not self._ensure_bus():
            return
        worker = self._ensure_worker()
        grp["sending"] = True
        worker.set_raw_group(frame_id, grp["data"], grp["cycle"], True)
        self._set_raw_status(frame_id, "发送中", "#44CC44")
        grp["send_btn"].setText("停止")
        self._refresh_send_button()
        self._status_label.setText(self._sending_summary())

    def _stop_raw_group(self, frame_id: int):
        """停止单个原始报文组的周期发送。"""
        grp = self._raw_groups.get(frame_id)
        if grp is None:
            return
        grp["sending"] = False
        if self._worker is not None:
            self._worker.set_raw_group_enabled(frame_id, False)
        self._set_raw_status(frame_id, "停止", "#888888")
        grp["send_btn"].setText("发送")
        self._refresh_send_button()
        if not self._any_sending():
            self._stop_worker()
            self._status_label.setText("已停止")

    def _remove_raw_group(self, frame_id: int):
        """删除原始报文组（需确认：数据为用户手工填写，删除不可撤销）。"""
        grp = self._raw_groups.get(frame_id)
        if grp is None:
            return
        reply = QMessageBox.question(
            self, "确认删除",
            f"确定删除原始报文组 0x{frame_id:03X} 及其原始数据吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        grp["sending"] = False
        if self._worker is not None:
            self._worker.remove_raw_group(frame_id)
        idx = self._value_table.indexOfTopLevelItem(grp["item"])
        if idx >= 0:
            self._value_table.takeTopLevelItem(idx)
        self._raw_groups.pop(frame_id, None)
        self._refresh_send_button()
        if not self._any_sending():
            self._stop_worker()
            self._status_label.setText("已停止")

    # ────────────────────── 值解析与发送 ──────────────────────

    def _any_sending(self) -> bool:
        """是否存在正在发送的报文组（信号组或原始报文组）。"""
        return any(g["sending"] for g in self._groups.values()) or any(
            g["sending"] for g in self._raw_groups.values()
        )

    def _sending_summary(self) -> str:
        """状态栏文案：信号数 / 报文组数 / 原始报文组数。"""
        parts = [f"{len(self._sel_signals)} 信号", f"{len(self._groups)} 报文组"]
        if self._raw_groups:
            parts.append(f"{len(self._raw_groups)} 原始报文")
        return "模拟上报中: " + " / ".join(parts)

    def _on_value_mode_changed(self, key: tuple):
        """下拉框在「枚举 / 手动模拟」间切换时，启用/禁用手动值输入框。

        切换会改变该行取值来源，故随后刷新发送线程的值快照。
        """
        rd = self._row_data.get(key)
        if rd is None:
            return
        is_manual = rd["value_combo"].currentData() == "__manual__"
        rd["manual_edit"].setEnabled(is_manual)
        self._sync_values_to_worker()

    def _choices_of(self, key: tuple) -> dict:
        """解析该信号的模拟值下拉项（raw 值 -> 描述），按优先级合并来源：

        1) DBC（cantools）枚举优先；
        2) Excel 矩阵枚举（SignalValueInfo.raw_choices）；
        3) Excel 矩阵数值范围 -> 边界测试 mock 原始值（最小/最大/中点等）；
        4) DBC SignalDef.choices 兜底。

        若以上均无，返回空字典，调用方将只显示「手动模拟」。
        """
        # 1) DBC（cantools）枚举优先
        if self._dbc is not None:
            msg_name, sig_name = key
            try:
                msg = self._dbc.get_message_by_name(msg_name)
                sig = msg.get_signal_by_name(sig_name)
                if sig.choices:
                    return dict(sig.choices)
            except Exception:  # noqa: BLE001
                pass
        # 2) Excel 矩阵枚举
        info = self._value_db.get(key[1])
        if info is not None and info.raw_choices:
            return dict(info.raw_choices)
        # 3) Excel 矩阵数值范围 -> 边界测试 mock
        if info is not None:
            mock = info.mock_choices()
            if mock:
                return mock
        # 4) DBC SignalDef.choices 兜底
        sdef = self._find_sig_def(key[0], key[1])
        return dict(sdef.choices) if sdef and sdef.choices else {}

    def _resolve_raw(self, key) -> tuple[bool, int, str]:
        """解析某行的发送原始值。返回 (ok, raw, error_msg)。

        - 下拉选中枚举：raw 即该枚举整数（直接 encode(scaling=False) 发送）；
        - 下拉选中「手动模拟」：解析手动值输入框中的整数（支持 0x 十六进制）。
        """
        rd = self._row_data[key]
        mode = rd["value_combo"].currentData()
        if mode == "__manual__":
            manual = rd["manual_edit"].text().strip()
            if not manual:
                return False, 0, "请填写手动值"
            try:
                raw = int(manual, 16) if manual.lower().startswith("0x") else int(manual)
                return True, raw, ""
            except ValueError:
                return False, 0, f"非法手动值: {manual}"
        # 枚举模式：raw 即下拉选中的整数
        try:
            raw = int(mode)
            return True, raw, ""
        except (TypeError, ValueError):
            return False, 0, "未选择有效枚举值"

    def _ensure_bus(self) -> bool:
        """通过共享管理器建立/复用唯一总线（未连则自动连接）。"""
        if self._manager is None:
            QMessageBox.warning(self, "连接失败", "连接管理器未初始化")
            return False
        bus, err = self._manager.ensure_connected(
            self._interface_type, self._channel, self._bitrate
        )
        if bus is None:
            self._status_label.setText(f"连接失败: {err}")
            QMessageBox.warning(self, "连接失败", err)
            return False
        self._bus = bus
        return True

    # ────────────────────── 发送线程管理 ──────────────────────

    def _ensure_worker(self) -> _SimSendWorker:
        """确保发送线程已创建并运行（懒创建）。"""
        if self._worker is None:
            self._worker = _SimSendWorker(self._manager, self)
            self._worker.sent.connect(self._on_frame_sent)
            self._worker.error.connect(self._on_send_error)
        if not self._worker.isRunning():
            self._worker.set_dbc(self._dbc)
            self._worker.prepare()
            self._worker.start()
        return self._worker

    def _stop_worker(self):
        """停止发送线程并等待其退出（避免析构时线程仍在运行）。"""
        if self._worker is not None:
            self._worker.stop()
            self._worker.wait(2000)

    def _collect_values(self, mark_errors: bool = True) -> dict:
        """收集所有信号行的当前原始值快照（主线程；发送线程据此编码发送）。

        沿用原发送路径的范围检查：超范围时钳制进 [lo, hi] 并在详情列标红，
        保证整帧仍可编码；解析失败的行跳过（不进入快照）。

        mark_errors=False 时只取快照、不改动行的状态 / 详情列——用于「值控件
        变化」触发的被动同步：此刻不能把尚未填值的行标红，否则会覆盖掉报文组
        发送中应有的「发送中」状态（见 test_signal_sim_addsends）。
        """
        snap = {}
        if self._dbc is None:
            return snap
        for key, rd in self._row_data.items():
            detail = rd["detail_item"]
            status = rd["status_item"]
            ok, raw, err = self._resolve_raw(key)
            if not ok:
                if mark_errors:
                    detail.setText(COL_DETAIL, err)
                    detail.setForeground(COL_DETAIL, QColor("#FF4444"))
                    status.setText(COL_STATUS, "错误")
                    status.setForeground(COL_STATUS, QColor("#FF4444"))
                continue
            try:
                msg = self._dbc.get_message_by_frame_id(rd["frame_id"])
                sig = msg.get_signal_by_name(key[1])
                lo, hi = _signal_range(sig)
            except Exception:  # noqa: BLE001
                lo, hi = 0, 2 ** 64 - 1
            if not (lo <= raw <= hi):
                if mark_errors:
                    detail.setText(
                        COL_DETAIL, f"值 {raw} 超出可表示范围[{lo},{hi}]"
                    )
                    detail.setForeground(COL_DETAIL, QColor("#FF4444"))
                    status.setText(COL_STATUS, "错误")
                    status.setForeground(COL_STATUS, QColor("#FF4444"))
                raw = max(lo, min(raw, hi))
            elif mark_errors:
                detail.setText(COL_DETAIL, "")
                detail.setForeground(COL_DETAIL, QColor("#000000"))
            snap[key] = raw
        return snap

    def _sync_values_to_worker(self, mark_errors: bool = False):
        """把当前值快照推送到发送线程（值控件变化 / 启动发送时调用）。

        拖动窗口期间用户不会改动取值，快照保持不变，发送线程据此持续上报——
        这正是「拖窗口时上报不再暂停」的关键。

        mark_errors 默认 False：由添加信号 / 切换取值方式被动触发的同步不去
        改动行的状态列，避免覆盖报文组发送中应有的「发送中」显示。
        """
        if self._worker is None:
            return
        self._worker.set_dbc(self._dbc)
        snap = self._collect_values(mark_errors=mark_errors)
        self._last_values = snap
        self._worker.set_values(snap)

    def _resync_group_to_worker(self, frame_ids):
        """把变化后的组定义（keys）与最新值快照推给发送线程。

        为什么必须做：UI 侧的 grp["keys"] 与发送线程 _groups[fid]["keys"] 是
        两份独立数据。运行中增删组内信号若只改 UI，发送线程仍按旧 keys 过滤
        值快照，会出现两种错位：
        - 新增的信号即使显示「发送中」，其取值也会被 keys 白名单过滤掉，实际
          按 _encode_sim_frame 的默认值编码 —— 表现为「改它的取值帧内容不变，
          必须把报文组停发再启动才生效」；
        - 已移除的信号则继续按上次快照里的旧值发出。

        frame_ids 为本次受影响的报文 ID 集合；只处理正在发送的组，未发送的组
        由 _start_group 在启动时重新读取 grp["keys"]，无需在此同步。
        """
        if self._worker is None:
            return
        targets = [
            fid for fid in frame_ids
            if (self._groups.get(fid) or {}).get("sending")
        ]
        if not targets:
            return
        # 新行的取值需先进快照，否则即便 keys 已包含它也只能按默认值编码
        self._sync_values_to_worker()
        for fid in targets:
            grp = self._groups[fid]
            self._worker.set_group(fid, grp["keys"], grp["cycle"], True)

    @staticmethod
    def _signal_range(sig) -> tuple[int, int]:
        """返回该信号原始值的可表示范围 [lo, hi]（实现见模块级同名函数）。"""
        return _signal_range(sig)

    def _send_frame(self, frame_id: int, keys: list):
        """同步发送一帧（同一 CAN ID 的信号聚合）。

        注意：周期性模拟上报【不】走这里——由 _SimSendWorker 线程驱动，避免
        主线程事件循环被窗口拖动 / 切换阻塞时中断上报。本方法保留「同步发送
        一次」的能力，供单元测试与手动触发使用。

        关键修复（修复「点 A 却报 B 发送失败」的元凶）：
        cantools 的 msg.encode() 要求提供报文中【全部】信号，否则对缺失的
        信号直接抛 KeyError（异常文本恰好是被缺失的信号名）。本工具常只模拟
        上报一帧中的部分信号，因此必须先以各信号的可表示范围安全默认值填满
        整帧，再用已选信号的原始值覆盖，最后才编码发送。

        范围安全（修复 #5「can't convert negative int to unsigned」）：
        - 默认填充值钳制进该信号 [lo, hi]，避免无符号信号被负 offset 默认填满；
        - 已选信号原始值若超出 [lo, hi]（如无符号信号取到负值），在此给出友好
          报错并钳制，保证整帧仍能编码发送、不再把异常抛给 cantools 崩溃。
        """
        if self._dbc is None or self._bus is None:
            return
        try:
            msg = self._dbc.get_message_by_frame_id(frame_id)
        except Exception:  # noqa: BLE001
            return
        # 1) 解析已选信号的原始值（越界/负值做友好报错并钳制，保证整帧可编码）
        values = {}
        for key in keys:
            ok, raw, err = self._resolve_raw(key)
            detail = self._row_data[key]["detail_item"]
            status = self._row_data[key]["status_item"]
            sig_name = key[1]
            if not ok:
                detail.setText(COL_DETAIL, err)
                detail.setForeground(COL_DETAIL, QColor("#FF4444"))
                status.setText(COL_STATUS, "错误")
                status.setForeground(COL_STATUS, QColor("#FF4444"))
                continue
            try:
                sig = msg.get_signal_by_name(sig_name)
                lo, hi = self._signal_range(sig)
            except Exception:  # noqa: BLE001
                lo, hi = 0, 2 ** 64 - 1
            if not (lo <= raw <= hi):
                detail.setText(COL_DETAIL, f"值 {raw} 超出可表示范围[{lo},{hi}]")
                detail.setForeground(COL_DETAIL, QColor("#FF4444"))
                status.setText(COL_STATUS, "错误")
                status.setForeground(COL_STATUS, QColor("#FF4444"))
                raw = max(lo, min(raw, hi))
            else:
                detail.setText(COL_DETAIL, "")
                detail.setForeground(COL_DETAIL, QColor("#000000"))
            values[key] = raw
        # 2) 编码（安全默认值填满整帧 + values 覆盖）并发送
        try:
            data, _raw = _encode_sim_frame(self._dbc, frame_id, values)
            frame = can.Message(
                arbitration_id=frame_id,
                data=data,
                is_extended_id=frame_id > 0x7FF,
                is_fd=len(data) > 8,
            )
            self._bus.send(frame)
            # 把本进程发出的帧主动 fan-out 给所有监听者（监控页/报文页）。
            # 硬件（如 PCAN）默认不回环自身发出的帧，收帧线程收不到，故在此
            # 发送侧主动投递，保证自己模拟的信号也能在监控/报文页实时显示。
            if self._manager is not None:
                self._manager.dispatch(frame)
            self._on_frame_sent(frame_id, " ".join(f"{b:02X}" for b in data))
        except Exception as e:  # noqa: BLE001
            self._status_label.setText(f"发送失败: {e}")
            # 把错误精确定位到具体信号行，避免误导用户
            self._mark_encode_error(
                str(e), keys, msg, {k[1]: v for k, v in values.items()}
            )

    def _mark_encode_error(self, err_msg: str, keys: list,
                           msg=None, raw_signals: dict | None = None):
        """从编码异常中定位失败信号，把对应行标红并补充详情。

        定位策略：
        1) 异常文本中若含信号名（如 "Signal 'ADU_XXX' ..." 或 KeyError 的
           "'ADU_XXX'"），按名匹配已选信号；
        2) 若异常未带信号名（如 "Unsigned integer value 2 out of range."），
           则按「原始值是否超出信号位宽可表示范围」反推真正非法的信号；
        3) 都找不到时，保守地把所有已选行标红。
        """
        names = re.findall(r"['\"]([^'\"]+)['\"]", err_msg)
        target = set()
        for n in names:
            for key in keys:
                if key[1] == n:
                    target.add(key)
        if not target and msg is not None and raw_signals is not None:
            for key in keys:
                sig_name = key[1]
                try:
                    sig = msg.get_signal_by_name(sig_name)
                except Exception:  # noqa: BLE001
                    continue
                raw = raw_signals.get(sig_name)
                if raw is None:
                    continue
                length = sig.length
                if getattr(sig, "is_signed", False):
                    lo, hi = -(2 ** (length - 1)), 2 ** (length - 1) - 1
                else:
                    lo, hi = 0, 2 ** length - 1
                if not (lo <= raw <= hi):
                    target.add(key)
        if not target:
            target = set(keys)
        for key in target:
            rd = self._row_data.get(key)
            if rd is not None:
                rd["status_item"].setText(COL_STATUS, "错误")
                rd["status_item"].setForeground(COL_STATUS, QColor("#FF4444"))
                if not rd["detail_item"].text(COL_DETAIL):
                    rd["detail_item"].setText(COL_DETAIL, err_msg[:120])

    def _tick_group(self, frame_id: int):
        if self._bus is None:
            return
        grp = self._groups.get(frame_id)
        if grp is None or not grp["sending"]:
            return
        self._send_frame(frame_id, grp["keys"])

    def _advance_ramp(self, keys: list):
        """手动模拟模式下，对手动原始值做 +1 递增（循环到 0）。

        枚举下拉模式下递增无意义（离散枚举），直接跳过。
        """
        for key in keys:
            rd = self._row_data.get(key)
            if rd is None:
                continue
            if not rd["ramp_chk"].isEnabled() or not rd["ramp_chk"].isChecked():
                continue
            if rd["value_combo"].currentData() != "__manual__":
                continue
            raw_text = rd["manual_edit"].text().strip()
            try:
                cur = int(raw_text, 16) if raw_text.lower().startswith("0x") else int(raw_text)
            except ValueError:
                continue
            nxt = cur + 1
            if nxt > 0xFFFF:
                nxt = 0
            rd["manual_edit"].setText(str(nxt))

    # ────────────────────── 开始 / 停止（全部）──────────────────────

    def _is_sending_key(self, key) -> bool:
        """该信号当前是否正在被模拟上报（其所属报文组正在发送）。"""
        rd = self._row_data.get(key)
        if rd is None:
            return False
        grp = self._groups.get(rd["frame_id"])
        return grp is not None and grp["sending"]

    def _on_start_stop(self):
        # 全局发送中，或任一报文组（含原始报文组）正在发送，都视为「正在模拟」
        sending_any = self._sending or self._any_sending()
        if sending_any:
            self._stop_all()
        else:
            self._start_all()

    def _refresh_send_button(self):
        """按实际发送状态刷新顶部「开始/停止模拟上报」按钮（Task #2）。

        状态完全由「是否有报文组正在发送」推导，避免 _sending 与实际发送
        状态脱节——旧实现在某些路径下会让按钮显示「停止」但实际并未发送。

        注意：本方法不负责清空 self._bus。self._bus 指向「连接状态」页注入的
        共享总线（由管理器统一持有），空闲时保留引用无害，下次开始时会由
        _ensure_bus 重新取用；若在此清空，会误伤「添加信号（尚未发送）」等
        仅刷新按钮的调用路径（见回归测试 test_signal_sim_group）。
        """
        sending_any = self._any_sending()
        self._sending = sending_any
        self._start_btn.setText("停止模拟上报" if sending_any else "开始模拟上报")

    def _start_all(self):
        # 原始报文组不依赖 DBC：只有存在按 DBC 分组的信号报文组时才强制要求 DBC
        if self._groups and (not self._dbc_path or self._dbc is None):
            QMessageBox.warning(self, "提示", "请先加载 DBC 文件")
            return
        if not self._sel_signals and not self._raw_groups:
            QMessageBox.warning(
                self, "提示",
                "请先通过「信号分组」窗添加要上报的信号，或新建原始报文",
            )
            return
        if not self._ensure_bus():
            return

        # 新会话：清空发送日志与计数
        self._log_list.setRowCount(0)
        self._log_rows.clear()
        self._log_counts.clear()

        for fid in list(self._groups.keys()):
            self._start_group(fid)
        for fid in list(self._raw_groups.keys()):
            self._start_raw_group(fid)
        self._refresh_send_button()
        self._status_label.setText(self._sending_summary())

    def _stop_all(self):
        for fid in list(self._groups.keys()):
            self._stop_group(fid)
        for fid in list(self._raw_groups.keys()):
            self._stop_raw_group(fid)
        self._stop_worker()
        self._refresh_send_button()
        self._status_label.setText("已停止")

    # ────────────────────── 报文组 发送/停止 ──────────────────────

    def _toggle_group(self, frame_id: int):
        """报文组「发送/停止」按钮：仅控制该报文组（整帧聚合发送组内信号）。"""
        grp = self._groups.get(frame_id)
        if grp is None:
            return
        if grp["sending"]:
            self._stop_group(frame_id)
        else:
            self._start_group(frame_id)

    def _start_group(self, frame_id: int):
        """启动单个报文组的周期发送：组内所有信号填入同一帧一次性编码发送。

        周期触发由独立线程 _SimSendWorker 承担（不依赖主线程事件循环），因此
        拖动窗口 / 切换窗口期间不会中断上报。
        """
        if not self._ensure_bus():
            return
        grp = self._groups.get(frame_id)
        if grp is None or grp["sending"]:
            return
        worker = self._ensure_worker()
        grp["sending"] = True
        # 启动前刷新值快照（并标红取值有误的行），保证发送线程拿到最新取值
        self._sync_values_to_worker(mark_errors=True)
        worker.set_group(frame_id, grp["keys"], grp["cycle"], True)
        grp["status_item"].setText(COL_STATUS, "发送中")
        grp["status_item"].setForeground(COL_STATUS, QColor("#44CC44"))
        grp["send_btn"].setText("停止")
        for k in grp["keys"]:
            rd = self._row_data.get(k)
            if rd is not None:
                rd["status_item"].setText(COL_STATUS, "发送中")
                rd["status_item"].setForeground(COL_STATUS, QColor("#44CC44"))
        # 同步全局按钮状态：只要任一报文组在发送，顶部即显示「停止模拟上报」
        self._refresh_send_button()
        self._status_label.setText(self._sending_summary())

    def _stop_group(self, frame_id: int):
        """停止单个报文组的周期发送（释放本地总线引用由全局 _stop_all 负责）。"""
        grp = self._groups.get(frame_id)
        if grp is None:
            return
        grp["sending"] = False
        if self._worker is not None:
            self._worker.set_group_enabled(frame_id, False)
        grp["status_item"].setText(COL_STATUS, "停止")
        grp["status_item"].setForeground(COL_STATUS, QColor("#888888"))
        grp["send_btn"].setText("发送")
        for k in grp["keys"]:
            rd = self._row_data.get(k)
            if rd is not None:
                rd["status_item"].setText(COL_STATUS, "停止")
                rd["status_item"].setForeground(COL_STATUS, QColor("#888888"))
        # 若没有任何报文组在发送，复位全局按钮状态（_refresh_send_button 会在
        # 「无发送」时释放本地总线引用并复位按钮文案）
        self._refresh_send_button()
        if not self._any_sending():
            # 所有组（含原始报文组）都已停止：顺带停掉发送线程——既避免线程
            # 无任务空转，也避免进程退出时 QThread 仍在运行被销毁而崩溃。
            self._stop_worker()
            self._status_label.setText("已停止")

    # ────────────────────── 说明 ──────────────────────
    # 信号行的「移除」按钮见 _remove_one_signal；报文组行的「发送/停止」
    # 按钮见 _toggle_group / _start_group / _stop_group。同一报文 ID 的
    # 信号始终聚合在同一帧发送，不再提供单信号独立发送（那会导致同帧其它
    # 信号被默认值覆盖、取值来回切换）。

    # ────────────────────── 回调 ──────────────────────

    def _on_status(self, text: str):
        self._status_label.setText(text)

    def _on_error(self, text: str):
        QMessageBox.critical(self, "模拟上报错误", text)
        self._stop_all()

    def _on_send_error(self, frame_id: int, err_msg: str):
        """发送线程编码 / 发送失败回调（经信号切回主线程执行）。

        仅标注该报文组的信号行，不弹窗、不中断上报——避免总线瞬时异常把整轮
        模拟打断；错误详情通过状态栏与行内标红呈现。
        """
        # 原始报文组：没有信号行可标，直接把组状态置为「错误」
        if frame_id not in self._groups and frame_id in self._raw_groups:
            self._set_raw_status(frame_id, "错误", "#FF4444")
            grp_item = self._raw_groups[frame_id]["item"]
            grp_item.setToolTip(COL_STATUS, err_msg)
            self._status_label.setText(f"发送失败: {err_msg}")
            return
        grp = self._groups.get(frame_id)
        keys = list(grp["keys"]) if grp is not None else []
        msg = None
        if self._dbc is not None:
            try:
                msg = self._dbc.get_message_by_frame_id(frame_id)
            except Exception:  # noqa: BLE001
                msg = None
        # _last_values 形如 {(msg_name, sig_name): raw}，转成 {sig_name: raw}
        raw_map = {k[1]: v for k, v in self._last_values.items()}
        self._mark_encode_error(err_msg, keys, msg, raw_map)
        self._status_label.setText(f"发送失败: {err_msg}")

    def _on_frame_sent(self, frame_id: int, data_hex: str):
        """记录一次成功发送。同一报文（frame_id）在日志中只占一行：
        命中则刷新 Data 并将「发送计数」+1，便于观察周期外发情况。"""
        row = self._log_rows.get(frame_id)
        if row is not None and 0 <= row < self._log_list.rowCount():
            self._log_list.setItem(row, 1, QTableWidgetItem(data_hex))
            cnt = self._log_counts.get(frame_id, 0) + 1
            self._log_counts[frame_id] = cnt
            self._log_list.setItem(row, 2, QTableWidgetItem(str(cnt)))
        else:
            row = self._log_list.rowCount()
            self._log_list.insertRow(row)
            self._log_list.setItem(row, 0, QTableWidgetItem(f"0x{frame_id:03X}"))
            self._log_list.setItem(row, 1, QTableWidgetItem(data_hex))
            self._log_list.setItem(row, 2, QTableWidgetItem("1"))
            self._log_rows[frame_id] = row
            self._log_counts[frame_id] = 1

    def closeEvent(self, event):
        self._stop_all()
        super().closeEvent(event)

    def stop(self):
        """供主窗口在退出时强制停止后台模拟上报线程"""
        self._stop_all()
