# tests/test_diag_widget.py
"""诊断功能页的界面级回归（offscreen）。

重点验证「点运行」这条真实链路：共享总线 + 虚拟 ECU 真收发，界面上的
「结果 / 次数」列与顶部计数随之更新——而不是只把控件构造出来就算通过。

虚拟 ECU 复用 tests/test_uds_diag.py 里的实现，保证界面测试与核心测试
面对的是同一台「ECU」。
"""
import os
import sys
import time

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QMessageBox

_app = QApplication.instance() or QApplication(sys.argv)

from tests.test_uds_diag import (          # noqa: E402  复用同一台虚拟 ECU
    CHANNEL, FUNC_ID, REQ_ID, RESP_ID, SEED, VIN, _Harness,
)
import widgets.diag_widget as dw           # noqa: E402
from core.uds_diag import (                # noqa: E402
    ADDR_FUNCTIONAL, KIND_NORMAL, KIND_SEEDKEY, DiagGroup, DiagStep,
)
from widgets.diag_strings import COLUMNS   # noqa: E402


# ══════════════ 辅助 ══════════════

def _silence_boxes(monkeypatch):
    """off screen 下模态框会挂住测试，这里改成记录调用。"""
    calls = []
    monkeypatch.setattr(QMessageBox, "warning",
                        staticmethod(lambda *a, **k: calls.append(("warning", a[2] if len(a) > 2 else a))))
    monkeypatch.setattr(QMessageBox, "information",
                        staticmethod(lambda *a, **k: calls.append(("info", a[2] if len(a) > 2 else a))))
    monkeypatch.setattr(QMessageBox, "question",
                        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes))
    return calls


def _make_widget(monkeypatch, tmp_path):
    monkeypatch.setattr(dw, "CONFIG_PATH", str(tmp_path / "diag.json"))
    w = dw.DiagWidget()
    w.resize(1400, 800)
    return w


def _wait_worker(w, timeout_ms=15000):
    t = 0
    while t < timeout_ms:
        if w._worker is not None and not w._worker.isRunning():
            # 进程退出后，run_finished 还是排队信号，要让事件循环跑一轮派发掉，
            # 否则「结束：通过 N 步」这行日志与按钮状态都还没更新。
            QTest.qWait(120)
            return True
        QTest.qWait(50)
        t += 50
    return False


def _set_steps(w, steps):
    g = w._current_group()
    for s in steps:
        if not s.uid:
            s.__post_init__()
    g.steps = steps
    w._refresh_groups()


# ══════════════ 用例 ══════════════

def test_columns_and_default_content(monkeypatch, tmp_path):
    _silence_boxes(monkeypatch)
    w = _make_widget(monkeypatch, tmp_path)
    try:
        assert w._table.columnCount() == len(COLUMNS)
        headers = [w._table.horizontalHeaderItem(i).text() for i in range(w._table.columnCount())]
        assert headers[:2] == ["使能", "类型"]
        assert "服务名称" in headers and "次数" in headers and "结果" in headers
        assert "附加数据" in headers and "备注" not in headers
        # 首次使用应有可跑的默认流程，且分组列表已选中
        assert len(w._config.groups) >= 1
        assert w._group_list.count() == len(w._config.groups)
        assert w._table.rowCount() == len(w._config.groups[0].steps)
        assert w._count_label.text().startswith("实际运行次数：0")
    finally:
        w.deleteLater()


def test_run_marks_rows_and_counts(monkeypatch, tmp_path):
    _silence_boxes(monkeypatch)
    h = _Harness()
    w = _make_widget(monkeypatch, tmp_path)
    try:
        w.set_connection_manager(h.mgr)
        w.set_connection("virtual", CHANNEL, 500000)
        _set_steps(w, [
            DiagStep(kind=KIND_NORMAL, func_id="A", name="扩展会话", sid=0x10, payload="03"),
            DiagStep(kind=KIND_NORMAL, func_id="B", name="TesterPresent", sid=0x3E,
                     payload="00", addressing=ADDR_FUNCTIONAL),
            DiagStep(kind=KIND_NORMAL, func_id="C", name="读 VIN", sid=0x22, payload="F190"),
        ])
        w._on_run()
        assert _wait_worker(w), "诊断线程未在超时内结束"

        assert w._counts["total"] == 3, w._counts
        assert w._counts["ok"] == 3, (w._counts, w._log.toPlainText())
        assert w._counts["fail"] == 0
        for row in range(3):
            assert w._table.item(row, 11).text() == "通过", w._table.item(row, 11).text()
            assert w._table.item(row, 10).text() == "1"
        assert "实际运行次数：3（成功 3 / 失败 0）" == w._count_label.text()
        assert "通过 3 步" in w._log.toPlainText()
        # 多帧应答（VIN 17 字节）必须完整拼回
        assert "收: 62 F1 90" in w._log.toPlainText()
    finally:
        w.stop()
        w.deleteLater()
        h.close()


