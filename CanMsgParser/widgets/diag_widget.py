# widgets/diag_widget.py
"""诊断功能页：UDS 自动诊断流程 + 流程分组 + 步骤编辑 + 种子密钥生成。

页面结构
--------
::

    ┌─ 工具条 ────────────────────────────────────────────────┐
    │ 诊断参数… 密钥生成器…        锁定编辑器 循环 运行 自动诊断 停止 │
    ├─ 流程分组 ─┬─ 步骤表格（使能/类型/服务名/功能ID/地址/请求/应答/延迟/属性/备注/次数/结果）─┤
    │  （列表）   │                                                          │
    │            ├─ 新增/编辑/删除/上移/下移 ──────────────────────────────────┤
    ├────────────┴─ 运行日志（只读） ─────────────────────────────────────────┤
    └────────────────────────────────────────────────────────┘

设计要点
--------
- **锁定编辑器**：锁定后表格不能勾选使能、不能双击编辑、增删按钮全部禁用，
  避免把已经验证过的流程改乱。锁定状态本身不写盘（每次启动默认解锁）。
- **实际运行次数**：按步骤累计（表格「次数」列）+ 顶部总数（成功/失败）。
  次数只在真正执行过该步骤后 +1，跳过（未使能）不计。
- **流程分组**：每个分组是一串有序步骤；「运行」只跑当前分组，「自动诊断」
  按分组顺序跑完全部。分组顺序 = 左侧列表顺序。
- **配置持久化**：改动后 400ms 防抖自动写入 ``~/.canmsgparser_diag.json``。
"""
import os
import time

from PyQt6.QtCore import Qt, QTimer, QThread, pyqtSignal
from PyQt6.QtGui import QColor, QFont
from PyQt6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
    QFormLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QListWidget, QMessageBox, QPlainTextEdit, QPushButton, QSpinBox,
    QSplitter, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from core.keygen_bridge import KeyGenError, dll_path, get_service
from core.uds_diag import (
    ADDR_FUNCTIONAL, ADDR_LABELS, ADDR_PHYSICAL, KIND_EXISTING, KIND_LABELS,
    KIND_NORMAL, KIND_RAW, KIND_SEEDKEY, PRESET_BY_ID, PRESET_STEPS,
    DiagConfig, DiagGroup, DiagParams, DiagStep, StepResult, format_hex,
    parse_hex,
)
from utils.ui_scale import dp, scale_qss
from widgets.theme import DARK_PANEL_QSS

from widgets.diag_strings import (  # noqa: F401  (集中文案，便于统一改词)
    COLUMNS, KEYGEN_HINT, LOG_PLACEHOLDER,
)

CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".canmsgparser_diag.json")

# 结果列配色（与全局暗色主题一致）
_C_OK = QColor("#66bb6a")
_C_FAIL = QColor("#ef5350")
_C_MUTED = QColor("#9090a0")

# 列名 → 列号（列顺序以 diag_strings.COLUMNS 为准，这里按名字取，不写死数字）
_COL = {name: i for i, (name, _w) in enumerate(COLUMNS)}

# 支持「双击就地修改」的参数列；其余列仍走编辑对话框
_INLINE_COLS = tuple(_COL[n] for n in
                     ("请求服务(0x)", "附加数据", "应答服务(0x)", "延迟(ms)"))


def _parse_u8_hex(text: str) -> int:
    """把用户输入的字节值解析成 0~0xFF（接受 22 / 0x22 / 2E）。"""
    t = text.strip().lower().replace("0x", "").replace(" ", "")
    if not t:
        raise ValueError("不能为空")
    if len(t) > 2 or any(c not in "0123456789abcdef" for c in t):
        raise ValueError("需为 1~2 位十六进制（如 22）")
    return int(t, 16)

# 诊断专用补充样式：全局 QSS 未覆盖 QTableWidget / QPlainTextEdit
_EXTRA_QSS = scale_qss("""
    QTableWidget {
        background-color: #252535;
        alternate-background-color: #2a2a3e;
        color: #e0e0e0;
        gridline-color: #3a3a4e;
        border: 1px solid #3a3a4e;
        border-radius: 4px;
        selection-background-color: #1e3a5a;
        selection-color: #e0e0e0;
    }
    QTableWidget::item {
        padding: 2px 4px;
    }
    QPlainTextEdit {
        background-color: #1a1a28;
        color: #d0d0d0;
        border: 1px solid #3a3a4e;
        border-radius: 4px;
        font-size: 12px;
    }
    QListWidget {
        background-color: #252535;
    }
    QSpinBox {
        background-color: #2a2a3e;
        color: #e0e0e0;
        border: 1px solid #3a3a4e;
        border-radius: 4px;
        padding: 2px 4px;
        min-height: 22px;
    }
    QGroupBox {
        color: #9090a0;
        border: 1px solid #3a3a4e;
        border-radius: 4px;
        margin-top: 10px;
        padding-top: 6px;
    }
    QGroupBox::title {
        subcontrol-origin: margin;
        left: 8px;
        padding: 0 4px;
    }
    /* 禁用态：全局 QSS 没有 :disabled 分支，锁定编辑器后按钮与可点时长得一样，
       用户会以为按钮坏了。这里显式压暗。 */
    QPushButton:disabled {
        color: #5a5a6e;
        background-color: #262634;
        border: 1px solid #333348;
    }
    QCheckBox:disabled {
        color: #5a5a6e;
    }
    QLineEdit:disabled, QSpinBox:disabled, QComboBox:disabled {
        color: #5a5a6e;
        background-color: #242432;
    }
    /* 主操作按钮：对话框是顶层窗口，不继承主窗口 _GLOBAL_QSS，
       这里补一份，避免「生成 Key」在对话框里退回普通灰底。 */
    QPushButton[class="primary"] {
        background-color: #4fc3f7;
        color: #1e1e2e;
        border: 1px solid #4fc3f7;
        font-weight: 600;
    }
    QPushButton[class="primary"]:hover {
        background-color: #29b6f6;
    }
    QPushButton[class="primary"]:pressed {
        background-color: #0288d1;
    }
    QPushButton[class="primary"]:disabled {
        background-color: #2a4a5a;
        color: #7a8a94;
        border: 1px solid #2a4a5a;
    }
""")

# 三个对话框与页面统一使用同一套样式
_DIALOG_QSS = DARK_PANEL_QSS + _EXTRA_QSS


def _localize_box(box: QDialogButtonBox):
    """QDialogButtonBox 默认跟随系统语言给出 OK/Cancel，这里统一成中文。"""
    try:
        box.button(QDialogButtonBox.StandardButton.Ok).setText("确定")
        box.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
    except Exception:  # noqa: BLE001 — 取不到按钮时保持默认，不影响功能
        pass


# ═══════════════════════ 密钥生成线程 ═══════════════════════

