# main_window.py
"""主窗口：Tab 布局（曲线图含信号树子面板 + 报文表格 + 位图查看器）+ 菜单栏 + 状态栏 + 专业暗色主题"""
import json
import os
import sys
import ctypes

from PyQt6.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QSplitter,
    QTabWidget, QMenuBar, QMenu, QFileDialog, QDockWidget,
    QStatusBar, QProgressBar, QMessageBox, QLabel, QApplication,
    QPushButton, QListWidgetItem, QAbstractItemView,
)
from PyQt6.QtGui import QAction
from PyQt6.QtCore import Qt, QEvent, QTimer
import pandas as pd
import numpy as np
from core.dbc_parser import parse_dbc
from core.can_data import MessageDef, DecodedSignal
from core.signal_cache import SignalCache
from widgets.plot_widget import PlotWidget
from widgets.connection_status_widget import ConnectionStatusWidget
from widgets.realtime_message_widget import RealtimeMessageWidget
from widgets.signal_group_panel import SignalGroupPanel
from widgets.signal_tree import SignalTreeWidget
from widgets.message_table import MessageTableWidget
from widgets.bit_layout_view import BitLayoutView
from widgets.realtime_monitor_widget import RealtimeMonitorWidget
from widgets.signal_sim_widget import SignalSimWidget
from widgets.replay_widget import ReplayWidget
from widgets.diag_widget import DiagWidget
from widgets.del_key_filter import DelKeyFilter
from widgets.drag_reorder_list import DragReorderListWidget
from core.can_connection import CanConnectionManager
from workers.load_worker import LoadWorker, DecodeWorker
from utils.export_utils import export_chart_image, export_signal_data
from utils.excel_value_loader import load_signal_value_db, load_value_descriptions
from utils.font_helper import UI_FONT_FAMILY
from utils.ui_scale import dp, scale_qss
from version import APP_VERSION
from widgets.item_payload import get_payload, set_eye_visible, set_payload

# 配置文件路径，用于记住上次加载的 DBC 文件
CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".canmsgparser_config.json")