def test_failure_shows_nrc_in_result_cell(monkeypatch, tmp_path):
    _silence_boxes(monkeypatch)
    h = _Harness()
    w = _make_widget(monkeypatch, tmp_path)
    try:
        w.set_connection_manager(h.mgr)
        w.set_connection("virtual", CHANNEL, 500000)
        _set_steps(w, [DiagStep(kind=KIND_NORMAL, func_id="X", name="读序列号",
                                sid=0x22, payload="F18C")])
        w._on_run()
        assert _wait_worker(w)
        assert w._counts["fail"] == 1
        cell = w._table.item(0, 11).text()
        assert "NRC 0x31" in cell, cell
    finally:
        w.stop(); w.deleteLater(); h.close()


def test_lock_blocks_checkbox_and_buttons(monkeypatch, tmp_path):
    _silence_boxes(monkeypatch)
    w = _make_widget(monkeypatch, tmp_path)
    try:
        step = w._current_group().steps[0]
        assert step.enabled
        w._lock_btn.setChecked(True)          # 触发 toggled -> _on_lock_toggled
        assert w._locked
        assert not w._s_add.isEnabled()
        assert not w._s_edit.isEnabled()
        assert not w._s_del.isEnabled()
        assert not w._g_add.isEnabled()
        assert not w._params_btn.isEnabled()

        # 尝试在锁定态取消勾选：必须被回滚，且数据不变
        item = w._table.item(0, 0)
        item.setCheckState(Qt.CheckState.Unchecked)
        assert item.checkState() == Qt.CheckState.Checked
        assert step.enabled

        # 解锁后可以正常改
        w._lock_btn.setChecked(False)
        item = w._table.item(0, 0)
        item.setCheckState(Qt.CheckState.Unchecked)
        assert item.checkState() == Qt.CheckState.Unchecked
        assert not step.enabled
        assert w._s_add.isEnabled()
    finally:
        w.deleteLater()


def test_move_step_reorders(monkeypatch, tmp_path):
    _silence_boxes(monkeypatch)
    w = _make_widget(monkeypatch, tmp_path)
    try:
        _set_steps(w, [
            DiagStep(kind=KIND_NORMAL, func_id="S1", name="第一步", sid=0x10, payload="03"),
            DiagStep(kind=KIND_NORMAL, func_id="S2", name="第二步", sid=0x3E, payload="00"),
        ])
        w._table.selectRow(1)
        w._move_step(-1)
        names = [s.name for s in w._current_group().steps]
        assert names == ["第二步", "第一步"], names
        # 表格也要跟着变
        assert w._table.item(0, 2).text() == "第二步"
    finally:
        w.deleteLater()


def test_apply_generated_key_to_selected_step(monkeypatch, tmp_path):
    _silence_boxes(monkeypatch)
    w = _make_widget(monkeypatch, tmp_path)
    try:
        _set_steps(w, [
            DiagStep(kind=KIND_SEEDKEY, func_id="K", name="安全访问", sid=0x27, seed_level=1),
            DiagStep(kind=KIND_NORMAL, func_id="N", name="普通", sid=0x10, payload="03"),
        ])
        w._table.selectRow(0)
        assert w._apply_key_to_selected("AABBCCDD") is True
        assert w._current_group().steps[0].static_key == "AABBCCDD"
        # 选到非种子密钥步骤时拒绝写入
        w._table.selectRow(1)
        assert w._apply_key_to_selected("11223344") is False
    finally:
        w.deleteLater()


def test_config_persists_across_instances(monkeypatch, tmp_path):
    _silence_boxes(monkeypatch)
    path = tmp_path / "diag.json"
    monkeypatch.setattr(dw, "CONFIG_PATH", str(path))
    w1 = dw.DiagWidget()
    try:
        w1._current_group().name = "改过的流程名"
        w1._current_group().steps[0].remark = "备注落盘"
        w1._loop_spin.setValue(3)
        w1.save_now()
        assert path.exists()

        w2 = dw.DiagWidget()
        try:
            assert w2._config.groups[0].name == "改过的流程名"
            assert w2._config.groups[0].steps[0].remark == "备注落盘"
        finally:
            w2.deleteLater()
    finally:
        w1.deleteLater()


