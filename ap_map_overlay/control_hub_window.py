"""Native desktop controller for the shared map database, GPS navigator and visual overlay."""
from __future__ import annotations

from functools import partial
from queue import Empty, SimpleQueue

from PyQt5.QtCore import QRectF, Qt, QTimer, QUrl
from PyQt5.QtGui import (QColor, QDesktopServices, QIcon, QLinearGradient, QPainter,
                         QPainterPath, QPen, QPixmap)
from PyQt5.QtWidgets import (QApplication, QCheckBox, QComboBox, QFrame, QGridLayout,
                             QHBoxLayout, QLabel, QMenu, QMessageBox, QPushButton,
                             QStackedWidget, QSystemTrayIcon, QVBoxLayout, QWidget)

from . import app_meta as meta, diagnostics, update_checker
from .database import FILTER_GROUPS, RAW_APBM_DIR

CORE = (
    ("overlay_bigmap_enabled", "大地图点位实时投影"),
    ("overlay_minimap_gps_enabled", "小地图 GPS 实时领航"),
    ("auto_verify_kibo_puzzle", "奇波解谜 / 挑战自动核销"),
    ("auto_verify_chest_wumi", "脚下停步核销宝箱 / 乌咪"),
    ("auto_verify_astraxiom", "路过无反应自动核销星律"),
    ("hide_done", "隐藏已完成点位"),
    ("show_routes", "显示内置扫图路线"),
)
KEYS = (("M", "自动跟图"), ("F6", "大地图画 GPS 线"), ("R", "重跑本线"),
        ("N", "新开独立路线"), ("Tab", "切换路线"), ("F8", "鼠标点选 / 筛选"),
        ("Ctrl+Alt+Z", "撤销自动核销"))
TABS = ("总控开关", "大地图图层", "操作与热键", "关于与数据源")
PANEL_INSET = 10
PANEL_WIDTH = 430
MINT = QColor("#4AF2C2")
GOLD = QColor("#E5B85C")


def label(text, role=None):
    item = QLabel(text)
    if role:
        item.setObjectName(role)
    return item


def box(parent=None, horizontal=False, margins=(0, 0, 0, 0), spacing=0):
    layout = QHBoxLayout(parent) if horizontal else QVBoxLayout(parent)
    layout.setContentsMargins(*margins)
    layout.setSpacing(spacing)
    return layout


def button(text, callback, role=None):
    item = QPushButton(text)
    if role:
        item.setObjectName(role)
    item.setCursor(Qt.PointingHandCursor)
    item.clicked.connect(lambda checked=False: callback())
    return item


def rule(vertical=False):
    item = QFrame()
    item.setObjectName("rule")
    if vertical:
        item.setFixedWidth(1)
    else:
        item.setFixedHeight(1)
    return item


class Switch(QCheckBox):
    def __init__(self, name, large=False):
        super().__init__()
        self.setAccessibleName(name)
        self.setToolTip(name)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(48 if large else 34, 26 if large else 20)

    def hitButton(self, pos):
        return self.rect().contains(pos)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        p.setPen(QPen(GOLD if self.hasFocus() else QColor("#536575"), 1))
        p.setBrush(MINT if self.isChecked() else QColor("#283742"))
        p.drawRoundedRect(QRectF(1, 1, w - 2, h - 2), h/2, h/2)
        p.setBrush(QColor("#f3fffb") if self.isChecked() else QColor("#9aabb6"))
        p.setPen(Qt.NoPen)
        d = h - 8
        p.drawEllipse(QRectF(w-d-4 if self.isChecked() else 4, 4, d, d))


class DiagnosticCheck(QCheckBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        if self.isChecked():
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing)
            p.setPen(QPen(QColor("#102430"), 1.7))
            mid = self.height() // 2
            p.drawLine(3, mid, 6, mid + 3)
            p.drawLine(6, mid + 3, 12, mid - 3)


class TitleBar(QWidget):
    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.drag = event.globalPos() - self.window().frameGeometry().topLeft()

    def mouseMoveEvent(self, event):
        if event.buttons() & Qt.LeftButton and getattr(self, "drag", None) is not None:
            self.window().move(event.globalPos() - self.drag)

    def mouseReleaseEvent(self, event):
        self.drag = None