class MainWindow(QMainWindow):
    """CAN 报文分析工具主窗口"""

    # ─── 全局暗色主题样式表（与 main.py 设计系统一致） ───
    # 尺寸按 1920x1080 设计基准给出，统一交给 scale_qss 等比缩放。
    _GLOBAL_QSS = scale_qss("""
        /* ── 主窗口 ── */
        QMainWindow {
            background-color: #1e1e2e;
            color: #e0e0e0;
            font-family: %s;
        }

        /* ── 菜单栏 ── */
        QMenuBar {
            background-color: #252535;
            color: #e0e0e0;
            border-bottom: 1px solid #3a3a4e;
            padding: 2px 0;
            font-size: 13px;
        }
        QMenuBar::item {
            padding: 4px 10px;
            margin: 2px 1px;
            border-radius: 4px;
        }
        QMenuBar::item:selected {
            background-color: #4fc3f7;
            color: #1e1e2e;
        }

        /* ── 下拉菜单 ── */
        QMenu {
            background-color: #252535;
            color: #e0e0e0;
            border: 1px solid #3a3a4e;
            border-radius: 6px;
            padding: 4px 0;
        }
        QMenu::item {
            padding: 8px 32px 8px 20px;
            border-radius: 3px;
            margin: 1px 4px;
        }
        QMenu::item:selected {
            background-color: #4fc3f7;
            color: #1e1e2e;
        }
        QMenu::separator {
            height: 1px;
            background-color: #3a3a4e;
            margin: 4px 12px;
        }

        /* ── 状态栏 ── */
        QStatusBar {
            background-color: #252535;
            color: #9090a0;
            border-top: 1px solid #3a3a4e;
            font-size: 12px;
            padding: 4px 8px;
        }

        /* ── Tab 页签 ── */
        QTabWidget::pane {
            border: 1px solid #3a3a4e;
            background-color: #1e1e2e;
            border-radius: 0 0 6px 6px;
        }
        QTabBar::tab {
            background-color: #252535;
            color: #9090a0;
            padding: 6px 8px;
            border: 1px solid #3a3a4e;
            border-bottom: none;
            margin-right: 2px;
            border-radius: 6px 6px 0 0;
            font-size: 13px;
            /* Qt 按「文字宽度 + padding」精确裁剪页签，实测仅余 2px 余量，
               字体回退时实际渲染更宽，四/五字页签末字就被切掉。
               这里用 min-width 兜出富余宽度（最长的「位图查看器」约 81px，
               min-width 与字号同比例缩放，任一缩放档位下都留得住富余）；
               窗口最小宽度改为按屏幕自适应后，极窄窗口下 8 个页签放不下时，
               Qt 会自动切换成左右滚动箭头（默认 usesScrollButtons=True）。
               ⚠️ 页签标题不要带 emoji：Qt5 在 macOS 上渲染彩色 emoji 会卡死。 */
            min-width: 132px;
        }
        QTabBar::tab:selected {
            background-color: #1e1e2e;
            color: #4fc3f7;
            border-bottom: 2px solid #4fc3f7;
        }
        QTabBar::tab:hover:!selected {
            background-color: #2a2a3e;
            color: #e0e0e0;
        }

        /* ── 分组停靠窗（含悬浮态：修复悬浮后控件外底色变白）── */
        QDockWidget {
            background-color: #1e1e2e;
            color: #e0e0e0;
            border: 1px solid #3a3a4e;
        }
        QDockWidget::title {
            background-color: #252535;
            color: #e0e0e0;
            padding: 4px 8px;
            border-bottom: 1px solid #3a3a4e;
        }
        QDockWidget::close-button, QDockWidget::float-button {
            background-color: #252535;
            border: none;
            icon-size: 13px;
        }
        QDockWidget::close-button:hover, QDockWidget::float-button:hover {
            background-color: #3a3a4e;
        }
        /* 停靠窗内容区底色（悬浮时控件与标题外的区域） */
        QDockWidget > QWidget {
            background-color: #1e1e2e;
        }

        /* ── 分割器手柄 ── */
        QSplitter::handle {
            background-color: #3a3a4e;
        }
        QSplitter::handle:horizontal {
            width: 3px;
        }
        QSplitter::handle:hover {
            background-color: #4fc3f7;
        }

        /* ── 进度条 ── */
        QProgressBar {
            border: 1px solid #3a3a4e;
            border-radius: 4px;
            text-align: center;
            background-color: #252535;
            color: #e0e0e0;
            font-size: 11px;
            min-height: 14px;
        }
        QProgressBar::chunk {
            background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #4fc3f7, stop:1 #29b6f6);
            border-radius: 3px;
        }

        /* ── 滚动条（垂直） ── */
        QScrollBar:vertical {
            background: #1e1e2e;
            width: 10px;
            border: none;
        }
        QScrollBar::handle:vertical {
            background: #3a3a4e;
            border-radius: 5px;
            min-height: 20px;
        }
        QScrollBar::handle:vertical:hover {
            background: #4fc3f7;
        }
        QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
            height: 0;
        }

        /* ── 滚动条（水平） ── */
        QScrollBar:horizontal {
            background: #1e1e2e;
            height: 10px;
            border: none;
        }
        QScrollBar::handle:horizontal {
            background: #3a3a4e;
            border-radius: 5px;
            min-width: 20px;
        }
        QScrollBar::handle:horizontal:hover {
            background: #4fc3f7;
        }
        QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
            width: 0;
        }

        /* ── 提示框 ── */
        QToolTip {
            background-color: #252535;
            color: #e0e0e0;
            border: 1px solid #4fc3f7;
            padding: 4px 8px;
            border-radius: 4px;
            font-size: 12px;
        }

        /* ── 输入框通用 ── */
        QLineEdit {
            background-color: #2a2a3e;
            color: #e0e0e0;
            border: 1px solid #3a3a4e;
            border-radius: 4px;
            padding: 4px 8px;
            font-size: 13px;
            selection-background-color: #1e3a5a;
        }
        QLineEdit:focus {
            border-color: #4fc3f7;
        }
        QLineEdit::placeholder {
            color: #666680;
        }

        /* ── 数字输入框（周期/次数等）── */
        /* 不写 QSpinBox::up-button/down-button：实测显式指定按钮底色后箭头会
           整个消失（QSS 无图片时不会画三角），只给容器配色即可 —— 箭头沿用
           原生绘制，在深色底上仍是浅色，可见。 */
        QSpinBox, QDoubleSpinBox {
            background-color: #2a2a3e;
            color: #e0e0e0;
            border: 1px solid #3a3a4e;
            border-radius: 4px;
            padding: 2px 6px;
            font-size: 13px;
            selection-background-color: #1e3a5a;
        }
        QSpinBox:focus, QDoubleSpinBox:focus {
            border-color: #4fc3f7;
        }

        /* ── 多行文本（原始报文数据编辑等）── */
        QPlainTextEdit, QTextEdit {
            background-color: #2a2a3e;
            color: #e0e0e0;
            border: 1px solid #3a3a4e;
            border-radius: 4px;
            padding: 4px 6px;
            font-size: 13px;
            selection-background-color: #1e3a5a;
        }
        QPlainTextEdit:focus, QTextEdit:focus {
            border-color: #4fc3f7;
        }

        /* ── 对话框（QInputDialog 等）── */
        /* 全局 QLabel 是浅色文字，对话框若沿用系统浅色底，提示文字会变成
           浅灰压浅灰、几乎看不清，故一并压深。 */
        QDialog {
            background-color: #1e1e2e;
        }

        /* ── 复选框（信号分组 / 信号检索视图等）── */
        QCheckBox {
            background-color: transparent;
            color: #e0e0e0;
            spacing: 5px;
            font-size: 13px;
        }
        QCheckBox::indicator {
            width: 14px;
            height: 14px;
            border: 1px solid #4a4a5e;
            border-radius: 3px;
            background-color: #2a2a3e;
        }
        QCheckBox::indicator:unchecked:hover {
            border-color: #4fc3f7;
        }
        QCheckBox::indicator:checked {
            background-color: #4fc3f7;
            border-color: #4fc3f7;
        }

        /* ── 按钮通用 ── */
        QPushButton {
            background-color: #3a3a4e;
            color: #e0e0e0;
            border: 1px solid #4a4a5e;
            border-radius: 4px;
            padding: 4px 10px;
            min-height: 24px;
            font-size: 13px;
            font-weight: 500;
        }
        QPushButton:hover {
            background-color: #4a4a5e;
            border-color: #4fc3f7;
        }
        QPushButton:pressed {
            background-color: #2a2a3e;
        }
        QPushButton:disabled {
            background-color: #2a2a3e;
            color: #555560;
            border-color: #3a3a4e;
        }

        /* ── 主要按钮 ── */
        QPushButton[class="primary"] {
            background-color: #4fc3f7;
            color: #1e1e2e;
            border: none;
            font-weight: bold;
        }
        QPushButton[class="primary"]:hover {
            background-color: #29b6f6;
        }
        QPushButton[class="primary"]:pressed {
            background-color: #0288d1;
        }
        QPushButton[class="compact"] {
            padding: 2px 8px;
            min-height: 20px;
            font-size: 12px;
        }

        /* ── 树形控件 ── */
        QTreeWidget {
            background-color: #1e1e2e;
            alternate-background-color: #252535;
            color: #e0e0e0;
            border: 1px solid #3a3a4e;
            border-radius: 4px;
            outline: none;
            font-size: 13px;
        }
        QTreeWidget::item {
            padding: 2px 5px;
        }
        QTreeWidget::item:selected {
            background-color: #1e3a5a;
            color: #4fc3f7;
        }
        QTreeWidget::item:hover {
            background-color: #2a2a4e;
        }
        QHeaderView::section {
            background-color: #2a2a3e;
            color: #4fc3f7;
            border: none;
            border-right: 1px solid #3a3a4e;
            border-bottom: 2px solid #4fc3f7;
            padding: 4px 6px;
            font-weight: bold;
            font-size: 12px;
        }
        QHeaderView::section:hover {
            background-color: #3a3a4e;
        }

        /* ── 消息框 ── */
        QMessageBox {
            background-color: #1e1e2e;
        }
        QMessageBox QLabel {
            color: #e0e0e0;
        }
    """ % UI_FONT_FAMILY)

    def __init__(self):
        super().__init__()
        # 进程内共享的 CAN 连接管理器：模拟上报/实时监控/实时报文三页共用
        self._conn_manager = CanConnectionManager(self)
        self.setWindowTitle(f"CAN 报文分析工具 v{APP_VERSION}")

        # ── 窗口尺寸自适应可用屏幕 ──
        # 原实现固定 1920x1280：在 1080p 及以下屏幕上超出屏幕被系统裁切，最小
        # 尺寸 1280x720 在 1366x768 这类小屏上又几乎等于整屏。改为按可用区域
        # 取比例，并保证最小尺寸不超过屏幕（给任务栏与窗口边框留余量）。
        screen = QApplication.primaryScreen()
        avail = screen.availableGeometry() if screen else None
        if avail is not None and avail.width() > 0 and avail.height() > 0:
            def_w = min(dp(1920), int(avail.width() * 0.92))
            def_h = min(dp(1280), int(avail.height() * 0.92))
            min_w = min(dp(1120), max(dp(720), avail.width() - dp(160)))
            min_h = min(dp(640), max(dp(460), avail.height() - dp(120)))
        else:
            def_w, def_h = dp(1920), dp(1280)
            min_w, min_h = dp(1120), dp(640)
        self.setMinimumSize(min_w, min_h)
        self.resize(def_w, def_h)

        # 居中显示
        if avail is not None:
            x = (avail.width() - def_w) // 2 + avail.x()
            y = (avail.height() - def_h) // 2 + avail.y()
            self.move(max(avail.x(), x), max(avail.y(), y))

        # 应用全局样式
        self.setStyleSheet(self._GLOBAL_QSS)

        # ── 数据状态 ──
        self._messages: list[MessageDef] = []
        self._dbc_path: str = ""
        self._excel_path: str = ""  # Excel 值描述文件路径（用于配置持久化）
        self._group_config_path: str = ""  # 分组配置文件路径（用于配置持久化）
        self._excel_value_descriptions: dict = {}  # Excel 加载的枚举值描述
        self._value_db: dict = {}  # Excel 加载的富值库（含枚举/范围/精度等）
        self._value_descriptions: dict = {}  # {sig_name: {int_val: "描述", ...}}
        self._frame_index: pd.DataFrame | None = None
        self._raw_data: np.ndarray | None = None
        self._cache = SignalCache(max_entries=100)
        self._decoded_signals: list[DecodedSignal] = []
        self._load_worker: LoadWorker | None = None
        self._decode_workers: list[DecodeWorker] = []
        # 曲线图已选信号与解码批次代次（分发驱动，替代原信号树）
        # 有序列表：顺序即列表显示顺序与右侧曲线图绘制顺序（可拖拽调整）
        self._curve_signals: list = []        # [(msg_name, sig_name)]
        self._curve_decode_gen: int = 0         # 避免过期解码批次误绘
        # 曲线图中被「眼睛」闭合（隐藏）的信号集合，仅控制是否绘制，
        # 不从 _curve_signals / _decoded_signals 中删除数据，恢复无需重新解码
        self._curve_hidden: set = set()         # {(msg_name, sig_name)}
        self._dock_positioned: bool = False     # 分组窗仅首次显示时定位一次

        self._setup_ui()
        self._setup_menu()
        self._setup_statusbar()

        # 启用拖拽支持
        self.setAcceptDrops(True)

        # 自动加载上次的 DBC 文件（启动时失败仅写状态栏，不弹窗）
        config = self._load_config()
        last_dbc = config.get("last_dbc_path", "")
        if last_dbc and os.path.exists(last_dbc):
            try:
                self._auto_load_dbc(last_dbc)
            except Exception as e:
                self._statusbar.showMessage(f"自动加载 DBC 失败: {e}")

        # 自动加载上次的 Excel 值描述文件（启动时失败仅写状态栏，不弹窗）
        last_excel = config.get("last_excel_path", "")
        if last_excel and os.path.exists(last_excel):
            try:
                self._auto_load_excel_descriptions(last_excel)
            except Exception as e:
                self._statusbar.showMessage(f"自动加载值描述 Excel 失败: {e}")

        # 自动加载上次的分组配置文件（启动时失败仅写状态栏，不弹窗）
        last_group = config.get("last_group_config_path", "")
        if last_group and os.path.exists(last_group):
            try:
                self._group_panel.load_config_from_path(last_group)
                self._group_config_path = last_group
                self._statusbar.showMessage(f"已自动加载分组配置: {last_group}")
            except Exception:
                pass

        # 恢复上次的 CAN FD 开关（仅同步 UI 与全局建链参数，不触发连接）
        try:
            self._conn_widget.set_fd_state(
                bool(config.get("can_fd", False)),
                config.get("can_fd_data_bitrate") or None,
            )
        except Exception:
            pass

        # ── 运行时分辨率 / 缩放变化自适应（修复改分辨率后鼠标点击错位）──
        self._hidpi_pending = False
        self._install_hidpi_handlers()

    # ─────────────────────────────────────────────────────────────
    # 高 DPI / 分辨率变化自适应
    # 分辨率或缩放改变后，Qt 会缓存旧的 devicePixelRatio，导致鼠标事件仍按
    # 旧比例映射，表现为点击位置整体错位。此处监听系统变化并强制刷新窗口缩放比例。
    # ─────────────────────────────────────────────────────────────
    def _install_hidpi_handlers(self):
        app = QApplication.instance()
        screen = QApplication.primaryScreen()
        if screen is not None:
            screen.logicalDotsPerInchChanged.connect(self._on_dpi_changed)
        if app is not None:
            app.primaryScreenChanged.connect(self._on_primary_screen_changed)

    def _on_dpi_changed(self, _dpi):
        self._schedule_hidpi_refresh()

    def _on_primary_screen_changed(self, screen):
        if screen is not None:
            try:
                screen.logicalDotsPerInchChanged.connect(self._on_dpi_changed)
            except Exception:
                pass
        self._schedule_hidpi_refresh()

    def _schedule_hidpi_refresh(self):
        if self._hidpi_pending:
            return
        self._hidpi_pending = True
        QTimer.singleShot(120, self._refresh_hidpi)

    def _refresh_hidpi(self):
        """重建平台窗口以重新读取当前缩放比例，修复改分辨率/缩放后的点击错位。"""
        self._hidpi_pending = False
        wh = self.windowHandle()
        if wh is not None:
            # 尽力触发 Qt 的屏幕变更事件（ScreenChangeInternal=2462）刷新缓存比例
            try:
                QApplication.postEvent(wh, QEvent(2462))
            except Exception:
                pass
        # 隐藏后再重建窗口是可靠刷新 devicePixelRatio 的方式，保留窗口状态与位置
        state = self.windowState()
        geo = self.geometry()
        self.hide()
        QTimer.singleShot(0, lambda: self._restore_after_hidpi(state, geo))

    def _restore_after_hidpi(self, state, geo):
        self.setGeometry(geo)
        self.show()
        self.setWindowState(state)
        self.updateGeometry()

    def _setup_ui(self):
        """构建主界面布局：Tab 页（曲线图 / 报文表格 / 模拟上报信号 /
        实时监控 / 位图查看器）+ 可停靠悬浮的「信号分组」窗
        """
        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QHBoxLayout(central)
        main_layout.setContentsMargins(0, 0, 0, 0)

        # ── Tab 页（唯一的顶层内容）──
        self._tabs = QTabWidget()

        # ─── Tab 1: 曲线图 — 左侧已选信号区；右侧图表 ───
        chart_tab = QWidget()
        chart_layout = QHBoxLayout(chart_tab)
        chart_layout.setContentsMargins(dp(4), dp(4), dp(4), dp(4))

        chart_splitter = QSplitter(Qt.Orientation.Horizontal)

        # 左侧列：已选信号显示区（由「信号分组」窗分发添加，可删除）
        left_col = QWidget()
        left_layout = QVBoxLayout(left_col)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(dp(6))

        sel_label = QLabel("已选信号（点行首图标显隐 · 长按 ⋮⋮ 排序）:")
        sel_label.setStyleSheet("color: #9090a0; font-weight: 500;")
        sel_label.setToolTip(
            "点击行首眼睛图标：睁开=显示该曲线，闭眼=隐藏该曲线；\n"
            "长按行右侧 ⋮⋮ 把手拖动可调整顺序；\n"
            "选中后按 Delete 或「移除选中」可删除"
        )
        left_layout.addWidget(sel_label)

        # 支持长按行右侧把手拖拽调整顺序（顺序同步到右侧曲线图绘制顺序）
        self._selected_list = DragReorderListWidget()
        self._selected_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._selected_list.setAlternatingRowColors(True)
        self._selected_list.setToolTip(
            "点击行首眼睛图标可显示/隐藏对应曲线（数据保留，不重新解码）；\n"
            "长按行右侧 ⋮⋮ 把手并拖动可调整信号顺序；\n"
            "右侧曲线图按此列表顺序绘制与显示"
        )
        self._selected_list.orderChanged.connect(self._on_curve_order_changed)
        # 行首眼睛图标：本页专属能力（实时监控页 / 信号分组面板不开启）
        self._selected_list.set_eye_icons_enabled(True)
        self._selected_list.eyeToggled.connect(self._on_curve_eye_toggled)
        left_layout.addWidget(self._selected_list, stretch=1)

        # Delete 键移除选中的已选信号（等价于「移除选中」按钮）
        self._del_filter = DelKeyFilter(self._selected_list, self._remove_selected_signals)

        # 操作按钮合并为一行（原「移除选中/清空」占一行、「绘制」再占一行的写法
        # 在窄列里白费两行高度）：移除选中 -> 清空 -> 绘制（主操作，靠右）。
        sel_btn_bar = QHBoxLayout()
        sel_btn_bar.setSpacing(dp(4))

        self._remove_sel_btn = QPushButton("移除选中")
        self._remove_sel_btn.setProperty("class", "compact")
        self._remove_sel_btn.setToolTip("从已选列表中移除（取消信号树中的勾选）")
        self._remove_sel_btn.clicked.connect(self._remove_selected_signals)
        sel_btn_bar.addWidget(self._remove_sel_btn)

        self._clear_sel_btn = QPushButton("清空")
        self._clear_sel_btn.setProperty("class", "compact")
        self._clear_sel_btn.setToolTip("清空所有已选信号")
        self._clear_sel_btn.clicked.connect(self._clear_selected_signals)
        sel_btn_bar.addWidget(self._clear_sel_btn)

        # 绘制按钮：对当前已选信号重新解码并绘图
        self._plot_btn = QPushButton("绘制")
        self._plot_btn.setProperty("class", "primary")
        self._plot_btn.setToolTip("对当前已选信号重新解码并绘制曲线")
        self._plot_btn.clicked.connect(self._decode_and_plot_curve)
        sel_btn_bar.addWidget(self._plot_btn)
        left_layout.addLayout(sel_btn_bar)

        chart_splitter.addWidget(left_col)

        # 右侧：图表
        self._plot_widget = PlotWidget()
        chart_splitter.addWidget(self._plot_widget)
        chart_splitter.setStretchFactor(0, 1)
        chart_splitter.setStretchFactor(1, 3)
        chart_splitter.setSizes([dp(300), dp(900)])

        chart_layout.addWidget(chart_splitter)
        # ─── Tab 1: 连接状态 ───
        self._conn_widget = ConnectionStatusWidget()
        self._tabs.addTab(self._conn_widget, "连接状态")

        self._tabs.addTab(chart_tab, "曲线图")

        # ─── Tab 3: 报文表格 ───
        self._message_table = MessageTableWidget()
        self._tabs.addTab(self._message_table, "报文表格")

        # ─── Tab 4: 模拟上报 ───
        self._sim_widget = SignalSimWidget()
        self._tabs.addTab(self._sim_widget, "模拟上报")

        # ─── Tab 5: 实时监控 ───
        self._monitor_widget = RealtimeMonitorWidget()
        self._tabs.addTab(self._monitor_widget, "实时监控")

        # ─── Tab 6: 实时报文 ───
        self._realtime_msg_widget = RealtimeMessageWidget()
        self._tabs.addTab(self._realtime_msg_widget, "实时报文")

        # ─── Tab 7: 报文回放 ───
        self._replay_widget = ReplayWidget()
        self._tabs.addTab(self._replay_widget, "报文回放")

        # ─── Tab 8: 位图查看器 ───
        self._bit_layout = BitLayoutView()
        self._tabs.addTab(self._bit_layout, "位图查看器")

        # ─── Tab 9: 诊断功能（UDS 自动诊断流程 / 流程分组 / 种子密钥）───
        self._diag_widget = DiagWidget()
        self._tabs.addTab(self._diag_widget, "诊断功能")

        # 共享连接管理器注入三页（模拟上报/实时监控/实时报文）+ 连接状态页
        self._conn_widget.set_connection_manager(self._conn_manager)
        self._sim_widget.set_connection_manager(self._conn_manager)
        self._monitor_widget.set_connection_manager(self._conn_manager)
        self._realtime_msg_widget.set_connection_manager(self._conn_manager)
        self._replay_widget.set_connection_manager(self._conn_manager)
        self._diag_widget.set_connection_manager(self._conn_manager)
        # 拖到回放页的 .blf/.asc 同时作为待分析报文载入分析页
        # （.log/.csv 分析页不支持，只在回放页使用）
        self._replay_widget.file_dropped.connect(self._load_log_file)

        # 连接状态页信号接线
        self._conn_widget.dbc_load_requested.connect(self._load_dbc)
        self._conn_widget.excel_load_requested.connect(self._load_excel_descriptions)
        self._conn_widget.log_load_requested.connect(self._load_log)
        self._conn_widget.connection_changed.connect(self._on_connection_changed)
        # 初始把连接页的设备类型/通道/波特率推送给各硬件页（不触发连接）
        self._on_connection_changed(
            self._conn_widget.get_interface_type(),
            self._conn_widget.get_channel(),
            self._conn_widget.get_bitrate(),
            False,
        )

        main_layout.addWidget(self._tabs)

        # ─── 两个停靠窗：信号分组 + 信号检索（可悬浮 / 关闭 / 重新打开）───
        self._setup_docks()

    def _setup_docks(self):
        """创建两个可停靠视图：信号分组 + 信号检索（原分组窗内的搜索树独立出来）。"""
        # ── 信号分组视图 ──
        self._group_panel = SignalGroupPanel()
        self._group_panel.config_saved.connect(self._on_group_config_saved)
        self._group_panel.dispatch_requested.connect(self._on_dispatch)
        self._group_panel.replace_dispatch_requested.connect(
            self._on_replace_dispatch
        )
        self._group_dock = QDockWidget("信号分组", self)
        self._group_dock.setWidget(self._group_panel)
        self._group_dock.setFeatures(
            QDockWidget.DockWidgetFeature.DockWidgetFloatable
            | QDockWidget.DockWidgetFeature.DockWidgetMovable
            | QDockWidget.DockWidgetFeature.DockWidgetClosable
        )
        self._group_dock.setAllowedAreas(Qt.DockWidgetArea.AllDockWidgetAreas)

        # ── 信号检索视图（独立停靠窗，与信号分组联动）──
        self._search_panel = SignalTreeWidget()
        self._search_panel.dispatch_requested.connect(self._on_dispatch)
        self._search_panel.add_to_group_requested.connect(self._group_panel.add_signals)
        self._search_dock = QDockWidget("信号检索", self)
        self._search_dock.setWidget(self._search_panel)
        self._search_dock.setFeatures(
            QDockWidget.DockWidgetFeature.DockWidgetFloatable
            | QDockWidget.DockWidgetFeature.DockWidgetMovable
            | QDockWidget.DockWidgetFeature.DockWidgetClosable
        )
        self._search_dock.setAllowedAreas(Qt.DockWidgetArea.AllDockWidgetAreas)

        # 初始纵向堆叠停靠在左侧（构造期保持停靠，依附主窗口，避免闪现）。
        # 顺序固定为「信号检索在上、信号分组在下」，与浮动后的顺序保持一致。
        # 首次显示后在 showEvent 中由 _position_docks 浮出到主窗口左侧外部。
        self._stack_docks_left()

    def _setup_menu(self):
        """构建菜单栏"""
        menubar = self.menuBar()

        # ── 文件菜单 ──
        file_menu = menubar.addMenu("文件(&F)")

        load_dbc = QAction("加载 DBC...", self)
        load_dbc.setShortcut("Ctrl+D")
        load_dbc.setStatusTip("加载 DBC 数据库文件")
        load_dbc.triggered.connect(self._load_dbc)
        file_menu.addAction(load_dbc)

        load_log = QAction("加载日志 (BLF/ASC)...", self)
        load_log.setShortcut("Ctrl+L")
        load_log.setStatusTip("加载 BLF 或 ASC 格式的 CAN 日志文件")
        load_log.triggered.connect(self._load_log)
        file_menu.addAction(load_log)

        load_excel = QAction("加载值描述 Excel...", self)
        load_excel.setStatusTip("加载信号值描述 Excel 文件（补充 DBC 值描述）")
        load_excel.triggered.connect(self._load_excel_descriptions)
        file_menu.addAction(load_excel)

        file_menu.addSeparator()

        export_chart = QAction("导出图表图片...", self)
        export_chart.setShortcut("Ctrl+E")
        export_chart.setStatusTip("将当前曲线图导出为 PNG/SVG 图片")
        export_chart.triggered.connect(self._export_chart)
        file_menu.addAction(export_chart)

        export_data = QAction("导出信号数据...", self)
        export_data.setStatusTip("将已解码的信号数据导出为 CSV/Excel")
        export_data.triggered.connect(self._export_signal_data)
        file_menu.addAction(export_data)

        file_menu.addSeparator()

        quit_action = QAction("退出", self)
        quit_action.setShortcut("Ctrl+Q")
        quit_action.setStatusTip("退出应用程序")
        quit_action.triggered.connect(self.close)
        file_menu.addAction(quit_action)

        # ── 视图菜单 ──
        view_menu = menubar.addMenu("视图(&V)")
        view_menu.addAction(self._group_dock.toggleViewAction())
        view_menu.addAction(self._search_dock.toggleViewAction())

        # ── 帮助菜单 ──
        help_menu = menubar.addMenu("帮助(&H)")
        about_action = QAction("关于(&A)", self)
        about_action.setStatusTip("查看软件版本及依赖信息")
        about_action.triggered.connect(self._show_about)
        help_menu.addAction(about_action)

    def _setup_statusbar(self):
        """构建状态栏，含进度条"""
        self._statusbar = QStatusBar()
        self.setStatusBar(self._statusbar)

        self._progress_bar = QProgressBar()
        self._progress_bar.setVisible(False)
        self._progress_bar.setMaximumWidth(200)
        self._progress_bar.setTextVisible(True)
        self._statusbar.addPermanentWidget(self._progress_bar)

        self._statusbar.showMessage("就绪 — 请加载 DBC 和日志文件")

    # ═══════════════════════ 文件加载 ═══════════════════════

    def _load_dbc(self):
        """加载 DBC 文件并更新所有依赖组件"""
        path, _ = QFileDialog.getOpenFileName(
            self, "选择 DBC 文件", "", "DBC Files (*.dbc);;All Files (*)"
        )
        if not path:
            return

        try:
            self._messages = parse_dbc(path)
            self._dbc_path = path

            # 通知各子组件
            self._bit_layout.load_messages(self._messages)
            self._group_panel.set_messages(self._messages)
            self._search_panel.load_messages(self._messages)
            # 实时监控 / 模拟上报页同步报文定义与 DBC 路径
            self._monitor_widget.set_messages(self._messages)
            self._monitor_widget.set_dbc_path(path)
            self._sim_widget.set_messages(self._messages)
            self._sim_widget.set_dbc_path(path)
            # 同步 Excel 矩阵值库（若已加载），使模拟值下拉立即可用
            self._sim_widget.set_value_db(getattr(self, "_value_db", {}))
            # 报文回放页同步 DBC（用于 ID 列表显示报文名）
            self._replay_widget.set_dbc_path(path)
            # 实时报文页 / 连接状态页同步
            self._realtime_msg_widget.set_dbc_path(path)
            self._conn_widget.set_dbc_path(path)
            # Bug 2 修复：通知报文表格更新 DBC 数据库，
            # 否则先加载日志再加载 DBC 时，表格的 _db 仍为 None
            self._message_table.update_dbc(path)

            total_sigs = sum(len(m.signals) for m in self._messages)
            # 提取 DBC 值描述并传递给绘图组件
            self._build_value_descriptions()
            self._statusbar.showMessage(
                f"DBC 加载完成: {len(self._messages)} 个报文, {total_sigs} 个信号"
            )
            # 保存配置以记住本次加载的 DBC 路径
            self._save_config()
        except Exception as e:
            QMessageBox.critical(self, "DBC 加载失败", str(e))

    def _build_value_descriptions(self):
        """构建值描述：DBC 优先，Excel 补充"""
        desc = {}

        # 先从 Excel 加载（作为基础）
        if self._excel_value_descriptions:
            for sig_name, values in self._excel_value_descriptions.items():
                desc[sig_name] = dict(values)

        # DBC 值描述覆盖 Excel（DBC 优先）
        # 注意：cantools 42 的 signal.choices 值是 NamedSignalValue(str 子类)，
        # 需转成普通 str，避免下游 setText/格式化时依赖其子类特性。
        for msg in self._messages:
            for sig in msg.signals:
                if sig.choices:
                    desc[sig.name] = {int(k): str(v)
                                      for k, v in sig.choices.items()}

        self._value_descriptions = desc
        self._plot_widget.set_value_descriptions(desc)
        self._monitor_widget.set_value_descriptions(desc)
        self._realtime_msg_widget.set_value_descriptions(desc)
        self._message_table.set_value_descriptions(desc)
        # 同步 Excel 值描述到位图查看器
        self._bit_layout.set_value_descriptions(self._excel_value_descriptions)

    def _load_log(self):
        """通过文件对话框选择并异步加载日志文件"""
        path, _ = QFileDialog.getOpenFileName(
            self, "选择日志文件", "",
            "CAN Log Files (*.blf *.asc);;BLF Files (*.blf);;ASC Files (*.asc);;All Files (*)"
        )
        if not path:
            return
        self._load_log_file(path)

    def _load_log_file(self, path: str):
        """异步加载指定路径的日志文件（可被拖放复用）"""
        self._conn_widget.set_log_path(path)
        # 同一份日志同时注入回放页，使「拖进应用」的报文既成为待分析报文，
        # 也成为可回放报文；用户仍可在回放页用「选择文件」另选一份覆盖。
        # 回放页内部按路径去重，重复调用不会二次解析（拖到回放页时事件
        # 会回调到这里，而回放页已自行加载过一次）。
        try:
            self._replay_widget.load_file(path)
        except Exception:  # noqa: BLE001 — 回放页异常不应阻断分析页加载
            pass
        # 清空旧数据和缓存
        self._cache.clear()
        self._decoded_signals.clear()

        self._progress_bar.setVisible(True)
        self._progress_bar.setValue(0)
        self._statusbar.showMessage(f"正在加载 {path} ...")

        self._load_worker = LoadWorker(path)
        self._load_worker.progress.connect(self._on_load_progress)
        self._load_worker.finished.connect(self._on_load_finished)
        self._load_worker.error.connect(self._on_load_error)
        self._load_worker.start()

    def _on_load_progress(self, percent: int):
        """日志加载进度回调"""
        self._progress_bar.setValue(percent)

    def _on_load_finished(self, frame_index, raw_data, byte_change=None):
        """日志加载完成回调"""
        self._frame_index = frame_index
        self._raw_data = raw_data
        self._progress_bar.setVisible(False)

        num_frames = len(frame_index)
        t_start = frame_index["timestamp"].iloc[0] if num_frames > 0 else 0
        t_end = frame_index["timestamp"].iloc[-1] if num_frames > 0 else 0

        self._message_table.set_data(
            frame_index, raw_data, self._messages, self._dbc_path, byte_change
        )

        self._statusbar.showMessage(
            f"日志加载完成: {num_frames} 帧, "
            f"时间范围 {t_start:.3f}s ~ {t_end:.3f}s"
        )

    def _on_load_error(self, error_msg: str):
        """日志加载失败回调"""
        self._progress_bar.setVisible(False)
        QMessageBox.critical(self, "日志加载失败", error_msg)

    # ═══════════════════════ 信号勾选与绘图 ═══════════════════════

    def _on_dispatch(self, target: str, signals: list):
        """信号分组窗分发按钮回调：把信号送到对应目标页（曲线图/实时监控/模拟上报）"""
        if target == "curve":
            self._add_curve_signals(signals)
            self._tabs.setCurrentIndex(1)  # 跳转到曲线图
        elif target == "monitor":
            self._monitor_widget.add_selected_signals(signals)
            self._tabs.setCurrentIndex(4)  # 跳转到实时监控
        elif target == "sim":
            self._sim_widget.add_selected_signals(signals)
            self._tabs.setCurrentIndex(3)  # 跳转到模拟上报

    def _on_replace_dispatch(self, target: str, signals: list):
        """「替换」模式分发：先用整组信号清空目标页已选信号，再填入该组信号。

        与 _on_dispatch 的区别仅在目标页是否先清空：replace 语义要求目标页的
        已选信号被整组信号「替换」掉，而不是追加，避免多次分发后残留旧信号。
        """
        if target == "curve":
            # 清空已选列表 + 眼睛隐藏状态，并丢弃旧的解码结果：
            # 否则拖动排序 / 切显隐时 _replot_by_curve_order 会用陈旧缓存
            # 把已不在列表里的信号重新画回来。
            self._curve_signals.clear()
            self._curve_hidden.clear()
            self._decoded_signals.clear()
            self._refresh_curve_list()
            self._sync_curve_visibility()
            # 顺带清掉画布上的旧曲线：只清列表会让「旧曲线还在、列表已换」看起来
            # 像替换没生效；新曲线仍由用户点「绘制」触发（与原交互一致）。
            plot = getattr(self, "_plot_widget", None)
            if plot is not None:
                plot.plot_signals([])
            self._add_curve_signals(signals)
            self._tabs.setCurrentIndex(1)
        elif target == "monitor":
            self._monitor_widget.clear_selected_signals()
            self._monitor_widget.add_selected_signals(signals)
            self._tabs.setCurrentIndex(4)
        elif target == "sim":
            self._sim_widget.clear_selected_signals()
            self._sim_widget.add_selected_signals(signals)
            self._tabs.setCurrentIndex(3)

    def _add_curve_signals(self, signals: list):
        """把分发的信号按加入顺序追加到曲线图已选列表（去重）；
        不自动绘制，绘制由用户点击「绘制」按钮触发"""
        added = False
        for msg_name, sig_name in signals:
            if (msg_name, sig_name) not in self._curve_signals:
                self._curve_signals.append((msg_name, sig_name))
                added = True
        if added:
            self._refresh_curve_list()

    def _refresh_curve_list(self):
        """刷新曲线图「已选信号」列表（按 _curve_signals 顺序显示，
        顺序即右侧曲线图绘制顺序；行首眼睛状态按 _curve_hidden 回填）"""
        self._selected_list.blockSignals(True)
        self._selected_list.clear()
        for msg_name, sig_name in self._curve_signals:
            item = QListWidgetItem(f"{sig_name}  ({msg_name})")
            set_payload(item, (msg_name, sig_name))
            set_eye_visible(item, (msg_name, sig_name) not in self._curve_hidden)
            self._selected_list.addItem(item)
        self._selected_list.blockSignals(False)

    def _on_curve_eye_toggled(self, row: int, visible: bool):
        """已选信号列表眼睛图标点击回调：睁开显示 / 闭合隐藏对应曲线。

        只改隐藏集合并重绘：解码结果仍缓存在 _decoded_signals，因此切显隐
        不会触发重新解码，点一下立即生效。
        """
        item = self._selected_list.item(row)
        if item is None:
            return
        key = get_payload(item)
        if key is None:
            return
        key = tuple(key)
        if visible:
            self._curve_hidden.discard(key)
        else:
            self._curve_hidden.add(key)
        self._sync_curve_visibility()
        self._statusbar.showMessage(
            f"{'显示' if visible else '隐藏'}信号: {key[1]}"
        )

    def _sync_curve_visibility(self):
        """把「眼睛」隐藏状态同步到曲线图（仅控制是否绘制，不删数据）"""
        plot = getattr(self, "_plot_widget", None)
        if plot is not None:
            plot.set_hidden_signals(self._curve_hidden)

    def _remove_selected_signals(self):
        """从已选列表中移除选中项（顺带清理其隐藏状态）"""
        for item in self._selected_list.selectedItems():
            key = get_payload(item)
            if key is None:
                continue
            self._curve_signals.remove(key)
            self._curve_hidden.discard(tuple(key))
        self._refresh_curve_list()
        self._sync_curve_visibility()

    def _clear_selected_signals(self):
        """清空所有已选信号（隐藏状态一并清空）"""
        self._curve_signals.clear()
        self._curve_hidden.clear()
        self._refresh_curve_list()
        self._sync_curve_visibility()

    def _decode_and_plot_curve(self):
        """对曲线图已选信号解码并绘图（加入即绘图 / 点击「绘制」）"""
        signals = list(self._curve_signals)  # 按列表顺序（即显示顺序）解码
        if not signals:
            return
        if not self._dbc_path:
            QMessageBox.warning(self, "提示", "请先加载 DBC 文件")
            return
        if self._frame_index is None:
            QMessageBox.warning(self, "提示", "请先加载日志文件")
            return
        self._curve_decode_gen += 1
        gen = self._curve_decode_gen
        self._decoded_signals.clear()
        self._statusbar.showMessage(f"正在解码 {len(signals)} 个信号...")
        self._plot_widget.show_loading(f"正在解码 {len(signals)} 个信号…")
        for msg_name, sig_name in signals:
            worker = DecodeWorker(
                self._dbc_path, msg_name, sig_name,
                self._frame_index, self._raw_data, self._cache,
            )
            worker.finished.connect(
                lambda ds, g=gen: self._on_curve_decode_finished(ds, g)
            )
            worker.error.connect(
                lambda e: (self._plot_widget.hide_loading(),
                           QMessageBox.warning(self, "解码错误", e))
            )
            worker.start()
            self._decode_workers.append(worker)

    def _on_curve_decode_finished(self, decoded_signal: DecodedSignal, gen: int):
        """曲线图信号解码完成回调（带批次代次，避免过期批次误绘）"""
        if gen != self._curve_decode_gen:
            return
        self._decoded_signals.append(decoded_signal)
        if len(self._decoded_signals) >= len(self._curve_signals):
            # 各信号解码完成顺序不定：按已选列表顺序重排后再绘制
            self._replot_by_curve_order()
            self._plot_widget.hide_loading()
            self._tabs.setCurrentIndex(1)
            self._statusbar.showMessage(
                f"绘图完成: {len(self._decoded_signals)} 个信号"
            )

    def _on_curve_order_changed(self):
        """已选信号列表拖拽排序回调：同步顺序，并按新顺序重绘曲线。

        解码结果已缓存于 _decoded_signals，重排后直接重绘，无需重新解码。
        """
        order = []
        for i in range(self._selected_list.count()):
            data = get_payload(self._selected_list.item(i))
            if data is not None:
                order.append(tuple(data))
        self._curve_signals = order
        if self._decoded_signals:
            self._replot_by_curve_order()

    def _replot_by_curve_order(self):
        """按 _curve_signals 顺序重排已解码信号并重绘右侧曲线图"""
        order = {key: i for i, key in enumerate(self._curve_signals)}
        self._decoded_signals.sort(
            key=lambda ds: order.get((ds.msg_name, ds.sig_name), len(order))
        )
        self._plot_widget.plot_signals(self._decoded_signals)

    def _on_connection_changed(self, interface_type: str, channel: str,
                               bitrate: int, connected: bool):
        """连接状态页设备类型/通道/波特率/连接状态变化：推送给各硬件页。

        - 配置始终下发给三页（模拟上报/实时监控/实时报文），三页共用进程内
          唯一一条总线（由 CanConnectionManager 持有），避免 PEAK 同一通道
          进程内重复 Initialize 失败（"A PCAN Channel has not been initialized yet"）。
        - 断开时统一停止三页的收/发；连接状态页「断开 CAN」会先发此信号，
          再由管理器真正 shutdown 共享总线。
        """
        self._monitor_widget.set_connection(interface_type, channel, bitrate)
        self._sim_widget.set_connection(interface_type, channel, bitrate)
        self._realtime_msg_widget.set_connection(interface_type, channel, bitrate)
        self._replay_widget.set_connection(interface_type, channel, bitrate)
        self._diag_widget.set_connection(interface_type, channel, bitrate)
        if not connected:
            # 停止三页的收/发，避免共享总线被关闭时仍有线程在用
            try:
                self._sim_widget.stop()
            except Exception:  # noqa: BLE001
                pass
            try:
                self._replay_widget.stop()
            except Exception:  # noqa: BLE001
                pass
            try:
                self._monitor_widget.stop()
            except Exception:  # noqa: BLE001
                pass
            try:
                self._realtime_msg_widget.stop_capture()
            except Exception:  # noqa: BLE001
                pass
            try:
                self._diag_widget.stop()
            except Exception:  # noqa: BLE001
                pass

    def _stack_docks_left(self):
        """把两个停靠窗按「信号检索在上、信号分组在下」纵向堆叠到左侧停靠区。

        高度按 1:1 均分；横向列宽按窗口宽度约 26% 设定（夹在 300~520px 设计基准
        值之间）。原实现不控制列宽，列宽由面板 minimumSizeHint 决定（实测分组
        面板曾达 706px），等于白白吃掉主窗口三分之一内容宽度。
        """
        self._search_dock.setFloating(False)
        self._group_dock.setFloating(False)
        self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, self._search_dock)
        self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, self._group_dock)
        # splitDockWidget(first, second, Vertical) => first 在上、second 在下
        self.splitDockWidget(self._search_dock, self._group_dock, Qt.Orientation.Vertical)
        try:
            self.resizeDocks(
                [self._search_dock, self._group_dock], [1, 1], Qt.Orientation.Vertical
            )
            col_w = self._docked_column_width()
            self.resizeDocks(
                [self._search_dock, self._group_dock], [col_w, col_w], Qt.Orientation.Horizontal
            )
        except (AttributeError, TypeError):  # Qt < 5.6 兜底
            pass

    def _docked_column_width(self) -> int:
        """停靠在主窗口左侧栏时的列宽：窗口宽度的 26%，夹在 300~520px 之间。

        面板内部布局已做紧凑化与响应式处理（窄列时信号检索自动改为上下堆叠），
        因此这里可以放心把列宽压下来，给右侧内容区留出足够宽度。
        """
        w = int(self.width() * 0.26)
        return max(dp(300), min(dp(520), w))

    def _dock_column_width(self) -> int:
        """浮动列宽：取两个面板的建议宽度上限。

        不能用 self._group_dock.width()：此刻两窗还挤在左侧停靠区内，
        宽度远小于面板实际所需（实测分组面板 minimumSizeHint 宽达 706px），
        用它定位会让两个浮动窗严重重叠 / 位置错乱。
        """
        def _need(panel) -> int:
            return max(panel.sizeHint().width(), panel.minimumSizeHint().width())

        # 上限 560：面板建议宽度可能很大（多个按钮/下拉框），浮动列不能无限撑开
        return int(
            min(
                max(_need(self._group_panel), _need(self._search_panel), dp(340)),
                dp(560),
            )
        )

    def _position_docks(self):
        """将两个停靠窗浮动到主窗口左侧外部，纵向堆叠：
        「信号检索」在上、「信号分组」在下；左侧空间不足则停靠回左侧并
        纵向堆叠（顺序同样是检索在上），保证两个视图都可见且顺序一致。"""
        screen = QApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        col_w = self._dock_column_width()
        gap = dp(12)
        x = self.x() - col_w - gap
        if x < avail.x():
            # 左侧放不下整列，停靠回左侧并纵向堆叠
            self._stack_docks_left()
            return
        total_h = max(dp(480), int(avail.height() * 0.90))
        # 「信号检索」是主要工作区，纵向分到 55%（原为 1:1 均分）
        gh = (total_h - gap) * 55 // 100
        sh = total_h - gap - gh
        y = max(avail.y(), self.y())
        # 检索在上
        self._search_dock.setFloating(True)
        self._search_dock.resize(col_w, gh)
        self._search_dock.move(x, y)
        # 分组在下
        self._group_dock.setFloating(True)
        self._group_dock.resize(col_w, sh)
        self._group_dock.move(x, y + gh + gap)

    def showEvent(self, event):
        super().showEvent(event)
        # 仅首次显示后将分组窗尝试浮动到左侧外部
        if not self._dock_positioned:
            self._dock_positioned = True
            self._position_docks()

    def _on_group_config_saved(self, path: str):
        """分组配置保存回调：记住路径以便下次启动时自动加载"""
        self._group_config_path = path
        self._save_config()

    # ═══════════════════════ 导出 ═══════════════════════

    def _export_chart(self):
        """导出当前曲线图为图片"""
        path, _ = QFileDialog.getSaveFileName(
            self, "导出图表", "", "PNG (*.png);;SVG (*.svg)"
        )
        if path:
            export_chart_image(self._plot_widget.get_figure(), path)
            self._statusbar.showMessage(f"图表已导出: {path}")

    def _export_signal_data(self):
        """导出已解码的信号数据"""
        if not self._decoded_signals:
            QMessageBox.information(self, "提示", "请先解码信号")
            return

        path, _ = QFileDialog.getSaveFileName(
            self, "导出信号数据", "", "CSV (*.csv);;Excel (*.xlsx)"
        )
        if path:
            export_signal_data(self._decoded_signals, path)
            self._statusbar.showMessage(f"数据已导出: {path}")

    # ═══════════════════════ 配置持久化 ═══════════════════════

    def _load_config(self) -> dict:
        """加载配置文件"""
        try:
            if os.path.exists(CONFIG_PATH):
                with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                    return json.load(f)
        except Exception:
            pass
        return {}

    def _save_config(self):
        """保存配置（记录上次加载的 DBC、Excel 和分组配置路径）"""
        config = self._load_config()
        if self._dbc_path:
            config["last_dbc_path"] = self._dbc_path
        if self._excel_path:
            config["last_excel_path"] = self._excel_path
        if self._group_config_path:
            config["last_group_config_path"] = self._group_config_path
        try:
            config["can_fd"] = self._conn_widget.get_fd_enabled()
            config["can_fd_data_bitrate"] = self._conn_widget.get_data_bitrate()
        except Exception:
            pass
        try:
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(config, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _auto_load_dbc(self, path: str):
        """自动加载 DBC 文件（启动时或拖放时）。

        失败时抛出异常，由调用方决定展示方式（状态栏或弹窗）。
        """
        self._messages = parse_dbc(path)
        self._dbc_path = path
        self._bit_layout.load_messages(self._messages)
        self._group_panel.set_messages(self._messages)
        self._search_panel.load_messages(self._messages)
        # 实时监控 / 模拟上报页同步报文定义与 DBC 路径
        self._monitor_widget.set_messages(self._messages)
        self._monitor_widget.set_dbc_path(path)
        self._sim_widget.set_messages(self._messages)
        self._sim_widget.set_dbc_path(path)
        # 同步 Excel 矩阵值库（若已加载），使模拟值下拉立即可用
        self._sim_widget.set_value_db(getattr(self, "_value_db", {}))
        # 报文回放页同步 DBC（用于 ID 列表显示报文名）
        self._replay_widget.set_dbc_path(path)
        # 实时报文页 / 连接状态页同步
        self._realtime_msg_widget.set_dbc_path(path)
        self._conn_widget.set_dbc_path(path)
        # Bug 2 修复：通知报文表格更新 DBC 数据库
        self._message_table.update_dbc(path)
        self._build_value_descriptions()
        self._statusbar.showMessage(f"已自动加载 DBC: {path}")

    def _load_excel_descriptions(self):
        """通过文件对话框加载值描述 Excel 文件"""
        path, _ = QFileDialog.getOpenFileName(
            self, "选择值描述 Excel 文件", "",
            "Excel Files (*.xlsx *.xls);;All Files (*)"
        )
        if not path:
            return
        try:
            self._do_load_excel_descriptions(path)
        except Exception as e:
            QMessageBox.critical(self, "加载失败", str(e))

    def _auto_load_excel_descriptions(self, path: str):
        """自动加载 Excel 值描述文件（启动时或拖放时）"""
        self._do_load_excel_descriptions(path, auto=True)

    def _do_load_excel_descriptions(self, path: str, auto: bool = False):
        """实际执行 Excel 值描述加载的逻辑。

        Args:
            path: Excel 文件路径
            auto: True 表示自动加载（启动时），False 表示用户手动操作。
                  当 auto=True 且失败时仍会抛出异常，由调用方处理展示。
        """
        self._value_db = load_signal_value_db(path)
        # 兼容曲线/监控页：仅取枚举部分
        self._excel_value_descriptions = {
            n: dict(i.raw_choices) for n, i in self._value_db.items()
        }
        self._excel_path = path
        self._conn_widget.set_excel_path(path)
        self._build_value_descriptions()
        # 把富值库喂给模拟上报页（枚举下拉 + 范围边界 mock 立即可见）
        self._sim_widget.set_value_db(self._value_db)
        count = sum(len(v) for v in self._excel_value_descriptions.values())
        prefix = "已自动加载" if auto else "加载完成"
        self._statusbar.showMessage(
            f"值描述{prefix}: {len(self._excel_value_descriptions)} 个信号, {count} 个描述"
        )
        # 保存配置以记住本次加载的 Excel 路径
        self._save_config()

    # ═══════════════════════ 关于对话框 ═══════════════════════

    def _show_about(self):
        """显示关于对话框"""
        about_text = f"""
        <h2>CAN 报文分析工具</h2>
        <p><b>版本:</b> {APP_VERSION}</p>
        <p><b>作者:</b> laizhenxin</p>
        <p><b>邮箱:</b> lzxDchaser@126.com</p>
        <hr>
        <p>一款类似 Vector CANoe 的车载 CAN 报文分析桌面工具。</p>
        <p><b>主要功能:</b></p>
        <ul>
            <li>DBC 文件解析与信号浏览</li>
            <li>BLF/ASC 日志文件加载</li>
            <li>多信号时间曲线绘制（缩放 / 平移 / 悬停高亮 / 时间差标记与自动捕捉）</li>
            <li>信号分组管理与配置保存/加载</li>
            <li>原始报文查看与解码（报文表格多 ID 筛选、实时报文筛选）</li>
            <li>DBC 位图可视化（Intel/Motorola）</li>
            <li>图表/数据导出</li>
        </ul>
        <p><b>Python 依赖包:</b></p>
        <ul>
            <li>PyQt6 — GUI 框架</li>
            <li>matplotlib — 图表绘制</li>
            <li>cantools — DBC 解析</li>
            <li>python-can — CAN 日志读取</li>
            <li>pandas — 数据处理</li>
            <li>numpy — 数值计算</li>
            <li>openpyxl — Excel .xlsx 文件读写</li>
            <li>xlrd — Excel .xls/.xlsx 文件读取</li>
            <li>lxml — HTML 表格解析（用于伪装为 .xls 的 HTML 文件）</li>
        </ul>
        """
        QMessageBox.about(self, "关于 CAN 报文分析工具", about_text)

    # ═══════════════════════ 拖拽支持 ═══════════════════════

    def closeEvent(self, event):
        """退出前停止各功能页并断开共享总线，避免线程悬挂/设备未释放"""
        try:
            self._sim_widget.stop()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._replay_widget.stop()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._monitor_widget.stop()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._realtime_msg_widget.stop_capture()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._diag_widget.stop()
            self._diag_widget.save_now()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._conn_manager.disconnect()
        except Exception:  # noqa: BLE001
            pass
        super().closeEvent(event)

    def dragEnterEvent(self, event):
        """接受 .dbc / .blf / .asc / .xlsx / .xls 文件的拖拽"""
        if event.mimeData().hasUrls():
            for url in event.mimeData().urls():
                path = url.toLocalFile().lower()
                if path.endswith(('.dbc', '.blf', '.asc', '.xlsx', '.xls')):
                    event.acceptProposedAction()
                    return
        event.ignore()

    def dropEvent(self, event):
        """处理文件拖放：根据扩展名加载 DBC、日志或 Excel 值描述。

        任何加载失败都会弹出 QMessageBox 错误提示，避免静默失败。
        """
        for url in event.mimeData().urls():
            path = url.toLocalFile()
            ext = os.path.splitext(path)[1].lower()
            try:
                if ext == '.dbc':
                    self._auto_load_dbc(path)
                    self._save_config()
                elif ext in ('.blf', '.asc'):
                    self._load_log_file(path)
                elif ext in ('.xlsx', '.xls'):
                    self._do_load_excel_descriptions(path)
            except Exception as e:
                QMessageBox.critical(
                    self, f"加载失败: {os.path.basename(path)}", str(e)
                )