def test_clear_results_resets_counts(monkeypatch, tmp_path):
    _silence_boxes(monkeypatch)
    w = _make_widget(monkeypatch, tmp_path)
    try:
        w._counts = {"total": 5, "ok": 3, "fail": 2}
        w._current_group().steps[0].run_count = 5
        w._clear_results()
        assert w._counts == {"total": 0, "ok": 0, "fail": 0}
        assert w._current_group().steps[0].run_count == 0
        assert "实际运行次数：0" in w._count_label.text()
    finally:
        w.deleteLater()


def test_stop_interrupts_long_delay(monkeypatch, tmp_path):
    """「停止」必须在步骤延迟期间就能生效，不能等 8 秒延迟走完。"""
    _silence_boxes(monkeypatch)
    h = _Harness()
    w = _make_widget(monkeypatch, tmp_path)
    try:
        w.set_connection_manager(h.mgr)
        w.set_connection("virtual", CHANNEL, 500000)
        _set_steps(w, [
            DiagStep(kind=KIND_NORMAL, func_id="A", name="第一步", sid=0x10,
                     payload="03", delay_ms=8000),
            DiagStep(kind=KIND_NORMAL, func_id="B", name="第二步", sid=0x3E, payload="00"),
        ])
        w._on_run()
        QTest.qWait(700)                 # 第一步已执行完，正卡在 8s 延迟里
        assert w._worker is not None and w._worker.isRunning()
        t0 = time.monotonic()
        w._on_stop()
        assert _wait_worker(w, 6000), "停止后线程未退出"
        elapsed = time.monotonic() - t0
        assert elapsed < 3.0, f"停止响应过慢：{elapsed:.1f}s"
        assert w._counts["total"] == 1, w._counts      # 第二步不应执行
        assert w._run_btn.isEnabled()                  # 按钮恢复
    finally:
        w.stop(); w.deleteLater(); h.close()


def test_auto_runs_all_groups_in_order(monkeypatch, tmp_path):
    """「自动诊断」按分组顺序跑完全部，而不是只跑当前分组。"""
    _silence_boxes(monkeypatch)
    h = _Harness()
    w = _make_widget(monkeypatch, tmp_path)
    try:
        w.set_connection_manager(h.mgr)
        w.set_connection("virtual", CHANNEL, 500000)
        g1 = w._current_group()
        g1.steps = [DiagStep(kind=KIND_NORMAL, func_id="G1", name="组1步骤",
                             sid=0x10, payload="03")]
        g2 = DiagGroup(name="第二组")
        g2.steps = [
            DiagStep(kind=KIND_NORMAL, func_id="G2A", name="组2第一步",
                     sid=0x3E, payload="00"),
            DiagStep(kind=KIND_NORMAL, func_id="G2B", name="组2第二步",
                     sid=0x22, payload="F190"),
        ]
        w._config.groups = [g1, g2]
        w._refresh_groups()

        w._on_auto()
        assert _wait_worker(w)
        assert w._counts["total"] == 3, w._counts
        assert w._counts["ok"] == 3, (w._counts, w._log.toPlainText())
        log = w._log.toPlainText()
        assert "流程「第二组」开始" in log
        # 每个步骤的新对象各自计数一次
        assert g1.steps[0].run_count == 1
        assert g2.steps[0].run_count == 1 and g2.steps[1].run_count == 1
    finally:
        w.stop(); w.deleteLater(); h.close()


# ══════════════ 就地编辑参数列 ══════════════