class _KeyGenThread(QThread):
    """在后台线程调用 DLL 桥接：首次调用要拉起 32 位 PowerShell（约 3~4 秒），
    放在 UI 线程会冻界面。"""

    done = pyqtSignal(str)
    failed = pyqtSignal(str)

    def __init__(self, level: int, seed: str, parent=None, dll=None):
        super().__init__(parent)
        self._level = level
        self._seed = seed
        self._dll = dll

    def run(self):
        try:
            key = get_service(self._dll).generate(self._level, self._seed)
            self.done.emit(key)
        except KeyGenError as e:
            self.failed.emit(str(e))
        except Exception as e:  # noqa: BLE001
            self.failed.emit(f"未预期的错误：{e}")


# ═══════════════════════ 诊断参数对话框 ═══════════════════════

class _ParamsDialog(QDialog):
    """编辑全局诊断参数（寻址 ID / 超时 / 填充 / STmin）。"""

    def __init__(self, params: DiagParams, parent=None):
        super().__init__(parent)
        self.setWindowTitle("诊断参数")
        self.setStyleSheet(_DIALOG_QSS)
        self._params = params

        form = QFormLayout(self)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)

        self._phys_req = QLineEdit(f"0x{params.phys_req_id:03X}")
        self._phys_resp = QLineEdit(f"0x{params.phys_resp_id:03X}")
        self._func_req = QLineEdit(f"0x{params.func_req_id:03X}")
        form.addRow("物理请求 ID：", self._phys_req)
        form.addRow("物理应答 ID：", self._phys_resp)
        form.addRow("功能请求 ID：", self._func_req)

        self._p2 = QSpinBox(); self._p2.setRange(50, 20000); self._p2.setValue(params.p2_ms)
        self._p2.setSuffix(" ms")
        self._p2x = QSpinBox(); self._p2x.setRange(100, 60000); self._p2x.setValue(params.p2_ext_ms)
        self._p2x.setSuffix(" ms")
        self._stmin = QSpinBox(); self._stmin.setRange(0, 127); self._stmin.setValue(params.stmin_ms)
        self._stmin.setSuffix(" ms")
        self._pad = QSpinBox(); self._pad.setRange(0, 255); self._pad.setValue(params.pad_byte)
        self._pad.setPrefix("0x"); self._pad.setDisplayIntegerBase(16)
        form.addRow("P2 应答超时：", self._p2)
        form.addRow("P2* 挂起超时：", self._p2x)
        form.addRow("连续帧最小间隔：", self._stmin)
        form.addRow("填充字节：", self._pad)

        self._ext = QCheckBox("使用 29 位扩展 ID")
        self._ext.setChecked(bool(params.ext_id))
        form.addRow("", self._ext)

        box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        _localize_box(box)
        box.accepted.connect(self._on_accept)
        box.rejected.connect(self.reject)
        form.addRow(box)

    def _parse_id(self, text: str, label: str) -> int:
        s = text.strip().lower().replace("0x", "")
        try:
            v = int(s, 16)
        except ValueError:
            raise ValueError(f"{label} 不是合法十六进制：{text!r}")
        if v < 0 or v > 0x1FFFFFFF:
            raise ValueError(f"{label} 超出范围：0x{v:X}")
        return v

    def _on_accept(self):
        try:
            self._params.phys_req_id = self._parse_id(self._phys_req.text(), "物理请求 ID")
            self._params.phys_resp_id = self._parse_id(self._phys_resp.text(), "物理应答 ID")
            self._params.func_req_id = self._parse_id(self._func_req.text(), "功能请求 ID")
        except ValueError as e:
            QMessageBox.warning(self, "参数错误", str(e))
            return
        self._params.p2_ms = self._p2.value()
        self._params.p2_ext_ms = self._p2x.value()
        self._params.stmin_ms = self._stmin.value()
        self._params.pad_byte = self._pad.value()
        self._params.ext_id = self._ext.isChecked()
        self.accept()


# ═══════════════════════ 步骤编辑对话框 ═══════════════════════

