# -*- coding: utf-8 -*-
"""端到端验证：virtual 通道真实收发，确认发送中追加的信号取值真的进帧。

用法：python tools/verify_sim_resync.py（退出码 0 即通过）

覆盖的报障：A、B 同属一帧，A 发送中追加 B，改 B 的取值不发出去，
必须停发再启动才生效。此脚本不依赖硬件，可随时回归。

不连硬件：用 python-can virtual 接口，一个 bus 发送、另一个 bus 接收。
"""
import os
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PyQt6.QtWidgets import QApplication

APP = QApplication.instance() or QApplication([])

import can  # noqa: E402

from widgets.signal_sim_widget import SignalSimWidget  # noqa: E402
from core.can_data import MessageDef, SignalDef  # noqa: E402
from core.can_utils import load_dbc  # noqa: E402

SIM_DBC = """VERSION ""

NS_ :

BS_:

BU_:

BO_ 972 Msg3CC: 8 Vector__XXX
 SG_ A : 0|8@1+ (1,0) [0|255] "" Vector__XXX
 SG_ B : 8|8@1+ (1,0) [0|255] "" Vector__XXX
"""

CH = "vresync"


class FakeMgr:
    """最小 manager：只提供 get_bus / dispatch，其它方法一律 no-op。"""

    def __init__(self, bus):
        self._bus = bus

    def get_bus(self):
        return self._bus

    def dispatch(self, frame):
        pass

    def __getattr__(self, name):
        return lambda *a, **k: None


def build_defs(db):
    msgs = []
    for m in db.messages:
        sigs = [SignalDef(
            name=s.name, start_bit=s.start, length=s.length,
            byte_order="intel" if s.byte_order == "little_endian" else "motorola",
            scale=s.scale, offset=s.offset, unit=s.unit or "",
            min_val=s.minimum if s.minimum is not None else 0.0,
            max_val=s.maximum if s.maximum is not None else 100.0,
            choices=dict(s.choices) if s.choices else {},
        ) for s in m.signals]
        msgs.append(MessageDef(
            frame_id=m.frame_id, name=m.name, dlc=m.length, is_fd=False, signals=sigs))
    return msgs


def drain(rx, count, timeout=2.0):
    """收若干帧，返回 [(id, bytes), ...]。"""
    out = []
    while len(out) < count:
        m = rx.recv(timeout=timeout)
        if m is None:
            break
        out.append((m.arbitration_id, bytes(m.data)))
    return out


def main():
    fd, dbc_path = tempfile.mkstemp(suffix=".dbc")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(SIM_DBC)

    db, err = load_dbc(dbc_path)
    if db is None:
        print("DBC 加载失败:", err)
        return 1

    bus_tx = can.Bus(interface="virtual", channel=CH)
    bus_rx = can.Bus(interface="virtual", channel=CH)

    w = SignalSimWidget()
    w.set_messages(build_defs(db))
    w.set_dbc_path(dbc_path)
    w._manager = FakeMgr(bus_tx)
    w._ensure_bus = lambda: True

    rc = 0
    try:
        # 1) 先添加 A 并开始发送，A=0x11
        w.add_selected_signals([("Msg3CC", "A")])
        APP.processEvents()
        rd_a = w._row_data[("Msg3CC", "A")]
        rd_a["manual_edit"].setText("17")
        w._sync_values_to_worker()
        w._start_group(0x3CC)

        frames = drain(bus_rx, 3)
        print("阶段1 收到帧:", [(hex(i), d.hex(' ')) for i, d in frames])
        if not frames:
            print("!! 未收到任何帧，发送链路未启动")
            return 1
        if any(d[0] != 17 for _i, d in frames):
            print("!! A 的取值 17 未出现在帧第 1 字节")
            rc = 1

        # 2) 发送中追加同组的 B，把 B 设为 0x5A(90)
        w.add_selected_signals([("Msg3CC", "B")])
        APP.processEvents()
        rd_b = w._row_data[("Msg3CC", "B")]
        rd_b["manual_edit"].setText("90")
        w._sync_values_to_worker()

        # 丢弃切换前的残留帧，只看切换后的
        drain(bus_rx, 60, timeout=0.05)
        frames2 = drain(bus_rx, 3)
        print("阶段2 收到帧:", [(hex(i), d.hex(' ')) for i, d in frames2])
        if not frames2:
            print("!! 追加信号后没有帧")
            rc = 1
        else:
            ok = all(d[0] == 17 and d[1] == 90 for _i, d in frames2)
            print("阶段2 判定:", "PASS" if ok else "FAIL",
                  "（期望 A=17, B=90）")
            if not ok:
                rc = 1

        # 3) 再改 B 为 7，确认运行中改值立刻生效（无需停发重发）
        rd_b["manual_edit"].setText("7")
        w._sync_values_to_worker()
        drain(bus_rx, 60, timeout=0.05)
        frames3 = drain(bus_rx, 3)
        print("阶段3 收到帧:", [(hex(i), d.hex(' ')) for i, d in frames3])
        ok3 = bool(frames3) and all(d[1] == 7 for _i, d in frames3)
        print("阶段3 判定:", "PASS" if ok3 else "FAIL", "（期望 B=7）")
        if not ok3:
            rc = 1

    finally:
        w._stop_all()
        w._stop_worker()
        w.close()
        bus_tx.shutdown()
        bus_rx.shutdown()
        os.unlink(dbc_path)

    print()
    print("端到端结果:", "PASS" if rc == 0 else "FAIL")
    return rc


if __name__ == "__main__":
    sys.exit(main())