def test_inline_edit_writes_back(monkeypatch, tmp_path):
    """双击参数列就地改：请求服务 / 附加数据 / 应答服务 / 延迟 直接落到步骤。"""
    _silence_boxes(monkeypatch)
    w = _make_widget(monkeypatch, tmp_path)
    try:
        _set_steps(w, [DiagStep(kind=KIND_NORMAL, func_id="E1", name="读VIN",
                                sid=0x22, payload="F190", delay_ms=50)])
        row = 0
        c_sid, c_pay = dw._COL["请求服务(0x)"], dw._COL["附加数据"]
        c_rsid, c_delay = dw._COL["应答服务(0x)"], dw._COL["延迟(ms)"]
        for c in (c_sid, c_pay, c_rsid, c_delay):
            flags = w._table.item(row, c).flags()
            assert bool(flags & Qt.ItemFlag.ItemIsEditable), f"列 {c} 应可编辑"

        w._table.item(row, c_sid).setText("2E")
        s = w._current_group().steps[0]
        assert s.sid == 0x2E, s.sid
        # 应答服务随请求服务自动联动（sid + 0x40）
        assert w._table.item(row, c_rsid).text() == "0x6E"

        w._table.item(row, c_pay).setText("f190 00")
        assert s.payload == "F1 90 00", s.payload
        assert w._table.item(row, c_pay).text() == "F1 90 00"   # 规范化显示

        w._table.item(row, c_rsid).setText("自动")
        assert s.rsid == -1
        assert w._table.item(row, c_rsid).text() == "0x6E"

        w._table.item(row, c_delay).setText("250")
        assert s.delay_ms == 250
        assert w._table.item(row, c_delay).text() == "250"
    finally:
        w.deleteLater()


def test_inline_edit_invalid_reverts(monkeypatch, tmp_path):
    """非法输入不落地：单元格回退原值，并在日志里说明。"""
    _silence_boxes(monkeypatch)
    w = _make_widget(monkeypatch, tmp_path)
    try:
        _set_steps(w, [DiagStep(kind=KIND_NORMAL, func_id="E2", name="步骤",
                                sid=0x22, payload="F190", delay_ms=100)])
        row = 0
        s = w._current_group().steps[0]

        w._table.item(row, dw._COL["请求服务(0x)"]).setText("XYZ")
        assert s.sid == 0x22
        assert w._table.item(row, dw._COL["请求服务(0x)"]).text() == "0x22"

        w._table.item(row, dw._COL["附加数据"]).setText("22F19")   # 奇数位
        assert s.payload == "F190"
        assert w._table.item(row, dw._COL["附加数据"]).text() == "F1 90"

        w._table.item(row, dw._COL["延迟(ms)"]).setText("abc")
        assert s.delay_ms == 100
        assert w._table.item(row, dw._COL["延迟(ms)"]).text() == "100"
        assert "不合法" in w._log.toPlainText()
    finally:
        w.deleteLater()


def test_inline_edit_disabled_when_locked(monkeypatch, tmp_path):
    """锁定后参数列不再带可编辑标志，双击也不进编辑。"""
    _silence_boxes(monkeypatch)
    w = _make_widget(monkeypatch, tmp_path)
    try:
        _set_steps(w, [DiagStep(kind=KIND_NORMAL, func_id="E3", name="步骤",
                                sid=0x22, payload="F190")])
        c_pay = dw._COL["附加数据"]
        assert bool(w._table.item(0, c_pay).flags() & Qt.ItemFlag.ItemIsEditable)
        w._lock_btn.setChecked(True)
        assert not bool(w._table.item(0, c_pay).flags() & Qt.ItemFlag.ItemIsEditable)
        w._on_cell_double_clicked(0, c_pay)      # 锁定态：只提示，不弹对话框
        assert "已锁定" in w._log.toPlainText()
        w._lock_btn.setChecked(False)
        assert bool(w._table.item(0, c_pay).flags() & Qt.ItemFlag.ItemIsEditable)
    finally:
        w.deleteLater()


def test_seedkey_rows_only_edit_delay(monkeypatch, tmp_path):
    """种子密钥步骤的 27 请求由级别生成：只有延迟列可改。"""
    _silence_boxes(monkeypatch)
    w = _make_widget(monkeypatch, tmp_path)
    try:
        _set_steps(w, [DiagStep(kind=KIND_SEEDKEY, func_id="K1", name="解锁",
                                sid=0x27, seed_level=1)])
        for col, name in ((dw._COL["附加数据"], "附加数据"),
                          (dw._COL["请求服务(0x)"], "请求服务(0x)")):
            assert not bool(w._table.item(0, col).flags()
                            & Qt.ItemFlag.ItemIsEditable), name
        assert bool(w._table.item(0, dw._COL["延迟(ms)"]).flags()
                    & Qt.ItemFlag.ItemIsEditable)
    finally:
        w.deleteLater()


# ══════════════ 切换后保留上次结果 ══════════════

