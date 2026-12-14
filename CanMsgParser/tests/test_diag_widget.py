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
