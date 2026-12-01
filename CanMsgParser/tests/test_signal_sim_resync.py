# tests/test_signal_sim_resync.py
"""回归：模拟上报页 —— 报文组发送中增删组内信号，发送线程的组定义必须同步。

复现场景（用户报障）：A、B 同属 0x3CC。A 已在模拟发送中，此时再添加 B，
B 出现在同一报文组并显示「发送中」，但修改 B 的取值实际发不出去 —— 必须把
报文组停发再启动，改 B 的取值才生效。

根因：UI 侧的 grp["keys"] 与发送线程 _SimSendWorker._groups[fid]["keys"] 是
两份独立数据。_add_table_rows 只更新前者，发送线程仍按旧 keys 过滤值快照，
B 的取值被过滤掉，编码时落回 _encode_sim_frame 的默认值 0。

本测试直接检查发送线程侧的 keys / values，并用它们编码一帧，断言 B 的取值
真的出现在帧里 —— 这正是修复前会失败的地方。
"""
import os
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PyQt6.QtWidgets import QApplication

APP = QApplication.instance() or QApplication([])

from widgets.signal_sim_widget import (
    SignalSimWidget, _encode_sim_frame, COL_STATUS,
)
from core.can_data import MessageDef, SignalDef
from core.can_utils import load_dbc

# 0x3CC = 972（A/B 同组）、0x3CD = 973（C，用于验证别的组不被误开启）
SIM_DBC = """VERSION ""

NS_ :

BS_:

BU_:

BO_ 972 Msg3CC: 8 Vector__XXX
 SG_ A : 0|8@1+ (1,0) [0|255] "" Vector__XXX
 SG_ B : 8|8@1+ (1,0) [0|255] "" Vector__XXX

BO_ 973 Msg3CD: 8 Vector__XXX
 SG_ C : 0|8@1+ (1,0) [0|255] "" Vector__XXX
"""

KEY_A = ("Msg3CC", "A")
KEY_B = ("Msg3CC", "B")
KEY_C = ("Msg3CD", "C")


def make_sim_dbc():
    fd, path = tempfile.mkstemp(suffix=".dbc")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(SIM_DBC)
    return path


def _build_message_defs(db):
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


def _setup():
    """建一个不连硬件的模拟上报页（_ensure_bus 直接返回 True）。"""
    dbc_path = make_sim_dbc()
    db, err = load_dbc(dbc_path)
    assert db is not None, f"DBC 加载失败: {err}"
    w = SignalSimWidget()
    w.set_messages(_build_message_defs(db))
    w.set_dbc_path(dbc_path)
    w._bus = object()
    w._ensure_bus = lambda: True
    return w, db, dbc_path


def _worker_keys(w, frame_id):
    with w._worker._lock:
        return list(w._worker._groups[frame_id]["keys"])


def _worker_values(w):
    with w._worker._lock:
        return dict(w._worker._values)


def _set_manual(w, key, text):
    """把该行切到「手动模拟」并填入原始值，然后刷新发送线程快照。"""
    rd = w._row_data[key]
    idx = rd["value_combo"].findData("__manual__")
    if idx >= 0:
        rd["value_combo"].setCurrentIndex(idx)
    rd["manual_edit"].setText(text)
    w._sync_values_to_worker()