def test_results_survive_group_switch(monkeypatch, tmp_path):
    """跑完一轮后切分组再切回来，次数与结果列不能被清空。"""
    _silence_boxes(monkeypatch)
    h = _Harness()
    w = _make_widget(monkeypatch, tmp_path)
    try:
        w.set_connection_manager(h.mgr)
        w.set_connection("virtual", CHANNEL, 500000)
        g1 = w._current_group()
        g1.steps = [DiagStep(kind=KIND_NORMAL, func_id="R1", name="扩展会话",
                             sid=0x10, payload="03")]
        w._refresh_groups()
        w._on_run()
        assert _wait_worker(w)
        assert w._table.item(0, 11).text() == "通过"

        g2 = DiagGroup(name="第二组")
        g2.steps = [DiagStep(kind=KIND_NORMAL, func_id="R2", name="TP",
                             sid=0x3E, payload="00")]
        w._config.groups = [g1, g2]
        w._refresh_groups()
        w._group_list.setCurrentRow(1)      # 切到第二组（未运行过）
        assert w._table.item(0, 11).text() == ""
        w._group_list.setCurrentRow(0)      # 切回第一组：结果还在
        assert w._table.item(0, 11).text() == "通过"
        assert w._table.item(0, 10).text() == "1"
        assert "实际运行次数：1（成功 1 / 失败 0）" == w._count_label.text()

        # 只有「清空结果」才真的清掉
        w._clear_results()
        assert w._table.item(0, 11).text() == ""
        assert w._table.item(0, 10).text() == "0"
    finally:
        w.stop(); w.deleteLater(); h.close()


def test_new_run_clears_previous_failure_of_same_group(monkeypatch, tmp_path):
    """重新运行时本轮分组的结果先清空，避免上一轮的失败标记留在行上。"""
    _silence_boxes(monkeypatch)
    h = _Harness()
    w = _make_widget(monkeypatch, tmp_path)
    try:
        w.set_connection_manager(h.mgr)
        w.set_connection("virtual", CHANNEL, 500000)
        _set_steps(w, [DiagStep(kind=KIND_NORMAL, func_id="F1", name="读序列号",
                                sid=0x22, payload="F18C")])
        w._on_run()
        assert _wait_worker(w)
        assert "NRC 0x31" in w._table.item(0, 11).text()

        w._current_group().steps[0].payload = "F190"    # 改成能成功的
        w._on_run()
        assert _wait_worker(w)
        assert w._table.item(0, 11).text() == "通过", w._table.item(0, 11).text()
    finally:
        w.stop(); w.deleteLater(); h.close()


# ══════════════ 密钥算法库可配置 ══════════════

def test_keygen_dialog_can_switch_dll(monkeypatch, tmp_path):
    """生成器里看得到当前算法库，切换后写进配置并记日志。"""
    _silence_boxes(monkeypatch)
    w = _make_widget(monkeypatch, tmp_path)
    try:
        dlg = dw._KeyGenDialog(w, on_use=None, dll=w._config.keygen_dll,
                               on_dll=w._set_keygen_dll)
        assert dlg._dll_edit.text().lower().endswith(".dll")
        dlg._apply_dll(r"D:\VendorB\OtherKeyGen.dll")
        assert dlg._dll_edit.text() == r"D:\VendorB\OtherKeyGen.dll"
        assert w._config.keygen_dll == r"D:\VendorB\OtherKeyGen.dll"
        assert "算法库" in w._log.toPlainText()
        dlg._apply_dll("")                     # 恢复默认
        assert w._config.keygen_dll == ""
        assert dlg._dll_edit.text().lower().endswith(".dll")
        dlg.deleteLater()
    finally:
        w.deleteLater()


def test_run_worker_receives_keygen_dll(monkeypatch, tmp_path):
    """运行线程拿到页面配置的算法库（而不是永远用内置默认）。"""
    _silence_boxes(monkeypatch)
    h = _Harness()
    w = _make_widget(monkeypatch, tmp_path)
    try:
        w.set_connection_manager(h.mgr)
        w.set_connection("virtual", CHANNEL, 500000)
        w._config.keygen_dll = r"D:\VendorB\OtherKeyGen.dll"
        _set_steps(w, [DiagStep(kind=KIND_NORMAL, func_id="K1", name="会话",
                                sid=0x10, payload="03")])
        w._on_run()
        assert w._worker is not None
        assert str(w._worker._keygen_dll) == r"D:\VendorB\OtherKeyGen.dll"
        assert _wait_worker(w)
    finally:
        w.stop(); w.deleteLater(); h.close()