class _StepDialog(QDialog):
    """新增 / 编辑一个诊断步骤。"""

    def __init__(self, step: DiagStep, existing_choices, parent=None):
        super().__init__(parent)
        self.setWindowTitle("编辑诊断步骤")
        self.setStyleSheet(_DIALOG_QSS)
        self.setMinimumWidth(dp(560))
        self._step = step
        self._choices = list(existing_choices)

        root = QVBoxLayout(self)
        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        self._form = form
        root.addLayout(form)

        # ── 基本 ──
        self._func_id = QLineEdit(step.func_id)
        self._func_id.setPlaceholderText("用户自定义，如 RD_VIN（用于标识这一步）")
        form.addRow("功能 ID：", self._func_id)

        self._kind = QComboBox()
        for k in (KIND_EXISTING, KIND_SEEDKEY, KIND_NORMAL, KIND_RAW):
            self._kind.addItem(KIND_LABELS[k], k)
        self._kind.setCurrentIndex(max(0, self._kind.findData(step.kind)))
        form.addRow("类型：", self._kind)

        self._existing = QComboBox()
        self._existing.addItem("— 请选择已有配置 —", None)
        for fid, name in self._choices:
            self._existing.addItem(f"{fid} · {name}", fid)
        self._existing.currentIndexChanged.connect(self._on_existing_pick)
        self._existing_row = form.rowCount()
        form.addRow("已有配置：", self._existing)

        self._name = QLineEdit(step.name)
        self._name.setPlaceholderText("如：读取 VIN 码")
        form.addRow("服务名称：", self._name)

        self._addr = QComboBox()
        for k in (ADDR_PHYSICAL, ADDR_FUNCTIONAL):
            self._addr.addItem(ADDR_LABELS[k], k)
        self._addr.setCurrentIndex(max(0, self._addr.findData(step.addressing)))
        form.addRow("地址：", self._addr)

        self._sid = QLineEdit(f"{step.sid:02X}")
        self._sid.setPlaceholderText("十六进制，如 22")
        form.addRow("请求服务(0x)：", self._sid)

        self._rsid = QLineEdit("" if step.rsid < 0 else f"{step.rsid:02X}")
        self._rsid.setPlaceholderText("留空 = 自动按 请求+0x40 推导")
        form.addRow("应答服务(0x)：", self._rsid)

        self._payload = QLineEdit(step.payload)
        self._payload.setPlaceholderText("SID 之后的附加数据，如 F190（可留空）")
        form.addRow("附加数据(hex)：", self._payload)

        self._delay = QSpinBox(); self._delay.setRange(0, 60000)
        self._delay.setValue(step.delay_ms); self._delay.setSuffix(" ms")
        self._delay.setToolTip("该步骤执行完成后等待多久再走下一步")
        form.addRow("延迟：", self._delay)

        self._attr = QLineEdit(step.attr)
        self._attr.setPlaceholderText("如：优先 / 可选 / 需前置解锁")
        form.addRow("属性：", self._attr)

        self._remark = QLineEdit(step.remark)
        self._remark.setToolTip("表格不再单列显示；鼠标悬停该行「属性」列可查看")
        form.addRow("备注：", self._remark)

        # ── 种子和密钥 ──
        self._sk_box = QGroupBox("种子和密钥")
        sk = QFormLayout(self._sk_box)
        sk.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        self._level = QSpinBox(); self._level.setRange(1, 0xFE)
        self._level.setValue(step.seed_level)
        self._level.setPrefix("0x"); self._level.setDisplayIntegerBase(16)
        self._level.setToolTip("发送 27 <级别> 取种子，随后发送 27 <级别+1> + 密钥")
        sk.addRow("SeedLevel：", self._level)
        self._static_key = QLineEdit(step.static_key)
        self._static_key.setPlaceholderText("留空 = 用 GenerateKeyEx.dll 计算")
        sk.addRow("静态密钥：", self._static_key)
        root.addWidget(self._sk_box)

        self._enabled = QCheckBox("使能该步骤")
        self._enabled.setChecked(step.enabled)
        root.addWidget(self._enabled)

        box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        _localize_box(box)
        box.accepted.connect(self._on_accept)
        box.rejected.connect(self.reject)
        root.addWidget(box)

        self._kind.currentIndexChanged.connect(self._sync_visibility)
        self._sync_visibility()

    # ── 联动 ──

    def _sync_visibility(self):
        kind = self._kind.currentData()
        # 「已有配置」下拉只在选择该类型时出现
        self._existing.setVisible(kind == KIND_EXISTING)
        # 标签也要跟着隐藏：QFormLayout 用 setRowVisible 同时处理标签与控件
        try:
            self._form.setRowVisible(self._existing_row, kind == KIND_EXISTING)
        except Exception:  # noqa: BLE001 — 旧版本 Qt 没有 setRowVisible
            self._existing.setVisible(kind == KIND_EXISTING)
        self._sk_box.setVisible(kind == KIND_SEEDKEY)
        # 种子密钥类型下 SID 固定为 27
        if kind == KIND_SEEDKEY:
            self._sid.setText("27")
            self._name.setPlaceholderText("如：安全访问 L1")

    def _on_existing_pick(self, _idx):
        fid = self._existing.currentData()
        if not fid:
            return
        info = PRESET_BY_ID.get(fid)
        if info is None:
            # 来自用户已有配置（不是预置表）—— 只回填功能 ID，其余保持
            if not self._func_id.text().strip():
                self._func_id.setText(fid)
            return
        self._func_id.setText(fid)
        self._name.setText(info["name"])
        self._sid.setText(f"{info['sid']:02X}")
        self._payload.setText(info["payload"])

    # ── 提交 ──

    def _on_accept(self):
        kind = self._kind.currentData()
        if kind == KIND_EXISTING and self._existing.currentData() is None \
                and not self._func_id.text().strip():
            QMessageBox.warning(self, "缺少配置", "类型为「选择已有配置」时，请选择一个已有配置。")
            return
        try:
            sid_text = self._sid.text().strip()
            sid = int(sid_text.replace("0x", ""), 16) if sid_text else 0
            if not (0 <= sid <= 0xFF):
                raise ValueError
        except ValueError:
            QMessageBox.warning(self, "参数错误", "请求服务必须是 0x00~0xFF 的十六进制。")
            return
        rsid_text = self._rsid.text().strip()
        rsid = -1
        if rsid_text:
            try:
                rsid = int(rsid_text.replace("0x", ""), 16)
                if not (0 <= rsid <= 0xFF):
                    raise ValueError
            except ValueError:
                QMessageBox.warning(self, "参数错误", "应答服务必须是 0x00~0xFF 的十六进制，或留空。")
                return
        try:
            parse_hex(self._payload.text())
        except ValueError as e:
            QMessageBox.warning(self, "参数错误", f"附加数据：{e}")
            return
        if self._static_key.text().strip():
            try:
                parse_hex(self._static_key.text())
            except ValueError as e:
                QMessageBox.warning(self, "参数错误", f"静态密钥：{e}")
                return

        s = self._step
        s.kind = kind
        s.func_id = self._func_id.text().strip()
        s.name = self._name.text().strip()
        s.addressing = self._addr.currentData()
        s.sid = sid
        s.rsid = rsid
        s.payload = self._payload.text().strip()
        s.delay_ms = self._delay.value()
        s.attr = self._attr.text().strip()
        s.remark = self._remark.text().strip()
        s.seed_level = self._level.value()
        s.static_key = self._static_key.text().strip()
        s.enabled = self._enabled.isChecked()
        if not s.func_id:
            # 没填功能 ID 时按服务自动生成，保证每行都可辨识
            s.func_id = f"S{s.sid:02X}_{int(time.time() * 1000) % 100000}"
        self.accept()


# ═══════════════════════ 密钥生成器对话框 ═══════════════════════