def test_add_signal_while_sending_takes_effect():
    print("[1] 发送中追加同组信号，其取值应真正进入发送帧...")
    w, db, dbc_path = _setup()
    try:
        w.add_selected_signals([KEY_A])
        APP.processEvents()
        w._start_group(0x3CC)
        assert w._worker is not None, "启动发送后应创建发送线程"
        _set_manual(w, KEY_A, "17")
        assert _worker_keys(w, 0x3CC) == [KEY_A], \
            f"启动时组内仅有 A, got={_worker_keys(w, 0x3CC)}"

        # 发送进行中追加同 ID 的 B
        w.add_selected_signals([KEY_B])
        APP.processEvents()

        keys = _worker_keys(w, 0x3CC)
        assert KEY_B in keys, (
            "发送中新增的同组信号必须同步到发送线程的 keys，"
            f"否则其取值会被过滤掉；实际 keys={keys}"
        )
        with w._worker._lock:
            assert w._worker._groups[0x3CC]["enabled"] is True, \
                "同步 keys 不应改变组的启停状态"

        # 改 B 的取值，用发送线程侧的 keys/values 编码一帧
        _set_manual(w, KEY_B, "90")
        values = _worker_values(w)
        frame_values = {k: values[k] for k in keys if k in values}
        data, _raw = _encode_sim_frame(db, 0x3CC, frame_values)
        assert data[0] == 17, f"A 的取值应为 17, got={data[0]}"
        assert data[1] == 90, (
            f"B 的取值应为 90（修复前会被 keys 过滤、按默认值 0 编码）, got={data[1]}"
        )
        print("    OK: B 已并入发送线程的组定义，取值 90 出现在帧第 2 字节")
    finally:
        w._stop_worker()
        w.close()
        os.unlink(dbc_path)
    print("[1] 通过\n")


def test_remove_signal_while_sending_syncs_keys():
    print("[2] 发送中移除同组信号，应从发送线程的组定义中移除...")
    w, _db, dbc_path = _setup()
    try:
        w.add_selected_signals([KEY_A, KEY_B])
        APP.processEvents()
        w._start_group(0x3CC)
        assert KEY_B in _worker_keys(w, 0x3CC), "启动时组内应含 B"

        w._remove_one_signal(KEY_B)
        APP.processEvents()

        keys = _worker_keys(w, 0x3CC)
        assert KEY_B not in keys, (
            "被移除的信号必须从发送线程 keys 中移除，否则会继续按旧值发出；"
            f"实际 keys={keys}"
        )
        assert KEY_A in keys, "未移除的 A 应保留在组内"
        print("    OK: 移除后发送线程的 keys 同步剔除 B")
    finally:
        w._stop_worker()
        w.close()
        os.unlink(dbc_path)
    print("[2] 通过\n")


def test_add_signal_does_not_start_other_group():
    print("[3] 发送中追加另一报文的信号，不应把那个组也开起来...")
    w, _db, dbc_path = _setup()
    try:
        w.add_selected_signals([KEY_A])
        APP.processEvents()
        w._start_group(0x3CC)

        # 0x3CD 从未启动发送，添加它的信号不应让发送线程注册 / 启用该组
        w.add_selected_signals([KEY_C])
        APP.processEvents()

        with w._worker._lock:
            assert 0x3CD not in w._worker._groups, (
                "未启动发送的报文组不应被同步逻辑注册进发送线程"
            )
        assert w._groups[0x3CD]["sending"] is False, "0x3CD 不应进入发送态"
        print("    OK: 只同步正在发送的组，其它组不受影响")
    finally:
        w._stop_worker()
        w.close()
        os.unlink(dbc_path)
    print("[3] 通过\n")


def test_no_worker_when_not_sending():
    print("[4] 未开始发送时增删信号，不应创建发送线程...")
    w, _db, dbc_path = _setup()
    try:
        w.add_selected_signals([KEY_A])
        APP.processEvents()
        assert w._worker is None, "未开始发送时不应创建发送线程"
        w.add_selected_signals([KEY_B])
        APP.processEvents()
        rdb = w._row_data[KEY_B]
        assert rdb["status_item"].text(COL_STATUS) == "停止", \
            "未发送时新增信号状态应为『停止』"
        assert w._worker is None, "同步逻辑不应因添加信号而创建线程"
        print("    OK: 无发送线程时同步逻辑安全退出")
    finally:
        w.close()
        os.unlink(dbc_path)
    print("[4] 通过\n")


if __name__ == "__main__":
    test_add_signal_while_sending_takes_effect()
    test_remove_signal_while_sending_syncs_keys()
    test_add_signal_does_not_start_other_group()
    test_no_worker_when_not_sending()
    print("SIGNAL SIM RESYNC TESTS PASSED")