STYLE = """
QWidget { font-family: "Microsoft YaHei UI", "Microsoft YaHei", sans-serif; font-size: 13px; color: #edf4f6; }
QCheckBox[diagnostic="true"] {color:#c8d9e3; spacing:7px; font-size:12px;}
QCheckBox[diagnostic="true"]::indicator {width:13px; height:13px; border:1px solid #698398; background:#1b2b39; border-radius:3px;}
QCheckBox[diagnostic="true"]::indicator:checked {background:#89c6e3; border-color:#89c6e3;}
QCheckBox[diagnostic="true"]::indicator:focus {border-color:#e5b85c;}
QLabel { background: transparent; }
QLabel#brand {font-size: 15px; font-weight: bold;}
QLabel#title {font-size: 18px; font-weight: bold;}
QLabel#section {font-size: 14px; font-weight: bold;}
QLabel#quiet {color: #b3c3cb; font-size: 12px;}
QLabel#gold {color: #e5bd72; font-size: 12px;}
QLabel#badge {background: #19352f; color: #a1ebd3; border: 1px solid #386254; border-radius: 11px; padding: 4px 9px; font-size: 12px;}
QFrame#rule {background: rgba(149,187,190,48);}
QFrame#row {background: rgba(35,50,60,218); border: 1px solid #3c515a; border-radius: 8px;}
QFrame#sidebar {background: rgba(23,36,45,228); border-right: 1px solid #35464c;}
QLabel#signal {background: #1d3234; color:#c3ddb8; border:1px solid #3b5955; border-radius:5px; padding:3px 8px; font-size:12px;}
QLabel#cap {background: #283842; border: 1px solid #506169; border-bottom: 2px solid #435158; border-radius: 5px; padding: 2px 6px; font-size: 12px; font-family: "Segoe UI", sans-serif;}
QPushButton, QComboBox {color:#e2ecec; background:#23373c; border:1px solid #46605f; border-radius:6px; padding:3px 8px;}
QPushButton:hover, QComboBox:hover {background:#30464a; border-color:#67b9a5;}
QPushButton#update, QPushButton#release {font-size:12px; padding:2px 7px; border-radius:9px;}
QPushButton#release {background:#433a28; border-color:#b8995b; color:#f5d692;}
QPushButton#release:hover {background:#594a30; border-color:#edd19a;}
QPushButton:focus, QComboBox:focus {border-color:#e5b85c;}
QPushButton:disabled {color:#86989e; background:#203036; border-color:#36464d;}
QPushButton#area {border-radius:13px; padding:3px 8px; color:#b9c8cd;}
QPushButton#area:checked {background:#25483f; border-color:#66c9ad; color:#aff7de; font-weight:bold;}
QPushButton#nav {text-align:left; background:transparent; border:0; border-left:3px solid transparent; border-radius:4px; padding:6px 9px; color:#b9c8cd; font-size:14px;}
QPushButton#nav:checked {background:#293d45; border-left:3px solid #4af2c2; color:#77f5ce; font-weight:bold;}
QPushButton#nav:hover {background:#263840;}
QPushButton#primary {background:#4af2c2; color:#0c2923; border:0; padding:11px; font-weight:bold;}
QPushButton#primary:hover {background:#83ffda;}
QPushButton#chrome {background:transparent; border:0; font:17px "Segoe UI"; padding:2px;}
QPushButton#chrome:hover {background:#35474d;}
QComboBox QAbstractItemView, QMenu {background:#1a2b34; color:#effafa; selection-background-color:#385752;}
"""


