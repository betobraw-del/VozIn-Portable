"""
VozInPonto.py — Terminal de Bancada / Estação Cliente Broadcast (TCE-PE).

Aplicação 100% Portable (sem instalação, sem Registro do Windows), construída em PySide6:
- Moeda Flutuante (Frameless + AlwaysOnTop + Fundo Transparente) com ./assets/mic_on.png e mic_off.png.
- Atalho Global de Microfone exclusivamente via Windows ``RegisterHotKey`` (ZERO falsos positivos de AV).
- Auto-Discovery contínuo via Broadcast UDP porta 5000 (``ONDE_ESTA_O_SERVIDOR``) + reconexão automática.
- Warm Stream contínuo em segundo plano para corte de vídeo < 100ms sem tela preta.
- Janela Principal de Retorno + Self-Preview Local espelhado (PiP) + Mini-Janela Flutuante ao perder foco.
- Seletor de Fonte (Webcams / Tela Cheia mss / Janela Específica) + Loopback WASAPI (soundcard) somente com mic LIGADO.
- Monitoramento ``WM_WTSSESSION_CHANGE`` para liberar webcam USB ao bloquear/trocar conta no Windows.
"""

from __future__ import annotations

import logging
import sys
import threading
import time
from typing import Any, Dict, Optional

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QFont, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from vozin.network import PORT_DISCOVERY, PontoNetworkClient
from vozin.portable import (
    configure_logging,
    elevate_process_priority,
    get_asset_path,
    load_json_config,
    save_json_config,
)
from vozin.theme import BROADCAST_DARK_QSS, create_vector_app_icon
from vozin.video_pipeline import (
    LocalVideoCapturer,
    WasapiLoopbackCapturer,
    enumerate_webcams,
    rgb_frame_to_qimage,
)
from vozin.win32_native import Win32NativeBridge, list_visible_windows

logger = logging.getLogger("VozInPonto")


# =============================================================================
# Configuração Padrão Portable (./config/ponto_config.json)
# =============================================================================

DEFAULT_PONTO_CONFIG: Dict[str, Any] = {
    "channel": 1,
    "station_name": "Bancada 01",
    "hotkey": "page_down",
    "discovery_port": PORT_DISCOVERY,
    "fixed_server_ip": "",
    "coin": {
        "x": 120,
        "y": 120,
        "size": 88,
        "icon_on": "assets/mic_on.png",
        "icon_off": "assets/mic_off.png",
    },
    "video": {
        "source_type": "webcam",
        "camera_index": 0,
        "capture_width": 640,
        "capture_height": 480,
        "warm_fps": 6,
        "warm_jpeg_quality": 45,
        "live_fps": 25,
        "live_jpeg_quality": 72,
    },
    "audio": {
        "share_pc_audio": False,
    },
    "mini_window": {
        "x": 40,
        "y": 60,
        "width": 360,
        "height": 204,
    },
}


# =============================================================================
# Ponte de Sinais Rede/Captura -> GUI Qt6
# =============================================================================

class PontoSignalBridge(QObject):
    connection_changed = Signal(bool, str, str)
    state_updated = Signal(dict)
    return_frame_ready = Signal(QImage)
    local_preview_ready = Signal(QImage)
    pip_status_changed = Signal(str)


# =============================================================================
# Diálogo Rápido de Configuração do Terminal (Canal, Nome, Atalho RegisterHotKey)
# =============================================================================

