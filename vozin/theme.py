"""
vozin.theme — Tema Broadcast Dark UI (PySide6 / Qt6) inspirado em vMix, OBS e Blackmagic.

Fornece folha de estilo QSS moderna com cantos arredondados, hierarquia visual de alto
contraste para cabines de corte broadcast e gerador de ícones vetoriais (QPainter/SVG).
"""

from __future__ import annotations

BROADCAST_DARK_QSS = """
/* ==================== BASE GLOBAL ==================== */
QWidget {
    background-color: #0F1117;
    color: #E6EAF2;
    font-family: "Segoe UI", "Inter", "Roboto", sans-serif;
    font-size: 12px;
    selection-background-color: #00A8E8;
    selection-color: #FFFFFF;
}

QMainWindow, QDialog {
    background-color: #0F1117;
}

/* ==================== FRAMES & CARDS ==================== */
QFrame#TopBar {
    background-color: #151822;
    border-bottom: 1px solid #262B3A;
    border-radius: 0px;
}

QFrame#CardPanel, QGroupBox {
    background-color: #171B26;
    border: 1px solid #262C3C;
    border-radius: 10px;
}

QGroupBox {
    margin-top: 14px;
    padding: 10px 10px 8px 10px;
    font-weight: 600;
    color: #A9B5CC;
}

QGroupBox::title {
    subcontrol-origin: margin;
    subcontrol-position: top left;
    left: 12px;
    padding: 0 6px;
    color: #7CC6FE;
    background-color: #171B26;
}

/* ==================== LABELS & BADGES ==================== */
QLabel {
    background-color: transparent;
    border: none;
}

QLabel#BadgeConnected {
    background-color: #133527;
    color: #2ECC71;
    border: 1px solid #2ECC71;
    border-radius: 11px;
    padding: 3px 10px;
    font-weight: 700;
}

QLabel#BadgeDisconnected {
    background-color: #36181D;
    color: #FF5C6C;
    border: 1px solid #E63946;
    border-radius: 11px;
    padding: 3px 10px;
    font-weight: 700;
}

QLabel#BadgeWarning {
    background-color: #3B2B14;
    color: #F4A261;
    border: 1px solid #F4A261;
    border-radius: 11px;
    padding: 3px 10px;
    font-weight: 700;
}

QLabel#BadgeRolePrimary {
    background-color: #122B40;
    color: #38BDF8;
    border: 1px solid #0284C7;
    border-radius: 11px;
    padding: 3px 10px;
    font-weight: 700;
}

QLabel#BadgeRoleColab {
    background-color: #2B1F42;
    color: #C084FC;
    border: 1px solid #9333EA;
    border-radius: 11px;
    padding: 3px 10px;
    font-weight: 700;
}

QLabel#TimerDisplay {
    font-family: "Consolas", "JetBrains Mono", monospace;
    font-size: 26px;
    font-weight: 700;
    color: #F8FAFC;
    background-color: #0B0D13;
    border: 1px solid #2A3142;
    border-radius: 8px;
    padding: 6px 14px;
}

QLabel#TimerDisplayOvertime {
    font-family: "Consolas", "JetBrains Mono", monospace;
    font-size: 26px;
    font-weight: 700;
    color: #FF3B30;
    background-color: #290D10;
    border: 1px solid #FF3B30;
    border-radius: 8px;
    padding: 6px 14px;
}

/* ==================== BUTTONS ==================== */
QPushButton {
    background-color: #222736;
    color: #E6EAF2;
    border: 1px solid #32394D;
    border-radius: 7px;
    padding: 6px 12px;
    font-weight: 600;
}

QPushButton:hover {
    background-color: #2B3246;
    border-color: #4A5572;
}

QPushButton:pressed {
    background-color: #1A1F2D;
}

QPushButton:disabled {
    background-color: #181B24;
    color: #5E677D;
    border-color: #232836;
}

QPushButton#BtnPrimary {
    background-color: #0284C7;
    border-color: #0EA5E9;
    color: #FFFFFF;
}

QPushButton#BtnPrimary:hover {
    background-color: #0EA5E9;
}

QPushButton#BtnSuccess, QPushButton[active="true"] {
    background-color: #166534;
    border-color: #22C55E;
    color: #FFFFFF;
}

QPushButton#BtnSuccess:hover {
    background-color: #15803D;
}

QPushButton#BtnDanger, QPushButton[onair="true"] {
    background-color: #991B1B;
    border-color: #EF4444;
    color: #FFFFFF;
}

QPushButton#BtnDanger:hover {
    background-color: #B91C1C;
}

QPushButton#BtnWarning, QPushButton[pinned="true"] {
    background-color: #9A3412;
    border-color: #F97316;
    color: #FFFFFF;
}

QPushButton:checked {
    background-color: #0284C7;
    border-color: #38BDF8;
    color: #FFFFFF;
}

/* ==================== INPUTS ==================== */
QLineEdit, QPlainTextEdit, QTextEdit, QSpinBox, QDoubleSpinBox, QComboBox, QFontComboBox, QDateEdit {
    background-color: #10131C;
    color: #F1F5F9;
    border: 1px solid #2D3447;
    border-radius: 6px;
    padding: 4px 8px;
    min-height: 22px;
}

QLineEdit:focus, QPlainTextEdit:focus, QSpinBox:focus, QComboBox:focus, QDateEdit:focus {
    border-color: #00A8E8;
}

QComboBox::drop-down {
    border: none;
    width: 22px;
}

QComboBox QAbstractItemView {
    background-color: #171B26;
    border: 1px solid #333C52;
    selection-background-color: #0284C7;
    color: #F1F5F9;
}

/* ==================== CHECKBOX & SLIDERS ==================== */
QCheckBox {
    spacing: 7px;
    background-color: transparent;
}

QCheckBox::indicator {
    width: 16px;
    height: 16px;
    border-radius: 4px;
    border: 1px solid #47526D;
    background-color: #10131C;
}

QCheckBox::indicator:checked {
    background-color: #00A8E8;
    border-color: #38BDF8;
}

QSlider::groove:horizontal {
    height: 6px;
    background-color: #252B3B;
    border-radius: 3px;
}

QSlider::sub-page:horizontal {
    background-color: #00A8E8;
    border-radius: 3px;
}

QSlider::handle:horizontal {
    background-color: #F8FAFC;
    border: 2px solid #00A8E8;
    width: 14px;
    height: 14px;
    margin: -5px 0;
    border-radius: 8px;
}

/* ==================== TABS ==================== */
QTabWidget::pane {
    border: 1px solid #262C3C;
    border-radius: 8px;
    background-color: #151923;
    top: -1px;
}

QTabBar::tab {
    background-color: #1B202D;
    color: #94A3B8;
    border: 1px solid #262C3C;
    border-bottom: none;
    border-top-left-radius: 8px;
    border-top-right-radius: 8px;
    padding: 7px 14px;
    margin-right: 3px;
    font-weight: 600;
}

QTabBar::tab:selected {
    background-color: #151923;
    color: #38BDF8;
    border-color: #38BDF8;
}

QTabBar::tab:hover:!selected {
    background-color: #222838;
    color: #E2E8F0;
}

/* ==================== LISTS & SCROLLBARS ==================== */
QListWidget, QScrollArea {
    background-color: #131722;
    border: 1px solid #262C3C;
    border-radius: 8px;
}

QListWidget::item {
    border-radius: 6px;
    margin: 2px 4px;
    padding: 2px;
}

QListWidget::item:selected {
    background-color: #1E293B;
    border: 1px solid #38BDF8;
}

QScrollBar:vertical {
    background: #12151E;
    width: 8px;
    border-radius: 4px;
}

QScrollBar::handle:vertical {
    background: #333C52;
    min-height: 24px;
    border-radius: 4px;
}

QScrollBar::handle:vertical:hover {
    background: #475569;
}

QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
}

/* ==================== STATUS BAR & MENUS ==================== */
QStatusBar {
    background-color: #12151E;
    border-top: 1px solid #252A38;
    color: #94A3B8;
}

QMenu {
    background-color: #181C28;
    border: 1px solid #323A4F;
    border-radius: 8px;
    padding: 5px;
}

QMenu::item {
    padding: 7px 18px;
    border-radius: 5px;
}

QMenu::item:selected {
    background-color: #0284C7;
    color: #FFFFFF;
}
"""


def create_vector_app_icon(primary_hex: str = "#00A8E8", badge_text: str = "VZ"):
    """Cria um QIcon vetorial nítido via QPainter para barra de tarefas e janelas."""
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPen, QPixmap

    pix = QPixmap(64, 64)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)

    p.setBrush(QColor("#141926"))
    p.setPen(QPen(QColor(primary_hex), 4))
    p.drawRoundedRect(4, 4, 56, 56, 14, 14)

    p.setPen(QColor("#FFFFFF"))
    font = QFont("Segoe UI", 22, QFont.Weight.Bold)
    p.setFont(font)
    p.drawText(pix.rect(), Qt.AlignmentFlag.AlignCenter, badge_text)
    p.end()
    return QIcon(pix)