class ControlHubWindow(QWidget):
    def __init__(self, db, engine, gps, *, web_port=18765, gpu_info=None, tray_enabled=True):
        super().__init__(None, Qt.Window | Qt.FramelessWindowHint)
        self.db, self.engine, self.gps = db, engine, gps
        self.web_url = QUrl(f"http://127.0.0.1:{web_port}/")
        self.gpu_info = gpu_info or (lambda: {})
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setWindowTitle(meta.APP_NAME)
        lumi = QPixmap(str(meta.STATIC_DIR / "assets" / "lumi_icon.png"))
        self.setWindowIcon(QIcon(lumi))
        self.resize(940, 580)
        self.setMinimumSize(860, 540)
        self.setStyleSheet(STYLE)
        self.background = QPixmap(str(meta.STATIC_DIR / "assets" / "sifria_bg.jpg"))
        self.switches, self.groups, self.counts = {}, {}, {}
        self.stats_area_id = None
        self.nav = []
        self.last_version = self.last_gps = -1
        self.update_results = SimpleQueue()
        self.update_busy = self.update_manual = False
        self.download_url = ""
        self.startup_check = QTimer(self, singleShot=True, interval=update_checker.STARTUP_DELAY_MS)
        self.startup_check.setTimerType(Qt.PreciseTimer)
        self.startup_check.timeout.connect(partial(self.check_update, automatic=True))
        root = box(self, margins=(1, 1, 1, 1))
        bar = TitleBar()
        bar.setFixedHeight(30)
        top = box(bar, True, (14, 0, 6, 0), 8)
        top.addStretch()
        for glyph, name, action in (("−", "最小化", self.showMinimized), ("×", "关闭", self.close)):
            control = button(glyph, action, "chrome")
            control.setAccessibleName(name)
            control.setToolTip(name)
            control.setFixedSize(42, 30)
            top.addWidget(control)
        root.addWidget(bar)
        root.addWidget(rule())
        body = box(horizontal=True)
        root.addLayout(body, 1)
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(182)
        self.sidebar = sidebar
        side = box(sidebar, margins=(12, 18, 12, 12), spacing=5)
        brand = box(horizontal=True, spacing=6)
        icon = QLabel()
        icon.setFixedSize(34, 34)
        pixels = round(34 * max(2, self.devicePixelRatioF()))
        brand_pixmap = lumi.scaled(pixels, pixels, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        brand_pixmap.setDevicePixelRatio(pixels / 34)
        icon.setPixmap(brand_pixmap)
        brand.addWidget(icon)
        brand.addWidget(label(meta.APP_NAME, "brand"))
        side.addLayout(brand)
        side.addSpacing(10)
        self.badge = label("", "badge")
        side.addWidget(self.badge, 0, Qt.AlignLeft)
        side.addSpacing(13)
        self.pages = QStackedWidget()
        for idx, (name, glyph) in enumerate(zip(TABS, ("☷", "◇", "⌘", "ⓘ"))):
            nav = button(f"{glyph}    {name}", partial(self.select_tab, idx), "nav")
            nav.setAccessibleName(name)
            nav.setCheckable(True)
            nav.setFixedHeight(36)
            self.nav.append(nav)
            side.addWidget(nav)
        side.addStretch()
        side.addWidget(rule())
        side.addSpacing(10)
        open_atlas = button("打开独立星图", lambda: QDesktopServices.openUrl(self.web_url), "primary")
        open_atlas.setToolTip("在浏览器打开高清大地图，支持自由缩放、单选预设分段和精细画 GPS 路线（F9）")
        side.addWidget(open_atlas)
        body.addWidget(sidebar)
        main = box()
        body.addLayout(main, 1)
        main.addWidget(self.pages, 1)
        main.addWidget(rule())
        foot = box(horizontal=True, margins=(12, 0, 12, 0))
        foot.addWidget(label(f"作者：{meta.AUTHOR_NAME}  ·  免费开源严禁倒卖", "gold"))
        foot.addStretch()
        foot.addWidget(label(meta.DATA_SOURCE_SUMMARY, "quiet"))
        footer = QWidget()
        footer.setFixedHeight(32)
        footer.setLayout(foot)
        main.addWidget(footer)
        for build in (self.home_page, self.layer_page, self.help_page, self.about_page):
            self.pages.addWidget(build())
        self.select_tab(0)
        self.refresh()
        self.timer = QTimer(self, interval=250)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()
        if update_checker.automatic_check_enabled(db):
            self.startup_check.start()
        self.tray = None
        if tray_enabled and QSystemTrayIcon.isSystemTrayAvailable():
            self.tray = QSystemTrayIcon(self.windowIcon(), self)
            self.tray.setToolTip(meta.APP_NAME)
            self.tray_menu = QMenu(self)
            self.tray_menu.addAction("显示主控台", self.restore)
            self.tray_menu.addAction("打开独立星图", lambda: QDesktopServices.openUrl(self.web_url))
            self.tray_menu.addSeparator()
            self.tray_menu.addAction("导出诊断日志", self.export_logs)
            self.tray_menu.addAction("打开日志目录", self.open_logs)
            self.tray_menu.addSeparator()
            self.tray_menu.addAction("退出领航台", QApplication.instance().quit)
            self.tray.setContextMenu(self.tray_menu)
            self.tray.activated.connect(lambda reason: self.restore() if reason == QSystemTrayIcon.Trigger else None)
            self.tray.show()

    def closeEvent(self, event):
        if self.tray is not None:
            self.hide()
            event.ignore()
        else:
            self.startup_check.stop()
            event.accept()

    def restore(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        r = QRectF(self.rect()).adjusted(.5, .5, -.5, -.5)
        path = QPainterPath()
        path.addRoundedRect(r, 12, 12)
        p.setClipPath(path)
        p.fillRect(r, QColor("#18252e"))
        scene = QRectF(self.pages.rect())
        scene.moveTopLeft(self.pages.mapTo(self, self.pages.rect().topLeft()))
        art_left = scene.left() + PANEL_INSET + PANEL_WIDTH
        if not self.background.isNull():
            # The two figures occupy the right half of the original landscape.
            # Fit that half into the space beyond the controls, preserving its aspect ratio.
            art_width = min((scene.right() - art_left) / .50,
                            scene.height() * self.background.width() / self.background.height())
            art_height = art_width * self.background.height() / self.background.width()
            dest = QRectF(art_left - .455 * art_width, scene.center().y() - art_height / 2,
                          art_width, art_height)
            p.save()
            p.setClipRect(scene, Qt.IntersectClip)
            p.drawPixmap(dest, self.background, QRectF(self.background.rect()))
            edge = QLinearGradient(0, dest.top(), 0, dest.bottom())
            for pos, opacity in ((0, 255), (.075, 0), (.90, 0), (1, 255)):
                edge.setColorAt(pos, QColor(24, 37, 46, opacity))
            p.fillRect(dest, edge)
            p.restore()
        grad = QLinearGradient(scene.left(), 0, art_left + 24, 0)
        for x, alpha in ((0, 251), (.77, 242), (.91, 215), (.956, 90), (1, 0)):
            grad.setColorAt(x, QColor(11, 23, 31, alpha))
        p.fillRect(scene, grad)
        p.setPen(QPen(QColor("#506166"), 1))
        p.drawPath(path)

    def select_tab(self, index):
        self.pages.setCurrentIndex(index)
        for i, nav in enumerate(self.nav):
            nav.setChecked(i == index)

    def panel(self):
        page = QWidget()
        layout = box(page, True, (PANEL_INSET, 14, 0, 10))
        pane = QWidget()
        pane.setFixedWidth(PANEL_WIDTH)
        layout.addWidget(pane)
        layout.addStretch()
        return page, box(pane, spacing=5)

    def home_page(self):
        page, col = self.panel()
        header = box(horizontal=True, spacing=10)
        status = box(spacing=8)
        self.heading = label("", "title")
        self.signal = label("", "signal")
        status.addWidget(self.heading)
        signals = box(horizontal=True, spacing=6)
        signals.addWidget(self.signal)
        self.update_chip = button("发现新版", self.open_update, "release")
        self.update_chip.hide()
        signals.addWidget(self.update_chip)
        signals.addStretch()
        status.addLayout(signals)
        header.addLayout(status, 1)
        master = box(spacing=4)
        master.addWidget(label("悬浮层总开关", "quiet"), 0, Qt.AlignRight)
        master.addWidget(self.make_switch("overlay_enabled", "一键暂停或恢复大地图与小地图悬浮层", True), 0, Qt.AlignRight)
        header.addLayout(master)
        col.addLayout(header)
        col.addSpacing(9)
        col.addWidget(rule())
        col.addSpacing(5)
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(7)
        grid.setColumnMinimumWidth(0, 214)
        grid.setColumnStretch(2, 1)
        grid.addWidget(label("核心功能开关", "section"), 0, 0)
        grid.addWidget(rule(True), 0, 1, 8, 1)
        grid.addWidget(label("快捷操作速查", "section"), 0, 2)
        for i, ((key, title), (hotkey, hint)) in enumerate(zip(CORE, KEYS), 1):
            frame = QFrame()
            frame.setObjectName("row")
            frame.setFixedHeight(36)
            line = box(frame, True, (8, 0, 8, 0), 5)
            line.addWidget(label(title))
            line.addStretch()
            line.addWidget(self.make_switch(key, title))
            grid.addWidget(frame, i, 0)
            keys = box(horizontal=True, spacing=6)
            keys.addWidget(label(hotkey, "cap"), 0, Qt.AlignVCenter)
            keys.addWidget(label(hint))
            keys.addStretch()
            grid.addLayout(keys, i, 2)
        col.addLayout(grid)
        col.addStretch()
        return page

    def make_switch(self, key, title, large=False):
        widget = Switch(title, large)
        widget.setObjectName(key)
        widget.clicked.connect(lambda checked: self.set_option(key, checked))
        self.switches[key] = widget
        return widget

    def set_option(self, key, value):
        try:
            self.db.update_filters(**{key: value})
        except OSError as error:
            QMessageBox.warning(self, "存档写入失败", str(error))
        self.last_version = -1
        self.refresh()

    def layer_page(self):
        page, col = self.panel()
        heading = box(horizontal=True)
        heading.addWidget(label(TABS[1], "title"))
        heading.addStretch()
        heading.addWidget(label("含任务节点与可刷新点", "quiet"))
        col.addLayout(heading)
        areas = box(horizontal=True, spacing=5)
        for aid in (None, *self.db.pois_by_area):
            name = self.db.areas[aid].name if aid is not None else "全图三区"
            chip = button(name, partial(self.select_stats_area, aid), "area")
            chip.setCheckable(True)
            chip.setAutoExclusive(True)
            chip.setChecked(aid is None)
            chip.setFixedHeight(27)
            areas.addWidget(chip, 1)
        col.addLayout(areas)
        presets = box(horizontal=True, spacing=7)
        presets.addWidget(label("探索点位", "section"))
        presets.addStretch()
        for name, ids in (("核心探索", [g["id"] for g in FILTER_GROUPS if g["default_on"]]),
                          ("全开", [g["id"] for g in FILTER_GROUPS]), ("全关", [])):
            presets.addWidget(button(name, partial(self.set_option, "active_groups", ids)))
        col.addLayout(presets)
        grid = QGridLayout()
        grid.setSpacing(5)
        grid.setContentsMargins(0, 0, 0, 0)
        for i, group in enumerate(FILTER_GROUPS):
            key = group["id"]
            card = QFrame()
            card.setObjectName("row")
            card.setFixedHeight(36)
            row = box(card, True, (6, 0, 6, 0), 4)
            icon = QLabel()
            asset = QPixmap(str(RAW_APBM_DIR / "maps/poi/icons" / group["icon"])).scaled(
                44, 44, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            asset.setDevicePixelRatio(2)
            icon.setPixmap(asset)
            row.addWidget(icon)
            row.addWidget(label(group["label"]))
            row.addStretch()
            count = label("", "quiet")
            row.addWidget(count)
            toggle = Switch(group["label"])
            toggle.clicked.connect(partial(self.toggle_group, key))
            row.addWidget(toggle)
            self.groups[key], self.counts[key] = toggle, count
            grid.addWidget(card, i // 2, i % 2)
        col.addLayout(grid)
        progress = box(horizontal=True, spacing=8)
        self.undo = button("撤销最近一次自动核销", self.undo_auto)
        progress.addWidget(self.undo, 1)
        progress.addWidget(button("重置全部进度", self.confirm_reset_progress), 1)
        col.addLayout(progress)
        col.addSpacing(3)
        col.addWidget(rule())
        routes = box(horizontal=True, spacing=10)
        routes.addWidget(label("GPS 独立路线", "section"))
        self.route_select = QComboBox()
        self.route_select.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.route_select.setAccessibleName("切换 GPS 路线")
        self.route_select.activated[int].connect(self.switch_route)
        routes.addWidget(self.route_select, 1)
        routes.addWidget(button("网页精细画线 ↗",
                                lambda: QDesktopServices.openUrl(self.web_url.resolved(QUrl("?guide=gps")))))
        col.addLayout(routes)
        actions = box(horizontal=True, spacing=8)
        self.restart = button("重跑本线", partial(self.route_action, self.gps.restart_route))
        self.delete = button("删除本线", self.confirm_delete)
        for btn in (self.restart, button("新开独立线", partial(self.route_action, self.gps.start_new_route)), self.delete):
            actions.addWidget(btn)
        col.addLayout(actions)
        col.addStretch()
        return page

    def select_stats_area(self, area_id):
        self.stats_area_id = area_id
        self.refresh_counts()

    def refresh_counts(self):
        stats = self.db.stats_summary(self.stats_area_id)
        for key, count in stats["group_counts"].items():
            self.counts[key].setText(f'{count["done"]:,} / {count["total"]:,}')
        self.undo.setEnabled(bool(stats["recent_auto"]))

    def toggle_group(self, key, checked):
        self.route_action(self.db.set_group_enabled, key, checked)

    def route_action(self, action, *args):
        try:
            action(*args)
        except OSError as error:
            QMessageBox.warning(self, "存档写入失败", str(error))
        self.refresh()

    def switch_route(self, index):
        self.route_action(self.gps.switch_route, self.route_select.itemData(index))

    def confirm_delete(self):
        if QMessageBox.question(self, "删除本线", f"删除「{self.gps.get_snapshot().route_name}」的全部航点？",
                                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) == QMessageBox.Yes:
            self.route_action(self.gps.delete_current_route)

    def undo_auto(self):
        rec = self.db.undo_last_auto()
        if rec and self.engine:
            self.engine.notify_undo(rec["poi_id"])
        self.refresh()

    def confirm_reset_progress(self):
        answer = QMessageBox.question(
            self, "重置全部进度", "清空全部区域的点位完成记录、未完成标记和自动核销历史？\n"
            "此操作无法撤销。图层设置、功能开关和 GPS 路线将保留。",
            QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel)
        if answer == QMessageBox.Yes:
            self.route_action(self.db.clear_all_progress)

    @staticmethod
    def article(col, heading, body):
        col.addWidget(label(heading, "section"))
        paragraph = label(body)
        paragraph.setWordWrap(True)
        paragraph.setStyleSheet("color: #c7d6da;")
        col.addWidget(paragraph)
        col.addSpacing(2)
        col.addWidget(rule())

    def help_page(self):
        page, col = self.panel()
        col.addWidget(label(TABS[2], "title"))
        col.addSpacing(8)
        for title, body in (
            ("推荐：网页独立星图画线更清晰", "按 F9 或点左下角「打开独立星图」，在高清大地图里自由缩放、按类型筛选点位。可单选一条扫图分段，也可点「画线」后左键连点。画完直接切回游戏，左上角小地图会用箭头实时领航。"),
            ("游戏大地图与快捷画线", "按 M 打开大地图，点位随缩放、拖动同步。按 F6 画线，左键加站，右键撤回。R 从第一站重跑，N 开新线，Tab 切线。关闭地图即可恢复操作。"),
            ("小地图核销与撤回", "解谜消失或挑战出现完成勾时按规则核销。宝箱和乌咪需在脚下停稳；星律需单独开启。Ctrl+Alt+Z 撤回最近一次自动核销，离开观测区前暂缓再次核销。"),
            ("桌面游戏设置", "推荐 16:9 无边框窗口或全屏窗口，并在 Windows 显示设置中选择所需刷新率。若游戏以管理员身份运行且 F6 / F8 无响应，可用相同权限启动领航台。"),
        ):
            self.article(col, title, body)
        col.addStretch()
        return page

    def about_page(self):
        page, col = self.panel()
        col.setSpacing(3)
        title = box(horizontal=True, spacing=6)
        title.addWidget(label(TABS[3], "title"))
        title.addStretch()
        self.update_feedback = label("", "quiet")
        title.addWidget(self.update_feedback)
        col.addLayout(title)
        version = box(horizontal=True, spacing=5)
        self.version_label = label(f"{meta.APP_NAME} {meta.APP_VERSION} · 引擎 {meta.ENGINE_VERSION}", "quiet")
        version.addWidget(self.version_label)
        version.addStretch()
        self.update_btn = button("检查更新", self.check_update, "update")
        version.addWidget(self.update_btn)
        col.addLayout(version)
        col.addWidget(rule())
        col.addWidget(label("作者与交流", "section"))
        col.addWidget(label(f"{meta.AUTHOR_NAME}  ·  {meta.QQ_GROUP_NAME}", "quiet"))
        actions = box(horizontal=True, spacing=8)
        actions.addWidget(button("访问 B 站主页", lambda: QDesktopServices.openUrl(QUrl(meta.RELEASE_URL))), 1)
        self._copy_qq_btn = button(f"复制群号 {meta.QQ_GROUP_NUMBER}", self._copy_qq_group)
        actions.addWidget(self._copy_qq_btn, 1)
        col.addLayout(actions)
        col.addSpacing(3)
        col.addWidget(rule())
        col.addWidget(label("免费与防倒卖声明", "section"))
        warn = label(meta.ANTI_RESALE_NOTICE)
        warn.setWordWrap(True)
        warn.setStyleSheet("color: #f7d486; font-weight: bold;")
        col.addWidget(warn)
        col.addWidget(rule())
        self.article(col, "地图与数据源", meta.DATA_SOURCE_DETAIL)
        self.article(col, "本机视觉识别", meta.CAPTURE_DETAIL)
        col.addWidget(label("故障诊断与日志", "section"))
        choices = box(horizontal=True, spacing=5)
        for key, title in (("debug_verbose_log", "详细调试日志（排障用）"),
                           ("debug_attach_crops", "导出附带脱敏识别小图"),
                           ("auto_check_update", "启动时检查更新")):
            check = DiagnosticCheck(title)
            check.setProperty("diagnostic", True)
            check.setObjectName(key)
            check.setCursor(Qt.PointingHandCursor)
            check.clicked.connect(partial(self.set_option, key))
            self.switches[key] = check
            choices.addWidget(check)
        self.switches["auto_check_update"].setToolTip(
            "启动后仅向轻量版本检查服务发送版本号和本机随机匿名编号，用于提示新版本。取消勾选即关闭更新检查。")
        col.addLayout(choices)
        logs = box(horizontal=True, spacing=8)
        self.export_btn = button("导出诊断日志", self.export_logs)
        logs.addWidget(self.export_btn, 1)
        logs.addWidget(button("打开日志目录", self.open_logs), 1)
        col.addLayout(logs)
        col.addStretch()
        return page

    def open_update(self):
        if self.download_url and self.db.auto_check_update:
            QDesktopServices.openUrl(QUrl(self.download_url))

    def check_update(self, *, automatic=False):
        if not automatic:
            self.startup_check.stop()
        if not self.db.auto_check_update:
            if not automatic:
                self.update_feedback.setText("更新检查已关闭")
            return
        if self.download_url:
            if not automatic:
                self.open_update()
            return
        if not automatic:
            self.update_manual = True
            self.update_feedback.setText("正在检查更新…")
        if not self.update_busy:
            self.update_busy = True
            update_checker.start_check(self.db, self.update_results.put, automatic=automatic)

    def show_update_result(self):
        try:
            result = self.update_results.get_nowait()
        except Empty:
            return
        self.update_busy = False
        if result.status == "available" and self.db.auto_check_update:
            self.download_url = result.download_url
            caption = f"发现新版 {result.version}"
            text_width = PANEL_WIDTH - self.version_label.sizeHint().width() - 26
            self.update_btn.setText(self.update_btn.fontMetrics().elidedText(caption, Qt.ElideRight, text_width))
            self.update_btn.setObjectName("release")
            self.update_btn.setToolTip(caption)
            self.update_btn.style().polish(self.update_btn)
            self.update_chip.setToolTip(caption)
            self.update_chip.show()
            self.update_feedback.clear()
        elif self.update_manual:
            message = {"current": f"已是最新版本 {meta.APP_VERSION}", "disabled": "更新检查已关闭"}
            self.update_feedback.setText(message.get(result.status, "检查失败，请稍后重试"))
        self.update_manual = False

    def export_logs(self):
        try:
            path = diagnostics.export_diagnostics_zip()
        except (OSError, RuntimeError) as error:
            QMessageBox.warning(self, "诊断日志导出失败", str(error))
            return
        self.export_btn.setText("已导出诊断包 ✓")
        QTimer.singleShot(2400, lambda: self.export_btn.setText("导出诊断日志"))
        if self.tray is not None and not self.isVisible():
            self.tray.showMessage(meta.APP_NAME, f"已导出 {path.name}")
        try:
            diagnostics.reveal_zip(path)
        except OSError:
            QMessageBox.information(self, "诊断包已保存", str(path))

    def open_logs(self):
        try:
            diagnostics.open_log_directory()
        except OSError as error:
            QMessageBox.warning(self, "打开日志目录失败", str(error))

    def _copy_qq_group(self):
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(meta.QQ_GROUP_NUMBER)
        if getattr(self, "_copy_qq_btn", None) is not None:
            self._copy_qq_btn.setText("已复制群号 ✓")
            QTimer.singleShot(1800, lambda: self._copy_qq_btn.setText(f"复制群号 {meta.QQ_GROUP_NUMBER}"))

    def refresh(self):
        version = self.db.state_version
        if version != self.last_version:
            filters = self.db.get_filter_state()
            session = diagnostics.current()
            if session:
                filters["debug_verbose_log"] = session.verbose
            for key, toggle in self.switches.items():
                toggle.setChecked(filters[key])
            if not self.db.auto_check_update:
                self.startup_check.stop()
                self.update_results = SimpleQueue()
                self.update_busy = self.update_manual = False
                self.download_url = ""
                self.update_chip.hide()
                self.update_btn.setText("检查更新")
                self.update_btn.setToolTip("")
                self.update_btn.setObjectName("update")
                self.update_btn.style().polish(self.update_btn)
                self.update_feedback.clear()
            for key, toggle in self.groups.items():
                toggle.setChecked(key in filters["active_groups"])
            self.refresh_counts()
            self.last_version = version
        self.show_update_result()
        gps = self.gps.get_snapshot()
        if gps.gps_version != self.last_gps:
            self.route_select.clear()
            routes = [(gps.route_id, gps.route_name, len(gps.waypoints))]
            routes.extend((r.route_id, r.name, len(r.waypoints)) for r in gps.saved_routes)
            for route_id, name, count in routes:
                self.route_select.addItem(f"{name}    ·    {count} 站", route_id)
            self.restart.setEnabled(bool(gps.waypoints))
            self.delete.setEnabled(bool(gps.waypoints))
            self.last_gps = gps.gps_version
        snap = self.engine.get_snapshot() if self.engine else None
        info = self.gpu_info()
        bound = bool(snap and snap.window_found)
        locked = bound and (snap.big_map_view is not None or snap.player_known)
        self.badge.setText("●  桌面直连 · 165Hz 锁相" if bound else "◌  等待游戏窗口")
        self.heading.setText("桌面模式已就绪 · 自动绑定游戏窗口")
        self.signal.setText("D3D11  ·  目标 165 Hz")
        if not self.db.overlay_enabled:
            self.heading.setText("游戏内悬浮层已暂停")
            self.signal.setText("重新开启总开关即可恢复跟随")
        elif info.get("error"):
            self.signal.setText("显卡叠加层启动失败 · 可继续使用独立星图")
            self.signal.setToolTip(str(info["error"]))
        elif locked:
            fps = info.get("fps", 0)
            self.heading.setText("已锁定：" + snap.active_area_name + (f" ({fps:.0f} FPS)" if fps else ""))
            self.signal.setText("桌面直连 · 正在跟随游戏画面")
        elif bound:
            self.signal.setText("已绑定游戏窗口 · 正在识别地图")
