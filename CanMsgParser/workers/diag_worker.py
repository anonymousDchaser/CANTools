# workers/diag_worker.py
"""诊断流程执行线程。

为什么放在 QThread：一轮 UDS 流程可能包含几十个步骤，每步都要等 ECU 应答
（P2 超时默认 1s，加上步骤延迟），全程同步执行会把界面冻死。这里把整个
「按分组顺序执行步骤」的过程放到后台线程，通过信号把每步结果送回主线程。

线程安全约定
------------
- 主线程传入的 ``groups`` 是**快照**（调用方负责深拷贝），运行期间不再访问
  任何 Qt 控件，因此用户边跑边改表格不会影响本轮执行；
- 共享总线由 ``CanConnectionManager`` 持有，本线程只通过它收发；
- 停止采用 ``threading.Event``，在步骤之间与延迟期间都能及时响应。
"""
import threading
import time

from PyQt6.QtCore import QThread, pyqtSignal

from core.keygen_bridge import get_service
from core.uds_diag import DiagSession, StepResult


class DiagRunWorker(QThread):
    """按顺序执行一个或多个流程分组。"""

    step_started = pyqtSignal(str, str)        # (step_uid, 名称)
    step_finished = pyqtSignal(str, object)    # (step_uid, StepResult)
    log = pyqtSignal(str)
    progress = pyqtSignal(int, int)            # (已完成步数, 总步数)
    run_finished = pyqtSignal(int, int)        # (成功步数, 失败步数)

    def __init__(self, manager, params, groups, parent=None,
                 loops: int = 1, stop_on_fail: bool = False,
                 with_keygen: bool = True, keygen_dll: str = ""):
        super().__init__(parent)
        self._mgr = manager
        self._params = params
        self._groups = list(groups)
        self._loops = max(1, int(loops))
        self._stop_on_fail = bool(stop_on_fail)
        self._with_keygen = bool(with_keygen)
        # 不同厂家的种子密钥算法库不同：空 = 内置默认路径
        self._keygen_dll = (keygen_dll or "").strip() or None
        self._stop = threading.Event()

    # ── 控制 ──

    def request_stop(self):
        self._stop.set()

    def _stopping(self) -> bool:
        return self._stop.is_set()

    def _sleep_interruptible(self, ms: int):
        """可被停止打断的等待（步骤延迟）。"""
        end = time.monotonic() + max(0, ms) / 1000.0
        while not self._stopping():
            left = end - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(left, 0.05))

    # ── 主体 ──

    def run(self):
        ok_total = 0
        fail_total = 0
        total_steps = sum(1 for g in self._groups for s in g.steps if s.enabled)
        total_steps *= self._loops
        done = 0
        self.progress.emit(0, total_steps)

        keygen = None
        if self._with_keygen:
            try:
                keygen = get_service(self._keygen_dll)
                avail, why = keygen.available()
                if not avail:
                    self.log.emit(f"[提示] 密钥生成器不可用：{why}")
                    keygen = None
            except Exception as e:  # noqa: BLE001
                self.log.emit(f"[提示] 密钥生成器初始化失败：{e}")
                keygen = None

        try:
            with DiagSession(self._mgr, self._params, log=self.log.emit) as sess:
                for loop_i in range(self._loops):
                    if self._stopping():
                        break
                    if self._loops > 1:
                        self.log.emit(f"—— 第 {loop_i + 1}/{self._loops} 轮 ——")
                    for group in self._groups:
                        if self._stopping():
                            break
                        self.log.emit(
                            f"=== 流程「{group.name}」开始（{len(group.steps)} 步）===")
                        for step in group.steps:
                            if self._stopping():
                                break
                            if not step.enabled:
                                self.log.emit(f"  跳过（未使能）：{step.name or step.func_id}")
                                continue
                            self.step_started.emit(step.uid, step.name or step.func_id)
                            res = sess.execute(step, keygen=keygen, stop=self._stop)
                            done += 1
                            self.progress.emit(done, total_steps)
                            if res.ok:
                                ok_total += 1
                            else:
                                fail_total += 1
                            self.step_finished.emit(step.uid, res)
                            self.log.emit(self._format_line(step, res))
                            if not res.ok and self._stop_on_fail:
                                self.log.emit("  失败即停止：终止本轮流程")
                                self._stop.set()
                                break
                            if step.delay_ms:
                                self._sleep_interruptible(step.delay_ms)
                        if self._stopping():
                            break
        except Exception as e:  # noqa: BLE001 — 线程内异常必须兜住，否则进程直接崩
            self.log.emit(f"[错误] 诊断线程异常：{e}")
        finally:
            self.run_finished.emit(ok_total, fail_total)

    @staticmethod
    def _format_line(step, res: StepResult) -> str:
        flag = "✔" if res.ok else "✘"
        head = f"  {flag} [{step.func_id or step.sid_text()}] {step.name or step.summary()}"
        parts = [head]
        if res.req_hex:
            parts.append(f"      发: {res.req_hex}")
        if res.resp_hex:
            parts.append(f"      收: {res.resp_hex}")
        else:
            parts.append("      收: <无>")
        if res.note and not res.ok:
            parts.append(f"      说明: {res.note}")
        elif res.ok and res.note and res.note != "通过":
            parts.append(f"      说明: {res.note}")
        parts.append(f"      耗时: {res.elapsed_ms:.1f} ms")
        return "\n".join(parts)