class _KeyGenDialog(QDialog):
    """SeedLevel 下拉 + 填 Seed + 生成 Key（走 GenerateKeyEx.dll）。"""

    def __init__(self, parent=None, on_use=None, dll: str = "", on_dll=None):
        super().__init__(parent)
        self.setWindowTitle("种子密钥生成器")
        self.setStyleSheet(_DIALOG_QSS)
        self.setMinimumWidth(dp(560))
        self._on_use = on_use          # 回调：把生成结果写回选中步骤
        self._dll = (dll or "").strip()   # 空 = 用内置默认算法库
        self._on_dll = on_dll          # 回调：切换算法库后交给页面持久化
        self._thread = None
        self._key = ""

        root = QVBoxLayout(self)
        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        root.addLayout(form)

        self._level = QComboBox()
        self._level.addItem("0x01 · Level 1", 0x01)
        self._level.addItem("0x09 · Level 9", 0x09)
        self._level.addItem("自定义", -1)
        self._level.currentIndexChanged.connect(self._sync_level)
        form.addRow("SeedLevel：", self._level)

        self._custom = QSpinBox()
        self._custom.setRange(1, 0xFE)
        self._custom.setValue(0x01)
        self._custom.setPrefix("0x")
        self._custom.setDisplayIntegerBase(16)
        self._form = form
        self._custom_row = form.rowCount()
        form.addRow("自定义级别：", self._custom)
        # 默认档位是 0x01，整行（含标签）隐藏，避免只剩一个孤立标签
        try:
            form.setRowVisible(self._custom_row, False)
        except Exception:  # noqa: BLE001
            self._custom.setVisible(False)

        self._seed = QLineEdit()
        self._seed.setPlaceholderText("十六进制，空格可分隔：DE AD BE EF")
        form.addRow("Seed：", self._seed)

        # 算法库：不同 ECU 厂家的种子密钥算法不同，需要能换 DLL
        dll_row = QHBoxLayout()
        dll_row.setSpacing(dp(4))
        self._dll_edit = QLineEdit(self._dll or dll_path())
        self._dll_edit.setReadOnly(True)
        self._dll_edit.setToolTip("当前使用的算法库（GenerateKeyEx.dll）")
        dll_row.addWidget(self._dll_edit, 1)
        self._dll_pick = QPushButton("浏览…")
        self._dll_pick.setProperty("class", "compact")
        self._dll_pick.clicked.connect(self._on_pick_dll)
        dll_row.addWidget(self._dll_pick)
        self._dll_def = QPushButton("默认")
        self._dll_def.setProperty("class", "compact")
        self._dll_def.setToolTip("恢复为内置默认算法库")
        self._dll_def.clicked.connect(self._on_default_dll)
        dll_row.addWidget(self._dll_def)
        dll_wrap = QWidget()
        dll_wrap.setLayout(dll_row)
        form.addRow("算法库：", dll_wrap)

        gen_row = QHBoxLayout()
        self._gen_btn = QPushButton("生成 Key")
        self._gen_btn.setProperty("class", "primary")
        self._gen_btn.clicked.connect(self._on_generate)
        gen_row.addWidget(self._gen_btn)
        self._status = QLabel("")
        self._status.setStyleSheet("color: #9090a0;")
        gen_row.addWidget(self._status, 1)
        root.addLayout(gen_row)

        self._key_edit = QLineEdit()
        self._key_edit.setReadOnly(True)
        self._key_edit.setPlaceholderText("生成结果显示在这里")
        self._key_edit.setFont(QFont("Consolas", dp(11)))
        form.addRow("Key：", self._key_edit)

        btn_row = QHBoxLayout()
        self._copy_btn = QPushButton("复制 Key")
        self._copy_btn.clicked.connect(self._on_copy)
        self._copy_btn.setEnabled(False)
        btn_row.addWidget(self._copy_btn)
        self._use_btn = QPushButton("填入选中步骤")
        self._use_btn.setToolTip("把 Key 写入当前选中步骤的「静态密钥」，该步骤必须是种子和密钥类型")
        self._use_btn.clicked.connect(self._on_use_key)
        self._use_btn.setEnabled(False)
        btn_row.addWidget(self._use_btn)
        btn_row.addStretch(1)
        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(self.accept)
        btn_row.addWidget(close_btn)
        root.addLayout(btn_row)

        hint = QLabel(KEYGEN_HINT)
        hint.setWordWrap(True)
        hint.setStyleSheet("color: #7a7a90; font-size: 12px;")
        root.addWidget(hint)

    def _apply_dll(self, path: str):
        self._dll = (path or "").strip()
        self._dll_edit.setText(self._dll or dll_path())
        if self._on_dll is not None:
            self._on_dll(self._dll)

    def _on_pick_dll(self):
        from PyQt6.QtWidgets import QFileDialog
        start = self._dll or dll_path()
        path, _ = QFileDialog.getOpenFileName(
            self, "选择密钥算法库", os.path.dirname(start) or "", "DLL 库 (*.dll)")
        if path:
            self._apply_dll(path)

    def _on_default_dll(self):
        self._apply_dll("")

    def _sync_level(self):
        custom = self._level.currentData() == -1
        try:
            self._form.setRowVisible(self._custom_row, custom)
        except Exception:  # noqa: BLE001
            self._custom.setVisible(custom)

    def _current_level(self) -> int:
        data = self._level.currentData()
        return self._custom.value() if data == -1 else int(data)

    def _set_busy(self, busy: bool, text: str = ""):
        self._gen_btn.setEnabled(not busy)
        self._level.setEnabled(not busy)
        self._custom.setEnabled(not busy)
        self._seed.setEnabled(not busy)
        self._status.setText(text)

    def _on_generate(self):
        seed_text = self._seed.text().strip()
        try:
            if not parse_hex(seed_text):
                QMessageBox.warning(self, "Seed 为空", "请先填写种子数据（十六进制）。")
                return
        except ValueError as e:
            QMessageBox.warning(self, "Seed 格式错误", str(e))
            return
        if self._thread is not None and self._thread.isRunning():
            return
        level = self._current_level()
        self._set_busy(True, "生成中…（首次需启动 32 位子进程，约 3~4 秒）")
        self._thread = _KeyGenThread(level, seed_text, self, dll=self._dll or None)
        self._thread.done.connect(self._on_ok)
        self._thread.failed.connect(self._on_fail)
        self._thread.start()

    def _on_ok(self, key: str):
        self._key = key
        self._key_edit.setText(key)
        self._copy_btn.setEnabled(True)
        self._use_btn.setEnabled(self._on_use is not None)
        self._set_busy(False, f"已生成（{len(key) // 2} 字节）")

    def _on_fail(self, msg: str):
        self._key = ""
        self._key_edit.clear()
        self._copy_btn.setEnabled(False)
        self._use_btn.setEnabled(False)
        self._set_busy(False, "")
        QMessageBox.warning(self, "生成失败", msg)

    def _on_copy(self):
        if not self._key:
            return
        from PyQt6.QtWidgets import QApplication
        QApplication.clipboard().setText(self._key)
        self._status.setText("已复制到剪贴板")

    def _on_use_key(self):
        if not self._key or self._on_use is None:
            return
        ok = self._on_use(self._key)
        if ok:
            self._status.setText("已填入选中步骤")
        else:
            QMessageBox.information(
                self, "无法填入",
                "请先在表格里选中一个「种子和密钥」类型的步骤，或直接复制 Key 手工粘贴。")

    def closeEvent(self, e):
        if self._thread is not None and self._thread.isRunning():
            self._thread.wait(3000)
        super().closeEvent(e)


# ═══════════════════════ 诊断页 ═══════════════════════