class PontoConfigDialog(QDialog):
    def __init__(self, config: Dict[str, Any], parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Configurações do VozInPonto")
        self.setMinimumWidth(380)

        layout = QVBoxLayout(self)
        form = QFormLayout()

        self.spn_channel = QSpinBox()
        self.spn_channel.setRange(1, 11)
        self.spn_channel.setValue(int(config.get("channel", 1)))

        self.ed_name = QLineEdit(str(config.get("station_name", "Bancada 01")))

        self.ed_hotkey = QLineEdit(str(config.get("hotkey", "page_down")))
        self.ed_hotkey.setPlaceholderText("Ex: page_down, VK_NEXT, f9, ctrl+shift+m")

        self.ed_server_ip = QLineEdit(str(config.get("fixed_server_ip", "")))
        self.ed_server_ip.setPlaceholderText("Vazio = Auto-Discovery automático (UDP 5000)")

        form.addRow("Canal na Mesa XR16 (1–11):", self.spn_channel)
        form.addRow("Nome da Estação:", self.ed_name)
        form.addRow("Atalho Global (RegisterHotKey):", self.ed_hotkey)
        form.addRow("IP Fixo do Core (Opcional):", self.ed_server_ip)
        layout.addLayout(form)

        btns = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        layout.addWidget(btns)

    def values(self) -> Dict[str, Any]:
        return {
            "channel": self.spn_channel.value(),
            "station_name": self.ed_name.text().strip() or f"Bancada {self.spn_channel.value():02d}",
            "hotkey": self.ed_hotkey.text().strip() or "page_down",
            "fixed_server_ip": self.ed_server_ip.text().strip(),
        }


# =============================================================================
# Moeda Flutuante (Frameless + AlwaysOnTop + Fundo Transparente)
# =============================================================================

class FloatingCoinWidget(QWidget):
    """
    Moeda Flutuante de Microfone:
    - Clique Esquerdo simples: alterna Mute/Unmute na XR16 via servidor.
    - Duplo Clique Esquerdo: abre/restaura a Janela Principal de Vídeo.
    - Clique Direito + Arrastar: move a moeda livremente pela tela.
    - Clique Direito simples (sem arrastar): abre menu de contexto (Abrir Janela, Pedir a Palavra, Sair).
    """

    toggle_mic_requested = Signal()
    open_main_window_requested = Signal()
    toggle_floor_requested = Signal()
    open_settings_requested = Signal()
    exit_requested = Signal()
    position_saved = Signal(int, int)

    def __init__(self, config: Dict[str, Any]) -> None:
        super().__init__(None)
        self.config = config
        self.mic_open = False
        self.connected = False
        self.floor_position: Optional[int] = None

        coin_cfg = config.get("coin", {})
        self.coin_size = max(48, int(coin_cfg.get("size", 88)))

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedSize(self.coin_size + 12, self.coin_size + 12)
        self.move(int(coin_cfg.get("x", 120)), int(coin_cfg.get("y", 120)))
        self.setToolTip(
            "VozInPonto — Clique Esq: Microfone | Duplo Clique: Vídeo | Botão Dir: Mover / Menu"
        )

        self._pix_on = self._load_coin_pixmap(coin_cfg.get("icon_on", "assets/mic_on.png"))
        self._pix_off = self._load_coin_pixmap(coin_cfg.get("icon_off", "assets/mic_off.png"))

        # Controle de clique direito (arrastar vs menu de contexto)
        self._right_pressed = False
        self._right_dragged = False
        self._drag_start_global = QPoint()
        self._win_start_pos = QPoint()

        # Discriminador suave entre Clique Esquerdo Simples vs Duplo Clique
        self._single_click_timer = QTimer(self)
        self._single_click_timer.setSingleShot(True)
        self._single_click_timer.setInterval(210)
        self._single_click_timer.timeout.connect(self.toggle_mic_requested.emit)

    def _load_coin_pixmap(self, rel_path: str) -> Optional[QPixmap]:
        path = get_asset_path(rel_path)
        if path.exists():
            pm = QPixmap(str(path))
            if not pm.isNull():
                return pm.scaled(
                    self.coin_size,
                    self.coin_size,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
        return None

    def set_state(self, mic_open: bool, connected: bool, floor_pos: Optional[int]) -> None:
        self.mic_open = mic_open
        self.connected = connected
        self.floor_position = floor_pos
        self.update()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        pix = self._pix_on if self.mic_open else self._pix_off
        if pix is not None:
            x = (self.width() - pix.width()) // 2
            y = (self.height() - pix.height()) // 2
            p.drawPixmap(x, y, pix)
        else:
            # Fallback vetorial nítido caso o PNG seja removido
            r = self.rect().adjusted(6, 6, -6, -6)
            bg = QColor("#166534") if self.mic_open else QColor("#1E2433")
            border = QColor("#22C55E") if self.mic_open else QColor("#EF4444")
            p.setBrush(bg)
            p.setPen(QPen(border, 4))
            p.drawEllipse(r)
            p.setPen(QColor("#FFFFFF"))
            p.setFont(QFont("Segoe UI", 11, QFont.Weight.Bold))
            p.drawText(r, Qt.AlignmentFlag.AlignCenter, "MIC ON" if self.mic_open else "MUDO")

        # Ponto discreto de status de conexão no canto inferior esquerdo
        dot_col = QColor("#22C55E") if self.connected else QColor("#F59E0B")
        p.setBrush(dot_col)
        p.setPen(QPen(QColor("#0F1117"), 2))
        p.drawEllipse(6, self.height() - 18, 12, 12)

        # Badge da fila "Pedir a Palavra" no canto superior direito
        if self.floor_position is not None:
            badge = QRect(self.width() - 34, 2, 32, 20)
            p.setBrush(QColor("#F59E0B"))
            p.setPen(QPen(QColor("#0F1117"), 1.5))
            p.drawRoundedRect(badge, 8, 8)
            p.setPen(QColor("#111827"))
            p.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
            p.drawText(badge, Qt.AlignmentFlag.AlignCenter, f"✋{self.floor_position}")

        p.end()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            # Inicia temporizador de clique simples; cancelado se vier duplo clique
            if not self._single_click_timer.isActive():
                self._single_click_timer.start()
            event.accept()
            return

        if event.button() == Qt.MouseButton.RightButton:
            self._right_pressed = True
            self._right_dragged = False
            self._drag_start_global = event.globalPosition().toPoint()
            self._win_start_pos = self.pos()
            event.accept()
            return

        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._single_click_timer.stop()
            self.open_main_window_requested.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._right_pressed and (event.buttons() & Qt.MouseButton.RightButton):
            delta = event.globalPosition().toPoint() - self._drag_start_global
            if delta.manhattanLength() > 5:
                self._right_dragged = True
                self.setCursor(Qt.CursorShape.ClosedHandCursor)
            if self._right_dragged:
                self.move(self._win_start_pos + delta)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.RightButton and self._right_pressed:
            self._right_pressed = False
            self.setCursor(Qt.CursorShape.ArrowCursor)
            if self._right_dragged:
                self.position_saved.emit(self.x(), self.y())
            else:
                self._show_context_menu(event.globalPosition().toPoint())
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _show_context_menu(self, global_pos: QPoint) -> None:
        menu = QMenu(self)
        menu.setStyleSheet(BROADCAST_DARK_QSS)

        act_open = QAction("📺 Abrir Janela", menu)
        act_open.triggered.connect(self.open_main_window_requested.emit)
        menu.addAction(act_open)

        floor_label = (
            f"✋ Cancelar Pedido ({self.floor_position}º)"
            if self.floor_position is not None
            else "✋ Pedir a Palavra"
        )
        act_floor = QAction(floor_label, menu)
        act_floor.triggered.connect(self.toggle_floor_requested.emit)
        menu.addAction(act_floor)

        act_cfg = QAction("⚙ Configurações", menu)
        act_cfg.triggered.connect(self.open_settings_requested.emit)
        menu.addAction(act_cfg)

        menu.addSeparator()

        act_exit = QAction("✕ Sair", menu)
        act_exit.triggered.connect(self.exit_requested.emit)
        menu.addAction(act_exit)

        menu.exec(global_pos)


# =============================================================================
# Modo Mini-Janela Flutuante (Frameless AlwaysOnTop arrastável pelo centro)
# =============================================================================

class MiniFloatingWindow(QWidget):
    """
    Retângulo compacto sem bordas exibido quando a Janela Principal é minimizada ou
    perde foco para outras janelas.
    - Arrastável pelo centro.
    - Botões [Maximizar] (restaura janela principal) e [Fechar] (oculta mini-janela mantendo serviço ativo).
    """

    maximize_requested = Signal()
    dismissed = Signal()
    geometry_saved = Signal(int, int)

    def __init__(self, config: Dict[str, Any]) -> None:
        super().__init__(None)
        mini_cfg = config.get("mini_window", {})
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setMinimumSize(180, 102)
        self.setStyleSheet("background-color:#0B0E15; border:2px solid #00A8E8; border-radius:8px;")
        self.resize(int(mini_cfg.get("width", 360)), int(mini_cfg.get("height", 204)))
        self.move(int(mini_cfg.get("x", 40)), int(mini_cfg.get("y", 60)))

        self._frame: Optional[QImage] = None
        self._dragging = False
        self._drag_offset = QPoint()

        # QLabel de vídeo com setScaledContents(True) e tamanho mínimo > 0
        self.lbl_video = QLabel("VOZIN • RETORNO AO VIVO", self)
        self.lbl_video.setMinimumSize(160, 90)
        self.lbl_video.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_video.setScaledContents(True)
        self.lbl_video.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.lbl_video.setStyleSheet(
            "background-color:#0B0E15; color:#7CC6FE; font-weight:700; border:none;"
        )

        # Botões sobrepostos no canto superior direito
        self.btn_max = QPushButton("⛶", self)
        self.btn_max.setToolTip("Maximizar (Restaurar Janela Principal)")
        self.btn_max.setFixedSize(28, 24)
        self.btn_max.setStyleSheet(
            "background:rgba(15,23,42,200); color:#38BDF8; border:1px solid #38BDF8; border-radius:5px; font-weight:700;"
        )
        self.btn_max.clicked.connect(self.maximize_requested.emit)

        self.btn_close = QPushButton("✕", self)
        self.btn_close.setToolTip("Fechar Mini-Janela (mantém serviço ativo)")
        self.btn_close.setFixedSize(28, 24)
        self.btn_close.setStyleSheet(
            "background:rgba(127,29,29,210); color:#FFF; border:1px solid #EF4444; border-radius:5px; font-weight:700;"
        )
        self.btn_close.clicked.connect(self._on_close_clicked)
        self._position_overlay_buttons()

    def _on_close_clicked(self) -> None:
        self.hide()
        self.dismissed.emit()

    def _position_overlay_buttons(self) -> None:
        self.lbl_video.setGeometry(2, 2, max(160, self.width() - 4), max(90, self.height() - 4))
        self.btn_close.move(self.width() - 34, 6)
        self.btn_max.move(self.width() - 66, 6)
        self.btn_max.raise_()
        self.btn_close.raise_()

    def resizeEvent(self, event) -> None:
        self._position_overlay_buttons()
        if self._frame is not None and not self._frame.isNull():
            self._apply_pixmap(self._frame)
        super().resizeEvent(event)

    def _apply_pixmap(self, img: QImage) -> None:
        pix = QPixmap.fromImage(img)
        if not pix.isNull():
            target = self.lbl_video.size()
            if target.width() > 0 and target.height() > 0:
                pix = pix.scaled(
                    target,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            self.lbl_video.setPixmap(pix)

    def set_frame(self, img: QImage) -> None:
        if img is None or img.isNull():
            return
        self._frame = img
        if self.isVisible():
            self._apply_pixmap(img)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._dragging = True
            self._drag_offset = event.globalPosition().toPoint() - self.pos()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._dragging and (event.buttons() & Qt.MouseButton.LeftButton):
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._dragging:
            self._dragging = False
            self.setCursor(Qt.CursorShape.ArrowCursor)
            self.geometry_saved.emit(self.x(), self.y())
            event.accept()
            return
        super().mouseReleaseEvent(event)


# =============================================================================
# Canvas de Vídeo Principal com Self-Preview Local Espelhado (PiP)
# =============================================================================

class ReturnVideoCanvas(QWidget):
    """
    Exibe o stream de retorno vindo do VozInCore em um ``QLabel`` (16:9) +
    Self-Preview Local (PiP) espelhado em ``QLabel`` dedicado com ``setScaledContents(True)``
    e tamanho mínimo > 0 no canto inferior direito.
    """

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._return_img: Optional[QImage] = None
        self._local_pip_img: Optional[QImage] = None
        self._status_overlay: str = "Aguardando sinal do VozInCore..."
        self.setMinimumSize(640, 360)
        self.setStyleSheet("background-color:#090C12;")

        # 1) QLabel principal do vídeo de retorno do Core
        self.lbl_return = QLabel(self._status_overlay, self)
        self.lbl_return.setMinimumSize(320, 180)
        self.lbl_return.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_return.setScaledContents(True)
        self.lbl_return.setStyleSheet(
            "background-color:#121724; color:#94A3B8; font-size:13px; font-weight:700; border:1px solid #262C3C;"
        )

        # 2) Moldura + QLabel dedicado do Self-Preview Local (PiP)
        self.pip_frame = QFrame(self)
        self.pip_frame.setMinimumSize(200, 114)
        self.pip_frame.setStyleSheet(
            "QFrame { background-color:#0F131E; border:2px solid #38BDF8; border-radius:6px; }"
        )

        self.lbl_pip = QLabel("Preview Local", self.pip_frame)
        self.lbl_pip.setMinimumSize(196, 110)
        self.lbl_pip.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_pip.setScaledContents(True)
        self.lbl_pip.setStyleSheet(
            "background-color:#0F131E; color:#64748B; font-size:10px; border:none;"
        )

        self.lbl_pip_badge = QLabel("SUA CÂMERA (PiP)", self.pip_frame)
        self.lbl_pip_badge.setFixedSize(118, 18)
        self.lbl_pip_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_pip_badge.setStyleSheet(
            "background-color:rgba(10,15,25,195); color:#E2E8F0; font-size:8px; font-weight:700; border:none; border-radius:3px;"
        )

        # Texto discreto de diagnóstico centralizado no PiP quando sem sinal ou brilho == 0
        self.lbl_pip_status = QLabel("", self.pip_frame)
        self.lbl_pip_status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_pip_status.setWordWrap(True)
        self.lbl_pip_status.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.lbl_pip_status.setStyleSheet(
            "background-color:rgba(15,20,30,185); color:#FBBF24; font-size:10px; font-weight:700; border:none; padding:4px;"
        )
        self.lbl_pip_status.setVisible(False)
        self._layout_children()

    def _layout_children(self) -> None:
        w, h = max(320, self.width()), max(180, self.height())
        ratio = 16.0 / 9.0
        if w / float(h) > ratio:
            dh = h
            dw = int(dh * ratio)
            dx = (w - dw) // 2
            dy = 0
        else:
            dw = w
            dh = int(dw / ratio)
            dx = 0
            dy = (h - dh) // 2

        self.lbl_return.setGeometry(dx, dy, max(320, dw), max(180, dh))

        pip_w = max(200, min(300, int(dw * 0.27)))
        pip_h = max(114, int(pip_w * 9 / 16))
        pip_x = max(dx + 8, dx + dw - pip_w - 14)
        pip_y = max(dy + 8, dy + dh - pip_h - 14)
        self.pip_frame.setGeometry(pip_x, pip_y, pip_w, pip_h)
        self.lbl_pip.setGeometry(2, 2, max(196, pip_w - 4), max(110, pip_h - 4))
        self.lbl_pip_status.setGeometry(8, max(26, (pip_h - 34) // 2), max(180, pip_w - 16), 34)
        self.lbl_pip_badge.move(6, 6)
        self.pip_frame.raise_()
        self.lbl_pip_status.raise_()
        self.lbl_pip_badge.raise_()

    def resizeEvent(self, event) -> None:
        self._layout_children()
        if self._return_img is not None and not self._return_img.isNull():
            self.set_return_frame(self._return_img)
        if self._local_pip_img is not None and not self._local_pip_img.isNull():
            self.set_local_pip_frame(self._local_pip_img)
        super().resizeEvent(event)

    def set_return_frame(self, img: QImage) -> None:
        if img is None or img.isNull():
            return
        self._return_img = img
        pix = QPixmap.fromImage(img)
        if not pix.isNull():
            sz = self.lbl_return.size()
            if sz.width() > 0 and sz.height() > 0:
                pix = pix.scaled(
                    sz,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            self.lbl_return.setPixmap(pix)

    def set_local_pip_frame(self, img: QImage) -> None:
        if img is None or img.isNull():
            return
        self._local_pip_img = img
        pix = QPixmap.fromImage(img)
        if not pix.isNull():
            sz = self.lbl_pip.size()
            if sz.width() > 0 and sz.height() > 0:
                pix = pix.scaled(
                    sz,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            self.lbl_pip.setPixmap(pix)

    def set_pip_status(self, message: str) -> None:
        msg = (message or "").strip()
        if msg:
            self.lbl_pip_status.setText(msg)
            self.lbl_pip_status.setVisible(True)
            self.lbl_pip_status.raise_()
        else:
            self.lbl_pip_status.setVisible(False)

    def set_status_text(self, text: str) -> None:
        self._status_overlay = text
        if self._return_img is None:
            self.lbl_return.setText(text)


# =============================================================================
# Janela Principal de Vídeo & Retorno + Orquestrador do VozInPonto
# =============================================================================

class VozInPontoController(QMainWindow):
    def __init__(self, app: QApplication) -> None:
        super().__init__()
        self._app = app
        self.config = load_json_config("ponto_config.json", DEFAULT_PONTO_CONFIG)

        self.channel = int(self.config.get("channel", 1))
        self.station_name = str(self.config.get("station_name", f"Bancada {self.channel:02d}"))
        self.mic_open = False
        self.stream_mode = "warm"  # "warm" (leve contínuo) | "live" (alta taxa)
        self.floor_position: Optional[int] = None
        self._mini_dismissed_by_user = False
        self._main_window_visible = False
        self._quitting = False
        self._last_tx_ts = 0.0

        self.setWindowTitle(f"VozInPonto — {self.station_name} (Canal {self.channel:02d})")
        self.setWindowIcon(create_vector_app_icon("#22C55E", "VP"))
        self.resize(980, 620)

        # Sinais thread-safe
        self.signals = PontoSignalBridge()
        self.signals.connection_changed.connect(self._on_connection_changed_ui)
        self.signals.state_updated.connect(self._on_state_updated_ui)
        self.signals.return_frame_ready.connect(self._on_return_frame_ui)
        self.signals.local_preview_ready.connect(self._on_local_preview_ui)
        self.signals.pip_status_changed.connect(self._on_pip_status_ui)

        # Construção das 3 superfícies: Janela Principal, Moeda Flutuante e Mini-Janela
        self._build_main_ui()

        self.coin = FloatingCoinWidget(self.config)
        self.coin.toggle_mic_requested.connect(self._on_toggle_mic)
        self.coin.open_main_window_requested.connect(self._restore_main_window)
        self.coin.toggle_floor_requested.connect(self._on_toggle_floor_request)
        self.coin.open_settings_requested.connect(self._open_settings_dialog)
        self.coin.exit_requested.connect(self._quit_application)
        self.coin.position_saved.connect(self._save_coin_position)
        self.coin.show()

        self.mini_win = MiniFloatingWindow(self.config)
        self.mini_win.maximize_requested.connect(self._restore_main_window)
        self.mini_win.dismissed.connect(self._on_mini_dismissed)
        self.mini_win.geometry_saved.connect(self._save_mini_position)

        # Inicializa Rede (Auto-Discovery UDP 5000), Captura Warm Stream e Loopback WASAPI
        self._init_subsystems()

        # Integração Nativa Windows: RegisterHotKey (ZERO falsos positivos AV) + WTS_SESSION_LOCK
        self._win32 = Win32NativeBridge(
            hotkey_id=2001,
            on_hotkey=self._on_toggle_mic,
            on_session_lock=self._on_win_session_lock,
            on_session_unlock=self._on_win_session_unlock,
        )
        # Registra na janela da moeda (sempre existente mesmo com janela principal oculta)
        self._win32.attach_to_app(
            self._app,
            int(self.coin.winId()),
            hotkey_spec=str(self.config.get("hotkey", "page_down")),
            watch_session=True,
        )

    # -------------------------------------------------------------------------
    # Interface da Janela Principal
    # -------------------------------------------------------------------------

    def _build_main_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(8)

        # Barra Superior de Status
        top = QFrame()
        top.setObjectName("TopBar")
        th = QHBoxLayout(top)
        th.setContentsMargins(10, 6, 10, 6)

        self.lbl_station = QLabel(f"🎙️ {self.station_name} (CH {self.channel:02d})")
        self.lbl_station.setStyleSheet("font-size:14px; font-weight:800; color:#38BDF8;")
        th.addWidget(self.lbl_station)

        self.lbl_conn = QLabel("● Buscando VozInCore (UDP 5000)...")
        self.lbl_conn.setObjectName("BadgeWarning")
        th.addWidget(self.lbl_conn)

        self.lbl_hotkey_info = QLabel(f"Atalho: {self.config.get('hotkey', 'page_down').upper()}")
        self.lbl_hotkey_info.setStyleSheet("color:#94A3B8; font-weight:600;")
        th.addWidget(self.lbl_hotkey_info)

        th.addStretch()

        btn_cfg = QPushButton("⚙ Configurar")
        btn_cfg.clicked.connect(self._open_settings_dialog)
        th.addWidget(btn_cfg)
        root.addWidget(top)

        # Canvas Central (Retorno do Core + PiP Espelhado Local)
        self.canvas = ReturnVideoCanvas()
        root.addWidget(self.canvas, stretch=1)

        # Barra Inferior de Controles (Microfone, Fonte, Som do PC, Pedir a Palavra)
        bottom = QFrame()
        bottom.setObjectName("CardPanel")
        bh = QHBoxLayout(bottom)
        bh.setContentsMargins(10, 8, 10, 8)
        bh.setSpacing(10)

        self.btn_mic = QPushButton("🎤 MICROFONE: MUDO")
        self.btn_mic.setMinimumWidth(185)
        self.btn_mic.clicked.connect(self._on_toggle_mic)
        bh.addWidget(self.btn_mic)

        # Seletor de Fonte (Webcams / Tela Cheia / Janela Específica)
        bh.addWidget(QLabel("Fonte:"))
        self.cmb_source = QComboBox()
        self.cmb_source.setMinimumWidth(220)
        self._populate_video_sources()
        self.cmb_source.currentIndexChanged.connect(self._on_source_changed)
        bh.addWidget(self.cmb_source)

        btn_refresh_src = QPushButton("🔄")
        btn_refresh_src.setFixedWidth(34)
        btn_refresh_src.setToolTip("Atualizar lista de Webcams e Janelas abertas")
        btn_refresh_src.clicked.connect(self._populate_video_sources)
        bh.addWidget(btn_refresh_src)

        # Checkbox [Compartilhar Som do PC] (Loopback WASAPI enviado apenas quando mic LIGADO)
        self.chk_pc_audio = QCheckBox("Compartilhar Som do PC")
        self.chk_pc_audio.setChecked(bool(self.config.get("audio", {}).get("share_pc_audio", False)))
        self.chk_pc_audio.setToolTip("Captura Loopback WASAPI (soundcard) — transmitido somente com microfone LIGADO")
        self.chk_pc_audio.toggled.connect(self._on_share_pc_audio_toggled)
        bh.addWidget(self.chk_pc_audio)

        bh.addStretch()

        # Botão [✋ Pedir a Palavra] + Posição na Fila
        self.btn_floor = QPushButton("✋ Pedir a Palavra")
        self.btn_floor.setMinimumWidth(165)
        self.btn_floor.clicked.connect(self._on_toggle_floor_request)
        bh.addWidget(self.btn_floor)

        self.lbl_floor_pos = QLabel("Fila: —")
        self.lbl_floor_pos.setStyleSheet("color:#FBBF24; font-weight:700; min-width:110px;")
        bh.addWidget(self.lbl_floor_pos)

        root.addWidget(bottom)

    def _populate_video_sources(self) -> None:
        self.cmb_source.blockSignals(True)
        self.cmb_source.clear()

        # 1) Webcams locais disponíveis com nomes reais DirectShow (0..5, sem IR Camera)
        webcams = enumerate_webcams(max_index=6)
        for cam_idx, label in webcams:
            self.cmb_source.addItem(f"📷 {label}", ("webcam", cam_idx, 0))

        # 2) Tela Cheia (mss)
        self.cmb_source.addItem("🖥️ Tela Cheia (Monitor Principal)", ("screen", 0, 0))

        # 3) Janelas específicas abertas (Win32 EnumWindows)
        for hwnd, title in list_visible_windows()[:25]:
            short = title if len(title) <= 38 else title[:35] + "..."
            self.cmb_source.addItem(f"🪟 Janela: {short}", ("window", 0, hwnd))

        # Seleciona webcam padrão salva; se o índice salvo era uma IR Camera filtrada,
        # seleciona automaticamente a primeira câmera RGB válida da lista!
        saved_type = self.config.get("video", {}).get("source_type", "webcam")
        saved_idx = int(self.config.get("video", {}).get("camera_index", 0))
        matched = False
        for i in range(self.cmb_source.count()):
            data = self.cmb_source.itemData(i)
            if data and data[0] == saved_type and (saved_type != "webcam" or data[1] == saved_idx):
                self.cmb_source.setCurrentIndex(i)
                matched = True
                break
        if not matched and self.cmb_source.count() > 0:
            self.cmb_source.setCurrentIndex(0)
            first_data = self.cmb_source.itemData(0)
            if first_data and first_data[0] == "webcam":
                self.config.setdefault("video", {})["camera_index"] = int(first_data[1])
        self.cmb_source.blockSignals(False)

    # -------------------------------------------------------------------------
    # Subsistemas: Rede Auto-Discovery, Warm Stream e Loopback WASAPI
    # -------------------------------------------------------------------------

    def _init_subsystems(self) -> None:
        vid_cfg = self.config.get("video", {})

        self.net_client = PontoNetworkClient(
            channel=self.channel,
            station_name=self.station_name,
            discovery_port=int(self.config.get("discovery_port", PORT_DISCOVERY)),
            fixed_server_ip=str(self.config.get("fixed_server_ip", "")),
            on_connection_changed=lambda ok, ip, role: self.signals.connection_changed.emit(ok, ip, role),
            on_state_update=lambda st: self.signals.state_updated.emit(st),
            on_return_video_frame=self._on_return_jpeg_bytes,
        )
        self.net_client.start()

        self.capturer = LocalVideoCapturer(
            source_type=str(vid_cfg.get("source_type", "webcam")),
            camera_index=int(vid_cfg.get("camera_index", 0)),
            width=int(vid_cfg.get("capture_width", 640)),
            height=int(vid_cfg.get("capture_height", 480)),
            fps=int(vid_cfg.get("live_fps", 25)),
            on_frame=self._on_local_captured_rgb,
        )
        self.capturer.start()

        self.audio_loopback = WasapiLoopbackCapturer(
            on_pcm_chunk=self.net_client.send_loopback_audio,
        )
        self.audio_loopback.enabled = bool(self.config.get("audio", {}).get("share_pc_audio", False))
        self.audio_loopback.mic_open = False
        self.audio_loopback.start()

    # -------------------------------------------------------------------------
    # Pipeline de Vídeo: Warm Stream (< 100ms cut) & Self-Preview Espelhado (PiP)
    # -------------------------------------------------------------------------

    def _on_local_captured_rgb(self, frame_rgb) -> None:
        """
        Recebe cada quadro RGB contíguo da instância ÚNICA de VideoCapture (via CAMERA_REGISTRY):
        1. Atualiza o QLabel do PiP espelhado localmente via QImage(...).copy() (zero tráfego de rede).
        2. Em caso de ret==False ou frame.mean()==0, exibe status discreto centralizado ('Sem sinal no índice X').
        3. Envia Warm Stream contínuo leve (muted) ou Live Stream imediato (unmuted/no ar).
        """
        try:
            import cv2  # type: ignore
            import numpy as np  # type: ignore

            diag_msg = self.capturer.get_diagnostic_message()
            self.signals.pip_status_changed.emit(diag_msg)

            # 1) Self-Preview local espelhado (PiP) — não espelha quando for aviso de diagnóstico
            pip_rgb = cv2.resize(frame_rgb, (320, 180), interpolation=cv2.INTER_LINEAR)
            if self.capturer.source_type == "webcam" and not diag_msg:
                pip_rgb = cv2.flip(pip_rgb, 1)  # Espelhado horizontalmente
            pip_rgb = np.ascontiguousarray(pip_rgb)
            qimg = rgb_frame_to_qimage(pip_rgb)
            if not qimg.isNull():
                self.signals.local_preview_ready.emit(qimg)

            # 2) Transmissão Otimizada (Warm Stream vs Live Stream)
            if not self.net_client.connected:
                return

            vid_cfg = self.config.get("video", {})
            is_live = (self.stream_mode == "live") or self.mic_open
            target_fps = int(vid_cfg.get("live_fps", 25)) if is_live else int(vid_cfg.get("warm_fps", 6))
            jpeg_q = int(vid_cfg.get("live_jpeg_quality", 72)) if is_live else int(vid_cfg.get("warm_jpeg_quality", 45))

            now = time.monotonic()
            if (now - self._last_tx_ts) < (1.0 / max(1, target_fps)):
                return
            self._last_tx_ts = now

            tx_rgb = frame_rgb
            if not is_live:
                # Warm Stream leve em resolução compacta para manter buffer quente sem pesar na LAN
                tx_rgb = cv2.resize(frame_rgb, (480, 270), interpolation=cv2.INTER_LINEAR)

            tx_bgr = cv2.cvtColor(tx_rgb, cv2.COLOR_RGB2BGR)
            ok, enc = cv2.imencode(".jpg", tx_bgr, [int(cv2.IMWRITE_JPEG_QUALITY), jpeg_q])
            if ok:
                self.net_client.send_video_frame(enc.tobytes(), is_live=is_live)
        except Exception as exc:
            logger.debug("Erro no pipeline de vídeo local do VozInPonto: %s", exc)

    def _on_return_jpeg_bytes(self, jpeg_bytes: bytes) -> None:
        img = QImage.fromData(jpeg_bytes, "JPG")
        if not img.isNull():
            self.signals.return_frame_ready.emit(img)

    # -------------------------------------------------------------------------
    # Atualizações de UI (Thread Principal Qt)
    # -------------------------------------------------------------------------

    def _on_connection_changed_ui(self, connected: bool, ip: str, role: str) -> None:
        if connected:
            self.lbl_conn.setText(f"● Conectado ao Core ({ip} • {role})")
            self.lbl_conn.setObjectName("BadgeConnected")
            self.canvas.set_status_text(f"Conectado ao VozInCore ({ip}) — Aguardando vídeo...")
        else:
            self.lbl_conn.setText("● Buscando VozInCore (UDP 5000)...")
            self.lbl_conn.setObjectName("BadgeWarning")
            self.canvas.set_status_text("Buscando servidor VozInCore automaticamente...")
        self.lbl_conn.style().unpolish(self.lbl_conn)
        self.lbl_conn.style().polish(self.lbl_conn)
        self.coin.set_state(self.mic_open, connected, self.floor_position)

    def _on_state_updated_ui(self, msg: Dict[str, Any]) -> None:
        self.mic_open = bool(msg.get("mic_open", self.mic_open))
        self.stream_mode = str(msg.get("stream_mode", "live" if self.mic_open else "warm"))
        self.floor_position = msg.get("floor_position")

        # Áudio loopback WASAPI só é enviado quando microfone estiver LIGADO
        self.audio_loopback.mic_open = self.mic_open

        self.coin.set_state(self.mic_open, self.net_client.connected, self.floor_position)
        self._refresh_mic_and_floor_buttons()

    def _refresh_mic_and_floor_buttons(self) -> None:
        if self.mic_open:
            self.btn_mic.setText("🎙️ MICROFONE: LIGADO")
            self.btn_mic.setObjectName("BtnDanger")
        else:
            self.btn_mic.setText("🎤 MICROFONE: MUDO")
            self.btn_mic.setObjectName("")
        self.btn_mic.style().unpolish(self.btn_mic)
        self.btn_mic.style().polish(self.btn_mic)

        if self.floor_position is not None:
            self.btn_floor.setText("✋ Cancelar Pedido")
            self.btn_floor.setObjectName("BtnWarning")
            self.lbl_floor_pos.setText(f"Fila: {self.floor_position}º na vez")
        else:
            self.btn_floor.setText("✋ Pedir a Palavra")
            self.btn_floor.setObjectName("")
            self.lbl_floor_pos.setText("Fila: —")
        self.btn_floor.style().unpolish(self.btn_floor)
        self.btn_floor.style().polish(self.btn_floor)

    def _on_return_frame_ui(self, img: QImage) -> None:
        self.canvas.set_return_frame(img)
        self.mini_win.set_frame(img)

    def _on_local_preview_ui(self, img: QImage) -> None:
        self.canvas.set_local_pip_frame(img)

    def _on_pip_status_ui(self, message: str) -> None:
        self.canvas.set_pip_status(message)

    # -------------------------------------------------------------------------
    # Ações do Usuário (Microfone, Fila, Fonte, Loopback, Mini-Janela, Config)
    # -------------------------------------------------------------------------

    def _on_toggle_mic(self) -> None:
        self.net_client.send_mic_toggle()
        # Feedback visual imediato; confirmado/corrigido pelo próximo STATE_UPDATE da XR16
        if not self.net_client.connected:
            self.mic_open = not self.mic_open
            self.audio_loopback.mic_open = self.mic_open
            self.coin.set_state(self.mic_open, False, self.floor_position)
            self._refresh_mic_and_floor_buttons()

    def _on_toggle_floor_request(self) -> None:
        self.net_client.send_floor_toggle()

    def _on_source_changed(self) -> None:
        data = self.cmb_source.currentData()
        if not data:
            return
        src_type, cam_idx, hwnd = data
        self.capturer.set_source(src_type, cam_idx, hwnd)
        self.config["video"]["source_type"] = src_type
        self.config["video"]["camera_index"] = cam_idx
        save_json_config("ponto_config.json", self.config)

    def _on_share_pc_audio_toggled(self, checked: bool) -> None:
        self.audio_loopback.enabled = checked
        self.config["audio"]["share_pc_audio"] = checked
        save_json_config("ponto_config.json", self.config)

    def _restore_main_window(self) -> None:
        self._mini_dismissed_by_user = False
        self.mini_win.hide()
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _on_mini_dismissed(self) -> None:
        self._mini_dismissed_by_user = True

    def _save_coin_position(self, x: int, y: int) -> None:
        self.config["coin"]["x"] = x
        self.config["coin"]["y"] = y
        save_json_config("ponto_config.json", self.config)

    def _save_mini_position(self, x: int, y: int) -> None:
        self.config["mini_window"]["x"] = x
        self.config["mini_window"]["y"] = y
        save_json_config("ponto_config.json", self.config)

    def _open_settings_dialog(self) -> None:
        dlg = PontoConfigDialog(self.config, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            vals = dlg.values()
            self.channel = vals["channel"]
            self.station_name = vals["station_name"]
            self.config["channel"] = self.channel
            self.config["station_name"] = self.station_name
            self.config["hotkey"] = vals["hotkey"]
            self.config["fixed_server_ip"] = vals["fixed_server_ip"]
            save_json_config("ponto_config.json", self.config)

            self.net_client.channel = self.channel
            self.net_client.station_name = self.station_name
            self.net_client.fixed_server_ip = vals["fixed_server_ip"]

            self.setWindowTitle(f"VozInPonto — {self.station_name} (Canal {self.channel:02d})")
            self.lbl_station.setText(f"🎙️ {self.station_name} (CH {self.channel:02d})")
            self.lbl_hotkey_info.setText(f"Atalho: {vals['hotkey'].upper()}")

            # Re-registra atalho global via RegisterHotKey sem reiniciar
            self._win32.register_hotkey(vals["hotkey"])

    # -------------------------------------------------------------------------
    # Comportamento de Mini-Janela Flutuante ao Minimizar ou Perder Foco
    # -------------------------------------------------------------------------

    def showEvent(self, event) -> None:
        self._main_window_visible = True
        super().showEvent(event)

    def hideEvent(self, event) -> None:
        self._main_window_visible = False
        super().hideEvent(event)

    def changeEvent(self, event) -> None:
        if event.type() == QEvent.Type.WindowStateChange:
            minimized = self.isMinimized()
            self._main_window_visible = self.isVisible() and not minimized
            if minimized and not self._quitting and not self._mini_dismissed_by_user:
                self.mini_win.show()
                self.mini_win.raise_()
        super().changeEvent(event)

    def event(self, ev) -> bool:
        if ev.type() == QEvent.Type.WindowDeactivate and not self._quitting:
            # Ao perder foco para outras janelas do Windows, exibe a Mini-Janela Flutuante
            if self.isVisible() and not self._mini_dismissed_by_user:
                active = QApplication.activeWindow()
                if active not in (self, self.coin, self.mini_win):
                    self.mini_win.show()
                    self.mini_win.raise_()
        elif ev.type() == QEvent.Type.WindowActivate:
            self.mini_win.hide()
        return super().event(ev)

    def closeEvent(self, event) -> None:
        # Fechar a janela principal apenas oculta para a Moeda Flutuante; sair de verdade é pelo menu "Sair"
        if not self._quitting:
            event.ignore()
            self.hide()
            return
        super().closeEvent(event)

    # -------------------------------------------------------------------------
    # Bloqueio de Sessão Windows (WTS_SESSION_LOCK) & Encerramento Limpo
    # -------------------------------------------------------------------------

    def _on_win_session_lock(self) -> None:
        self.capturer.pause_for_session_lock()

    def _on_win_session_unlock(self) -> None:
        self.capturer.resume_from_session_unlock()

    def _quit_application(self) -> None:
        self._quitting = True
        self._win32.cleanup(self._app)
        self.capturer.stop()
        self.audio_loopback.stop()
        self.net_client.stop()
        self.mini_win.close()
        self.coin.close()
        self.close()
        self._app.quit()


def main() -> int:
    configure_logging("VozInPonto")
    elevate_process_priority()

    app = QApplication(sys.argv)
    app.setApplicationName("VozInPonto")
    app.setQuitOnLastWindowClosed(False)
    app.setStyleSheet(BROADCAST_DARK_QSS)

    controller = VozInPontoController(app)
    # Inicia exibindo a Moeda Flutuante (e opcionalmente a janela principal via --show)
    if "--show" in sys.argv:
        controller.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