class DiagWidget(QWidget):
    """诊断功能页。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._config = self._load_config()
        self._cur_group = 0
        self._uid_rows = {}          # uid -> 表格行号
        self._row_uids = []          # 行号 -> uid
        # uid -> 上一次运行结果。放在页面对象里而不是表格单元格里：
        # 切分组 / 锁解锁 / 换页签重建表格时结果不会跟着消失。
        self._results = {}
        self._locked = False
        self._updating = False
        self._worker = None
        self._counts = {"total": 0, "ok": 0, "fail": 0}
        self._manager = None
        self._iface = "peak"
        self._channel = "PCAN_USBBUS1"
        self._bitrate = 500000
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(400)
        self._save_timer.timeout.connect(self._save_config)

        self.setStyleSheet(_DIALOG_QSS)
        self._setup_ui()
        self._refresh_groups()

    # ══════════════ 构建界面 ══════════════

    def _setup_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(dp(6), dp(6), dp(6), dp(6))
        root.setSpacing(dp(6))

        # ── 工具条 ──
        bar = QHBoxLayout()
        bar.setSpacing(dp(6))

        self._params_btn = QPushButton("诊断参数…")
        self._params_btn.setProperty("class", "compact")
        self._params_btn.clicked.connect(self._open_params)
        bar.addWidget(self._params_btn)

        self._keygen_btn = QPushButton("密钥生成器…")
        self._keygen_btn.setProperty("class", "compact")
        self._keygen_btn.setToolTip("打开种子/密钥生成器（GenerateKeyEx.dll）")
        self._keygen_btn.clicked.connect(self._open_keygen)
        bar.addWidget(self._keygen_btn)

        self._param_label = QLabel()
        self._param_label.setStyleSheet("color: #7a7a90;")
        bar.addWidget(self._param_label)

        bar.addStretch(1)

        self._lock_btn = QPushButton("锁定编辑器")
        self._lock_btn.setProperty("class", "compact")
        self._lock_btn.setCheckable(True)
        self._lock_btn.setToolTip("锁定后不可勾选使能 / 编辑步骤 / 增删步骤，防止误改已验证流程")
        self._lock_btn.toggled.connect(self._on_lock_toggled)
        bar.addWidget(self._lock_btn)

        bar.addWidget(QLabel("循环"))
        self._loop_spin = QSpinBox()
        self._loop_spin.setRange(1, 9999)
        self._loop_spin.setValue(1)
        self._loop_spin.setToolTip("整个流程重复执行的次数")
        bar.addWidget(self._loop_spin)

        self._stop_on_fail = QCheckBox("失败即停止")
        bar.addWidget(self._stop_on_fail)

        self._run_btn = QPushButton("运行")
        self._run_btn.setProperty("class", "primary")
        self._run_btn.setToolTip("执行当前选中的流程分组")
        self._run_btn.clicked.connect(self._on_run)
        bar.addWidget(self._run_btn)

        self._auto_btn = QPushButton("自动诊断")
        self._auto_btn.setProperty("class", "compact")
        self._auto_btn.setToolTip("按分组顺序执行全部流程")
        self._auto_btn.clicked.connect(self._on_auto)
        bar.addWidget(self._auto_btn)

        self._stop_btn = QPushButton("停止")
        self._stop_btn.setProperty("class", "compact")
        self._stop_btn.setEnabled(False)
        self._stop_btn.clicked.connect(self._on_stop)
        bar.addWidget(self._stop_btn)

        root.addLayout(bar)

        # ── 计数 ──
        count_row = QHBoxLayout()
        self._count_label = QLabel()
        self._count_label.setStyleSheet("color: #4fc3f7; font-weight: 600;")
        count_row.addWidget(self._count_label)
        self._progress_label = QLabel("")
        self._progress_label.setStyleSheet("color: #9090a0;")
        count_row.addWidget(self._progress_label)
        count_row.addStretch(1)
        root.addLayout(count_row)
        self._refresh_count_label()

        # ── 主体：分组列表 | 步骤表格 ──
        top = QSplitter(Qt.Orientation.Horizontal)

        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        lv.setSpacing(dp(4))
        lv.addWidget(QLabel("UDS 测试流程分组："))
        self._group_list = QListWidget()
        self._group_list.currentRowChanged.connect(self._on_group_changed)
        self._group_list.setToolTip("按顺序执行；「自动诊断」从第一组跑到最后一组")
        lv.addWidget(self._group_list, 1)

        gbtn = QHBoxLayout()
        gbtn.setSpacing(dp(4))
        self._g_add = QPushButton("新增")
        self._g_add.setProperty("class", "compact")
        self._g_add.clicked.connect(self._add_group)
        self._g_ren = QPushButton("重命名")
        self._g_ren.setProperty("class", "compact")
        self._g_ren.clicked.connect(self._rename_group)
        self._g_del = QPushButton("删除")
        self._g_del.setProperty("class", "compact")
        self._g_del.clicked.connect(self._del_group)
        for b in (self._g_add, self._g_ren, self._g_del):
            gbtn.addWidget(b)
        lv.addLayout(gbtn)
        top.addWidget(left)

        right = QWidget()
        rv = QVBoxLayout(right)
        rv.setContentsMargins(0, 0, 0, 0)
        rv.setSpacing(dp(4))

        self._table = QTableWidget(0, len(COLUMNS))
        self._table.setHorizontalHeaderLabels([c[0] for c in COLUMNS])
        self._table.setAlternatingRowColors(True)
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._table.verticalHeader().setDefaultSectionSize(dp(26))
        self._table.itemChanged.connect(self._on_item_changed)
        self._table.cellDoubleClicked.connect(self._on_cell_double_clicked)
        head = self._table.horizontalHeader()
        head.setStretchLastSection(False)
        for i, (_name, width) in enumerate(COLUMNS):
            self._table.setColumnWidth(i, dp(width))
        for i, (_name, _w) in enumerate(COLUMNS):
            # 「服务名称」与「附加数据」平分剩余宽度：前者用于识别步骤，
            # 后者要能放下整段请求体（长 payload 靠悬浮提示看全文）。
            mode = (QHeaderView.ResizeMode.Stretch
                    if _name in ("服务名称", "附加数据")
                    else QHeaderView.ResizeMode.Interactive)
            head.setSectionResizeMode(i, mode)
        rv.addWidget(self._table, 1)

        sbtn = QHBoxLayout()
        sbtn.setSpacing(dp(4))
        self._s_add = QPushButton("新增步骤")
        self._s_add.setProperty("class", "compact")
        self._s_add.clicked.connect(self._add_step)
        self._s_edit = QPushButton("编辑")
        self._s_edit.setProperty("class", "compact")
        self._s_edit.clicked.connect(self._edit_step)
        self._s_del = QPushButton("删除")
        self._s_del.setProperty("class", "compact")
        self._s_del.clicked.connect(self._del_step)
        self._s_up = QPushButton("上移")
        self._s_up.setProperty("class", "compact")
        self._s_up.clicked.connect(lambda: self._move_step(-1))
        self._s_down = QPushButton("下移")
        self._s_down.setProperty("class", "compact")
        self._s_down.clicked.connect(lambda: self._move_step(1))
        for b in (self._s_add, self._s_edit, self._s_del, self._s_up, self._s_down):
            sbtn.addWidget(b)
        sbtn.addStretch(1)
        self._clear_result_btn = QPushButton("清空结果")
        self._clear_result_btn.setProperty("class", "compact")
        self._clear_result_btn.setToolTip("清空「次数 / 结果」列与顶部计数")
        self._clear_result_btn.clicked.connect(self._clear_results)
        sbtn.addWidget(self._clear_result_btn)
        rv.addLayout(sbtn)
        top.addWidget(right)
        top.setStretchFactor(0, 1)
        top.setStretchFactor(1, 5)
        top.setSizes([dp(200), dp(1000)])

        vsplit = QSplitter(Qt.Orientation.Vertical)
        vsplit.addWidget(top)

        log_wrap = QWidget()
        lw = QVBoxLayout(log_wrap)
        lw.setContentsMargins(0, 0, 0, 0)
        lw.setSpacing(dp(2))
        log_head = QHBoxLayout()
        log_head.addWidget(QLabel("运行日志："))
        log_head.addStretch(1)
        clear_log = QPushButton("清空日志")
        clear_log.setProperty("class", "compact")
        clear_log.clicked.connect(lambda: self._log.clear())
        log_head.addWidget(clear_log)
        lw.addLayout(log_head)
        self._log = QPlainTextEdit()
        self._log.setReadOnly(True)
        self._log.setPlaceholderText(LOG_PLACEHOLDER)
        self._log.setMaximumBlockCount(4000)
        self._log.setMinimumHeight(dp(110))
        lw.addWidget(self._log, 1)
        vsplit.addWidget(log_wrap)
        vsplit.setSizes([dp(520), dp(180)])

        root.addWidget(vsplit, 1)
        self._refresh_param_label()

    # ══════════════ 配置读写 ══════════════

    def _load_config(self) -> DiagConfig:
        if os.path.exists(CONFIG_PATH):
            try:
                cfg = DiagConfig.load(CONFIG_PATH)
                if cfg.groups:
                    return cfg
            except Exception:  # noqa: BLE001 — 配置损坏不应阻塞启动
                pass
        # 首次使用：给一个可直接跑的基础流程，避免空页面无从下手
        cfg = DiagConfig()
        g = DiagGroup(name="基础诊断流程")
        g.steps = [
            DiagStep(kind=KIND_NORMAL, func_id="UDS_10_03",
                     name="进入扩展会话", sid=0x10, payload="03", delay_ms=100),
            DiagStep(kind=KIND_SEEDKEY, func_id="UDS_27_01",
                     name="安全访问 L1", sid=0x27, seed_level=1, delay_ms=100),
            DiagStep(kind=KIND_NORMAL, func_id="UDS_22_F190",
                     name="读取 VIN 码", sid=0x22, payload="F190", delay_ms=0),
        ]
        cfg.groups.append(g)
        return cfg

    def _schedule_save(self):
        self._save_timer.start()

    def _save_config(self):
        try:
            self._config.save(CONFIG_PATH)
        except Exception as e:  # noqa: BLE001
            self._append_log(f"[警告] 诊断配置保存失败：{e}")

    def save_now(self):
        self._save_timer.stop()
        self._save_config()

    # ══════════════ 分组 ══════════════

    def _current_group(self):
        if 0 <= self._cur_group < len(self._config.groups):
            return self._config.groups[self._cur_group]
        return None

    def _refresh_groups(self):
        self._updating = True
        self._group_list.clear()
        for i, g in enumerate(self._config.groups):
            n = sum(1 for s in g.steps if s.enabled)
            self._group_list.addItem(f"{i + 1}. {g.name}（{n} 步）")
        if self._config.groups:
            self._cur_group = max(0, min(self._cur_group, len(self._config.groups) - 1))
            self._group_list.setCurrentRow(self._cur_group)
        else:
            self._cur_group = 0
        self._updating = False
        self._refresh_table()

    def _on_group_changed(self, row: int):
        if self._updating or row < 0:
            return
        self._cur_group = row
        self._refresh_table()

    def _add_group(self):
        name = self._ask_text("新增流程分组", "分组名称：", f"流程 {len(self._config.groups) + 1}")
        if not name:
            return
        self._config.groups.append(DiagGroup(name=name))
        self._cur_group = len(self._config.groups) - 1
        self._refresh_groups()
        self._schedule_save()

    def _rename_group(self):
        g = self._current_group()
        if g is None:
            return
        name = self._ask_text("重命名流程分组", "分组名称：", g.name)
        if not name:
            return
        g.name = name
        self._refresh_groups()
        self._schedule_save()

    def _del_group(self):
        g = self._current_group()
        if g is None:
            return
        if QMessageBox.question(
                self, "删除流程分组",
                f"确定删除分组「{g.name}」及其 {len(g.steps)} 个步骤？") \
                != QMessageBox.StandardButton.Yes:
            return
        self._config.groups.pop(self._cur_group)
        if self._config.groups:
            self._cur_group = min(self._cur_group, len(self._config.groups) - 1)
        self._refresh_groups()
        self._schedule_save()

    def _ask_text(self, title, label, default=""):
        from PyQt6.QtWidgets import QInputDialog
        text, ok = QInputDialog.getText(self, title, label, text=str(default))
        return text.strip() if ok and text.strip() else ""

    # ══════════════ 表格 ══════════════

    def _refresh_table(self):
        self._updating = True
        g = self._current_group()
        steps = g.steps if g else []
        self._table.setRowCount(0)
        self._uid_rows.clear()
        self._row_uids = []
        self._table.setRowCount(len(steps))
        for row, s in enumerate(steps):
            self._fill_row(row, s)
            self._uid_rows[s.uid] = row
            self._row_uids.append(s.uid)
        self._updating = False
        self._refresh_param_label()

    def _fill_row(self, row: int, s: DiagStep):
        def cell(text, color=None, tip=None):
            it = QTableWidgetItem(str(text))
            # QTableWidgetItem 默认可编辑；表格统一「只读」，
            # 只有明确列出的参数列再在下面放开（见 _inline_editable_cols）
            it.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            if color is not None:
                it.setForeground(color)
            if tip:
                it.setToolTip(tip)
            return it

        pay = s.payload_text()

        chk = QTableWidgetItem()
        chk.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled
                     | Qt.ItemFlag.ItemIsSelectable)
        chk.setCheckState(Qt.CheckState.Checked if s.enabled else Qt.CheckState.Unchecked)
        chk.setToolTip("勾选后该步骤参与运行")
        self._table.setItem(row, 0, chk)

        self._table.setItem(row, 1, cell(s.type_label(), tip=s.type_label()))
        self._table.setItem(row, 2, cell(s.name or "—"))
        self._table.setItem(row, 3, cell(s.func_id or "—", tip=s.func_id))
        self._table.setItem(row, 4, cell(s.addr_label()))
        editable = self._inline_editable_cols(s)
        for col, text, tip in (
            (_COL["请求服务(0x)"], s.sid_text(), s.summary()),
            (_COL["附加数据"], pay, pay),
            (_COL["应答服务(0x)"], s.rsid_text(), ""),
            (_COL["延迟(ms)"], str(s.delay_ms), ""),
        ):
            it = cell(text, tip=tip)
            if col in editable:
                it.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
                            | Qt.ItemFlag.ItemIsEditable)
                it.setToolTip((tip + "\n" if tip else "") + "双击可直接修改")
            self._table.setItem(row, col, it)
        # 备注不再单列，挂到「属性」列悬浮提示上，信息不丢
        self._table.setItem(row, _COL["属性"], cell(s.attr or "",
                                         tip=("备注：" + s.remark) if s.remark else ""))
        self._table.setItem(row, _COL["次数"], cell(s.run_count))
        self._table.setItem(row, _COL["结果"], self._result_cell(s.uid))

        if not s.enabled:
            for c in range(1, len(COLUMNS)):
                item = self._table.item(row, c)
                if item is not None:
                    item.setForeground(_C_MUTED)

    def _result_cell(self, uid: str) -> QTableWidgetItem:
        """「结果」列：有上次运行记录就复原，没有则留空。"""
        rec = self._results.get(uid)
        it = QTableWidgetItem("")
        it.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
        if not rec:
            it.setForeground(_C_MUTED)
            return it
        if rec.get("ok"):
            it.setText("通过")
            it.setForeground(_C_OK)
            it.setToolTip(f"耗时 {rec.get('elapsed_ms', 0):.1f} ms\n"
                          f"收: {rec.get('resp_hex') or '<无>'}")
        else:
            it.setText(rec.get("note") or "失败")
            it.setForeground(_C_FAIL)
            it.setToolTip(f"耗时 {rec.get('elapsed_ms', 0):.1f} ms\n"
                          f"发: {rec.get('req_hex') or ''}\n"
                          f"收: {rec.get('resp_hex') or '<无>'}\n{rec.get('note', '')}")
        return it

    def _inline_editable_cols(self, s: DiagStep) -> set:
        """哪些参数列可以就地改（锁定态一律不可）。"""
        if self._locked:
            return set()
        if s.kind == KIND_SEEDKEY:
            # 27 请求由种子级别自动生成，只有延迟可改
            return {_COL["延迟(ms)"]}
        return {_COL["请求服务(0x)"], _COL["附加数据"],
                _COL["应答服务(0x)"], _COL["延迟(ms)"]}

    def _on_item_changed(self, item: QTableWidgetItem):
        if self._updating:
            return
        row = item.row()
        if row < 0 or row >= len(self._row_uids):
            return
        uid = self._row_uids[row]
        s = self._step_by_uid(uid)
        if s is None:
            return
        col = item.column()
        if col in _INLINE_COLS:
            self._apply_inline_edit(row, col, item, s)
            return
        if col != 0:
            return
        checked = item.checkState() == Qt.CheckState.Checked
        if self._locked:
            # 锁定态直接回滚勾选状态，不改数据
            self._updating = True
            item.setCheckState(Qt.CheckState.Checked if s.enabled else Qt.CheckState.Unchecked)
            self._updating = False
            self._append_log("[提示] 编辑器已锁定，解锁后才能修改使能状态")
            return
        if s.enabled != checked:
            s.enabled = checked
            self._schedule_save()
            self._refresh_group_items_text()

    def _apply_inline_edit(self, row: int, col: int,
                           item: QTableWidgetItem, s: DiagStep):
        """把「请求服务 / 附加数据 / 应答服务 / 延迟」列的就地修改写回步骤。

        非法输入不落地：整行按模型原值重画，并在运行日志里说明原因。
        """
        name = COLUMNS[col][0]
        text = item.text().strip()
        try:
            if col == _COL["请求服务(0x)"]:
                s.sid = _parse_u8_hex(text)
            elif col == _COL["附加数据"]:
                s.payload = "" if text in ("", "—", "-") else format_hex(parse_hex(text))
            elif col == _COL["应答服务(0x)"]:
                s.rsid = -1 if text in ("", "—", "-", "自动", "auto", "AUTO") \
                    else _parse_u8_hex(text)
            elif col == _COL["延迟(ms)"]:
                val = int(text)
                if not 0 <= val <= 600000:
                    raise ValueError("延迟需为 0~600000 毫秒")
                s.delay_ms = val
            else:
                return
        except ValueError as e:
            self._append_log(f"[提示] {name} 输入不合法「{text}」：{e}（已还原原值）")
            self._updating = True
            self._fill_row(row, s)
            self._updating = False
            return
        # 重新画这一行：规范化十六进制写法，并让「应答服务」随「请求服务」联动
        self._updating = True
        self._fill_row(row, s)
        self._updating = False
        self._append_log(f"[修改] 步骤「{s.name or s.func_id or s.uid}」{name} → {text or '空'}")
        self._schedule_save()

    def _refresh_group_items_text(self):
        """分组列表上的「N 步」随使能变化更新（不重建表格，避免打断选中）。"""
        row = self._cur_group
        g = self._current_group()
        if g is None or row < 0 or row >= self._group_list.count():
            return
        self._updating = True
        n = sum(1 for s in g.steps if s.enabled)
        self._group_list.item(row).setText(f"{row + 1}. {g.name}（{n} 步）")
        self._updating = False

    def _on_cell_double_clicked(self, row: int, col: int):
        if self._locked:
            self._append_log("[提示] 编辑器已锁定，解锁后才能编辑步骤")
            return
        item = self._table.item(row, col)
        if (col in _INLINE_COLS and item is not None
                and bool(item.flags() & Qt.ItemFlag.ItemIsEditable)):
            self._table.editItem(item)      # 参数列：直接就地改
            return
        self._edit_step(row)                # 其它列：开完整编辑对话框

    def _step_by_uid(self, uid: str):
        for g in self._config.groups:
            for s in g.steps:
                if s.uid == uid:
                    return s
        return None

    def _selected_row(self) -> int:
        rows = self._table.selectionModel().selectedRows() if self._table.selectionModel() else []
        return rows[0].row() if rows else -1

    # ══════════════ 步骤增删改 ══════════════

    def _existing_choices(self):
        """「选择已有配置」下拉内容：预置服务 + 用户已有步骤的功能 ID。"""
        out = [(fid, name) for fid, name, _sid, _pl in PRESET_STEPS]
        known = {fid for fid, _ in out}
        for fid in self._config.all_func_ids():
            if fid not in known:
                out.append((fid, "（来自已有流程）"))
                known.add(fid)
        return out

    def _add_step(self):
        g = self._current_group()
        if g is None:
            QMessageBox.information(self, "提示", "请先新增一个流程分组。")
            return
        step = DiagStep(kind=KIND_NORMAL)
        dlg = _StepDialog(step, self._existing_choices(), self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        g.steps.append(step)
        self._refresh_groups()
        self._schedule_save()
        self._append_log(f"[新增] {step.func_id} · {step.name or step.summary()}")

    def _edit_step(self, row: int = -1):
        g = self._current_group()
        if g is None:
            return
        if row < 0:
            row = self._selected_row()
        if row < 0 or row >= len(g.steps):
            QMessageBox.information(self, "提示", "请先选中一行步骤。")
            return
        step = g.steps[row]
        dlg = _StepDialog(step, self._existing_choices(), self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._refresh_groups()
            self._schedule_save()

    def _del_step(self):
        g = self._current_group()
        if g is None:
            return
        row = self._selected_row()
        if row < 0 or row >= len(g.steps):
            QMessageBox.information(self, "提示", "请先选中一行步骤。")
            return
        step = g.steps.pop(row)
        self._refresh_groups()
        self._schedule_save()
        self._append_log(f"[删除] {step.func_id} · {step.name}")

    def _move_step(self, delta: int):
        g = self._current_group()
        if g is None:
            return
        row = self._selected_row()
        new = row + delta
        if row < 0 or new < 0 or new >= len(g.steps):
            return
        g.steps[row], g.steps[new] = g.steps[new], g.steps[row]
        self._refresh_groups()
        self._table.selectRow(new)
        self._schedule_save()

    # ══════════════ 锁定 ══════════════

    def _on_lock_toggled(self, locked: bool):
        self._locked = bool(locked)
        self._lock_btn.setText("已锁定（点击解锁）" if self._locked else "锁定编辑器")
        for b in (self._s_add, self._s_edit, self._s_del, self._s_up, self._s_down,
                  self._g_add, self._g_ren, self._g_del, self._params_btn):
            b.setEnabled(not self._locked)
        self._refresh_table()    # 就地编辑标志随锁定状态变化
        self._append_log("[锁定] 编辑器已锁定，流程不可修改" if self._locked
                         else "[解锁] 编辑器可编辑")

    # ══════════════ 参数 / 密钥生成器 ══════════════

    def _refresh_param_label(self):
        p = self._config.params
        self._param_label.setText(
            f"物理 0x{p.phys_req_id:03X} → 0x{p.phys_resp_id:03X}"
            f" · 功能 0x{p.func_req_id:03X}")

    def _open_params(self):
        dlg = _ParamsDialog(self._config.params, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._refresh_param_label()
            self._schedule_save()
            self._append_log("[参数] 诊断参数已更新")

    def _open_keygen(self):
        dlg = _KeyGenDialog(self, on_use=self._apply_key_to_selected,
                            dll=self._config.keygen_dll,
                            on_dll=self._set_keygen_dll)
        dlg.exec()

    def _set_keygen_dll(self, path: str):
        """记住算法库选择（空串 = 默认），并立即失效旧的 32 位子进程。"""
        path = (path or "").strip()
        if path == (self._config.keygen_dll or ""):
            return
        self._config.keygen_dll = path
        try:
            from core.keygen_bridge import shutdown as _kg_shutdown
            _kg_shutdown()
        except Exception:  # noqa: BLE001
            pass
        self._schedule_save()
        name = os.path.basename(path) if path else "（默认）"
        self._append_log(f"[算法库] 密钥算法库已切换为：{name}")

    def _apply_key_to_selected(self, key: str) -> bool:
        """把生成的 Key 写进当前选中步骤（必须是种子和密钥类型）。"""
        if self._locked:
            return False
        g = self._current_group()
        if g is None:
            return False
        row = self._selected_row()
        if row < 0 or row >= len(g.steps):
            return False
        step = g.steps[row]
        if step.kind != KIND_SEEDKEY:
            return False
        step.static_key = key
        self._refresh_table()
        self._table.selectRow(row)
        self._schedule_save()
        return True

    # ══════════════ 运行 ══════════════

    def _on_run(self):
        g = self._current_group()
        if g is None:
            QMessageBox.information(self, "提示", "请先新增一个流程分组。")
            return
        self._start_run([g], f"流程「{g.name}」")

    def _on_auto(self):
        if not self._config.groups:
            QMessageBox.information(self, "提示", "当前没有任何流程分组。")
            return
        self._start_run(list(self._config.groups), "自动诊断（全部流程）")

    def _start_run(self, groups, title: str):
        if self._worker is not None and self._worker.isRunning():
            return
        groups = [g for g in groups if any(s.enabled for s in g.steps)]
        if not groups:
            QMessageBox.information(self, "提示", "没有已使能的步骤可执行。")
            return
        if self._manager is None:
            QMessageBox.warning(self, "未就绪", "连接管理器未初始化，无法发送诊断请求。")
            return
        bus, err = self._manager.ensure_connected(self._iface, self._channel, self._bitrate)
        if bus is None:
            QMessageBox.warning(self, "连接失败", err or "无法连接 CAN 设备")
            return

        # 新一轮开始：只清本次要跑的分组旧结果，其它分组的历史结果留着
        for g in groups:
            for st in g.steps:
                self._results.pop(st.uid, None)
        self._refresh_table()

        # 快照：运行期间用户改表格不影响本轮
        from core.uds_diag import DiagGroup as _G
        snap = [_G.from_dict(g.to_dict()) for g in groups]

        from workers.diag_worker import DiagRunWorker
        self._worker = DiagRunWorker(
            self._manager, self._config.params, snap, self,
            loops=self._loop_spin.value(),
            stop_on_fail=self._stop_on_fail.isChecked(),
            keygen_dll=self._config.keygen_dll,
        )
        self._worker.step_started.connect(self._on_step_started)
        self._worker.step_finished.connect(self._on_step_finished)
        self._worker.log.connect(self._append_log)
        self._worker.progress.connect(self._on_progress)
        self._worker.run_finished.connect(self._on_run_finished)
        self._set_running(True)
        self._append_log(f"━━━ 开始：{title} ━━━")
        self._worker.start()

    def _on_stop(self):
        if self._worker is not None and self._worker.isRunning():
            self._append_log("[停止] 正在停止…（当前步骤完成后退出）")
            self._worker.request_stop()
            self._stop_btn.setEnabled(False)

    def _set_running(self, running: bool):
        self._run_btn.setEnabled(not running)
        self._auto_btn.setEnabled(not running)
        self._stop_btn.setEnabled(running)
        self._loop_spin.setEnabled(not running)
        self._stop_on_fail.setEnabled(not running)

    def _on_step_started(self, uid: str, name: str):
        row = self._uid_rows.get(uid)
        if row is None:
            return
        self._table.selectRow(row)
        self._progress_label.setText(f"执行中：{name or uid}")

    def _on_step_finished(self, uid: str, res: StepResult):
        # 计数只打在「界面上的原步骤」上（快照对象用完即弃）
        step = self._step_by_uid(uid)
        if step is not None:
            step.run_count += 1
        self._results[uid] = {
            "ok": bool(res.ok), "note": res.note,
            "elapsed_ms": res.elapsed_ms,
            "req_hex": res.req_hex, "resp_hex": res.resp_hex,
        }
        self._counts["total"] += 1
        if res.ok:
            self._counts["ok"] += 1
        else:
            self._counts["fail"] += 1

        row = self._uid_rows.get(uid)
        if row is not None:
            self._updating = True
            if step is not None:
                self._table.item(row, 10).setText(str(step.run_count))
            cell = self._table.item(row, 11)
            if res.ok:
                cell.setText("通过")
                cell.setForeground(_C_OK)
                cell.setToolTip(f"耗时 {res.elapsed_ms:.1f} ms\n收: {res.resp_hex}")
            else:
                cell.setText(res.note or "失败")
                cell.setForeground(_C_FAIL)
                cell.setToolTip(f"耗时 {res.elapsed_ms:.1f} ms\n"
                                f"发: {res.req_hex}\n收: {res.resp_hex or '<无>'}\n{res.note}")
            self._updating = False
        self._refresh_count_label()

    def _on_progress(self, done: int, total: int):
        self._progress_label.setText(f"进度 {done}/{total}")

    def _on_run_finished(self, ok: int, fail: int):
        self._set_running(False)
        self._progress_label.setText("")
        self._append_log(f"━━━ 结束：通过 {ok} 步，失败 {fail} 步 ━━━")
        self._schedule_save()

    def _refresh_count_label(self):
        c = self._counts
        self._count_label.setText(
            f"实际运行次数：{c['total']}（成功 {c['ok']} / 失败 {c['fail']}）")

    def _clear_results(self):
        self._counts = {"total": 0, "ok": 0, "fail": 0}
        self._results.clear()
        for g in self._config.groups:
            for s in g.steps:
                s.run_count = 0
        self._refresh_count_label()
        self._refresh_table()
        self._append_log("[清空] 运行次数与结果已清空")
        self._schedule_save()

    # ══════════════ 外部注入 ══════════════

    def set_connection_manager(self, manager):
        self._manager = manager

    def set_connection(self, interface_type: str, channel: str, bitrate: int):
        self._iface = interface_type
        self._channel = channel
        self._bitrate = bitrate

    def stop(self):
        """断开连接时由主窗口调用：停掉正在跑的流程。"""
        if self._worker is not None and self._worker.isRunning():
            self._worker.request_stop()
            self._worker.wait(3000)
        self._set_running(False)

    # ══════════════ 日志 ══════════════

    def _append_log(self, text: str):
        self._log.appendPlainText(text)
        bar = self._log.verticalScrollBar()
        bar.setValue(bar.maximum())
