"""
VozInCore.py — PlenárioTV Core (Servidor Central / Mesa de Corte e Gerador de Caracteres Broadcast — TCE-PE).

Aplicação 100% Portable (sem instalação, sem escrita no Registro do Windows), construída em
PySide6 (Qt6) com separação estrita entre GUI, threads de rede UDP/OSC, API SGS assíncrona,
captura nativa QtMultimedia e pipeline de vídeo/CG em tempo real.
"""

from __future__ import annotations

import copy
import logging
import os
import sys
import threading
import time
from datetime import date
from typing import Any, Dict, List, Optional

from PySide6.QtCore import QDate, QObject, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QImage,
    QPainter,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDateEdit,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFontComboBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QSplitter,
    QStatusBar,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from sgs_api_client import (
    DEFAULT_SGS_BASE_URL,
    ProcessoPauta,
    SgsFetchWorker,
    map_scene_to_colegiado,
)
from vozin.channel_model import ChannelState, PlenaryChannelManager
from vozin.network import CoreFailoverManager, CoreNetworkServer, get_local_ip
from vozin.osc_xr16 import XR16Client
from vozin.overlay_engine import (
    ANIM_TYPES,
    COLEGIADO_OPTIONS,
    LAYER_DISPLAY_NAMES,
    LAYER_ORDER,
    PNG_SLOT_KEYS,
    VIRTUAL_H,
    VIRTUAL_W,
    OverlayStateEngine,
    QtOverlayCompositor,
    default_colegiado_config,
    default_png_slots_config,
    default_scene_layers,
)
from vozin.portable import (
    configure_logging,
    elevate_process_priority,
    get_assets_dir,
    load_json_config,
    make_portable_path,
    save_json_config,
)
from vozin.theme import BROADCAST_DARK_QSS, create_vector_app_icon
from vozin.video_pipeline import (
    LocalVideoCapturer,
    MjpegStreamServer,
    NdiStreamOutput,
    PTZImageSettings,
    RtspFfmpegOutput,
    VirtualCamOutput,
    apply_ptz_and_color,
    bgr_to_contiguous_rgb,
    enumerate_webcams,
    make_placeholder_frame,
    qimage_to_rgb_numpy,
    rgb_frame_to_qimage,
)
from vozin.win32_native import Win32NativeBridge

logger = logging.getLogger("PlenarioTV_Core")


# =============================================================================
# Configuração Padrão Portable (./config/core_config.json)
# =============================================================================

def build_default_core_config() -> Dict[str, Any]:
    scenes = {}
    for s_name in ("1ª Câmara", "2ª Câmara", "Pleno"):
        scenes[s_name] = {
            "colegiado": s_name,
            "layers": default_scene_layers(),
        }
    return {
        "role": "Principal",
        "active_scene": "Pleno",
        "mode": "AUTO",
        "local_camera_name": "",
        "output_width": 1280,
        "output_height": 720,
        "output_fps": 25,
        "xr16": {
            "host": "",
            "port": 10024,
            "num_channels": 11,
            "keepalive_sec": 6.0,
            "vu_threshold": 0.14,
            "meet_return_channel": 12,
        },
        "network": {
            "discovery_port": 5000,
            "control_port": 5001,
            "failover_port": 5002,
            "failover_peer_ip": "255.255.255.255",
            "failover_timeout_sec": 2.0,
            "video_ingest_port": 5003,
            "video_return_port": 5004,
            "audio_loopback_port": 5005,
        },
        "outputs": {
            "virtual_cam_enabled": False,
            "mjpeg_enabled": True,
            "mjpeg_port": 8080,
            "rtsp_enabled": False,
            "rtsp_url": "rtsp://127.0.0.1:8554/plenariotv",
            "ndi_enabled": False,
            "ndi_name": "PlenárioTV Core Broadcast (TCE-PE)",
        },
        "sgs_api": {
            "base_url": DEFAULT_SGS_BASE_URL,
            "auto_poll": False,
            "poll_interval_sec": 15,
            "auto_publish_cg2": True,
            "max_chars_per_line": 85,
        },
        "timer": {"limit_minutes": 5, "limit_seconds": 0},
        "ptz": PTZImageSettings().to_dict(),
        "colegiado_gc": default_colegiado_config(),
        "png_overlays": default_png_slots_config(),
        "channels": [
            {"channel": i, "name": f"Bancada {i:02d}", "subtitle": "TCE-PE", "cg1_custom_text": ""}
            for i in range(1, 12)
        ],
        "scenes": scenes,
    }


# =============================================================================
# Ponte Thread-Safe de Sinais (Rede / OSC -> Thread GUI Qt6)
# =============================================================================

class CoreSignalBridge(QObject):
    xr16_status_changed = Signal(bool, str, str)
    channel_mute_updated = Signal(int, bool)
    vu_levels_updated = Signal(dict)
    failover_authority_changed = Signal(bool, str)
    failover_state_received = Signal(dict)
    client_command_received = Signal(str, int, str, dict)
    status_toast = Signal(str)


# =============================================================================
# Widgets Customizados Broadcast (VU Meter, Linha de Canal, Monitor Interativo)
# =============================================================================

class VuMeterWidget(QWidget):
    """Medidor VU broadcast ao vivo (verde -> amarelo -> vermelho + indicador de pico)."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._level = 0.0
        self._peak = 0.0
        self._open = False
        self.setFixedSize(14, 40)

    def set_values(self, level: float, peak: float, is_open: bool) -> None:
        self._level = max(0.0, min(1.0, level))
        self._peak = max(0.0, min(1.0, peak))
        self._open = is_open
        self.update()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()

        # Fundo do trilho
        p.fillRect(0, 0, w, h, QColor("#0B0E14"))
        p.setPen(QColor("#283042"))
        p.drawRect(0, 0, w - 1, h - 1)

        if not self._open:
            p.end()
            return

        # Segmentos verticais broadcast (10 barras)
        segments = 10
        seg_h = (h - 4) / float(segments)
        lit = int(round(self._level * segments))
        for i in range(segments):
            y = int(h - 2 - (i + 1) * seg_h)
            if i < lit:
                if i >= 8:
                    col = QColor("#EF4444")  # Pico vermelho
                elif i >= 6:
                    col = QColor("#F59E0B")  # Atenção amarelo
                else:
                    col = QColor("#22C55E")  # Nominal verde
            else:
                col = QColor("#1D2433")
            p.fillRect(2, y + 1, w - 4, max(1, int(seg_h - 1)), col)

        # Linha de Peak Hold
        if self._peak > 0.05:
            py = int(h - 2 - self._peak * (h - 4))
            p.fillRect(2, max(1, py), w - 4, 2, QColor("#FFFFFF"))

        p.end()


class ChannelRowWidget(QWidget):
    """Linha rica da Lista Dinâmica de Canais & Plenário (VU + Canal + Nome + Status + PIN)."""

    pin_clicked = Signal(int)
    mic_clicked = Signal(int)

    def __init__(self, channel: int, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.channel = channel
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 4, 6, 4)
        layout.setSpacing(8)

        self.vu = VuMeterWidget()
        layout.addWidget(self.vu)

        self.lbl_ch = QLabel(f"CH {channel:02d}")
        self.lbl_ch.setFixedWidth(48)
        self.lbl_ch.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_ch.setStyleSheet(
            "background:#1E2433; color:#7CC6FE; font-weight:700; border-radius:5px; padding:3px;"
        )
        layout.addWidget(self.lbl_ch)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(1)
        self.lbl_name = QLabel(f"Bancada {channel:02d}")
        self.lbl_name.setStyleSheet("font-weight:700; font-size:12px; color:#F8FAFC;")
        self.lbl_sub = QLabel("")
        self.lbl_sub.setStyleSheet("font-size:10px; color:#8A98B3;")
        text_col.addWidget(self.lbl_name)
        text_col.addWidget(self.lbl_sub)
        layout.addLayout(text_col, stretch=1)

        self.lbl_queue = QLabel("")
        self.lbl_queue.setVisible(False)
        self.lbl_queue.setStyleSheet(
            "background:#45270F; color:#FBBF24; border:1px solid #F59E0B; "
            "border-radius:9px; padding:2px 6px; font-weight:700; font-size:11px;"
        )
        layout.addWidget(self.lbl_queue)

        self.btn_status = QPushButton("MUDO")
        self.btn_status.setFixedWidth(68)
        self.btn_status.setToolTip("Clique para alternar Mute/Unmute deste canal na XR16")
        self.btn_status.clicked.connect(lambda: self.mic_clicked.emit(self.channel))
        layout.addWidget(self.btn_status)

        self.btn_pin = QPushButton("📌")
        self.btn_pin.setFixedWidth(34)
        self.btn_pin.setToolTip("Fixar vídeo deste canal no Programa (ignora modo AUTO)")
        self.btn_pin.clicked.connect(lambda: self.pin_clicked.emit(self.channel))
        layout.addWidget(self.btn_pin)

    def update_state(
        self,
        st: ChannelState,
        queue_pos: Optional[int],
        is_pinned: bool,
        is_active_video: bool,
    ) -> None:
        self.vu.set_values(st.vu_level, st.vu_peak, st.mic_open)
        self.lbl_name.setText(st.name)
        sub_prefix = "● ONLINE" if st.online else "○ OFFLINE"
        self.lbl_sub.setText(f"{sub_prefix}  {st.subtitle}".strip())

        if queue_pos is not None:
            self.lbl_queue.setText(f"✋ {queue_pos}º")
            self.lbl_queue.setVisible(True)
        else:
            self.lbl_queue.setVisible(False)

        if st.mic_open and st.speaking:
            self.btn_status.setText("NO AR")
            self.btn_status.setStyleSheet(
                "background:#991B1B; color:#FFF; border:1px solid #EF4444; border-radius:6px; font-weight:700; padding:3px;"
            )
        elif st.mic_open:
            self.btn_status.setText("ABERTO")
            self.btn_status.setStyleSheet(
                "background:#166534; color:#FFF; border:1px solid #22C55E; border-radius:6px; font-weight:700; padding:3px;"
            )
        else:
            self.btn_status.setText("MUDO")
            self.btn_status.setStyleSheet(
                "background:#1E2433; color:#94A3B8; border:1px solid #323A4E; border-radius:6px; font-weight:600; padding:3px;"
            )

        if is_pinned:
            self.btn_pin.setStyleSheet(
                "background:#C2410C; color:#FFF; border:1px solid #FB923C; border-radius:6px; padding:3px;"
            )
        else:
            self.btn_pin.setStyleSheet(
                "background:#1E2433; color:#94A3B8; border:1px solid #323A4E; border-radius:6px; padding:3px;"
            )

        if is_active_video:
            self.setStyleSheet("ChannelRowWidget { background:#182436; border:1px solid #00A8E8; border-radius:7px; }")
        else:
            self.setStyleSheet("ChannelRowWidget { background:#151924; border:1px solid #23293A; border-radius:7px; }")


class ProgramMonitorWidget(QWidget):
    """
    Monitor de Programa 16:9 + Editor Visual Interativo de CG.

    Renderiza o vídeo composto (PGM + 5 camadas CG + guias de edição) em um ``QLabel``
    dedicado com ``setScaledContents(True)``, tamanho mínimo > 0 e ``QPixmap.fromImage(...).scaled(...)``,
    preservando manipulação direta com o mouse (clique e arraste de CG 1, CG 2, Selo, Relógio e Cronômetro).
    """

    layer_selected = Signal(str)
    layer_moved = Signal(str, int, int)

    def __init__(self, compositor: QtOverlayCompositor, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.compositor = compositor
        self.selected_layer: Optional[str] = "cg1"
        self.show_guides: bool = True

        self._video_qimage: Optional[QImage] = None
        self._active_source_label: str = "CÂMERA LOCAL (PLENÁRIO)"
        self._dragging_layer: Optional[str] = None
        self._drag_offset_v = QPointF(0.0, 0.0)
        self._display_rect = QRectF(0, 0, 640, 360)

        self.setMinimumSize(640, 360)
        self.setMouseTracking(True)
        self.setStyleSheet("background-color:#080A0F;")

        # QLabel de exibição do Monitor PGM com tamanho mínimo > 0 e setScaledContents(True)
        self.lbl_monitor = QLabel("PLENÁRIOTV CORE • INICIALIZANDO MONITOR...", self)
        self.lbl_monitor.setMinimumSize(320, 180)
        self.lbl_monitor.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_monitor.setScaledContents(True)
        self.lbl_monitor.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.lbl_monitor.setStyleSheet(
            "background-color:#111520; color:#38BDF8; font-weight:700; border:1px solid #2A3347;"
        )
        self._update_label_geometry()

    def _compute_16_9_rect(self) -> QRectF:
        w, h = float(max(320, self.width())), float(max(180, self.height()))
        target_ratio = 16.0 / 9.0
        if (w / h) > target_ratio:
            dh = h
            dw = dh * target_ratio
            dx = (w - dw) / 2.0
            dy = 0.0
        else:
            dw = w
            dh = dw / target_ratio
            dx = 0.0
            dy = (h - dh) / 2.0
        return QRectF(dx, dy, dw, dh)

    def _update_label_geometry(self) -> None:
        self._display_rect = self._compute_16_9_rect()
        self.lbl_monitor.setGeometry(
            int(round(self._display_rect.x())),
            int(round(self._display_rect.y())),
            max(320, int(round(self._display_rect.width()))),
            max(180, int(round(self._display_rect.height()))),
        )

    def resizeEvent(self, event) -> None:
        self._update_label_geometry()
        self._render_to_label()
        super().resizeEvent(event)

    def set_frame_and_label(self, qimage: QImage, source_label: str, diagnostic_text: str = "") -> None:
        self._video_qimage = qimage
        self._active_source_label = source_label
        self._diagnostic_text = (diagnostic_text or "").strip()
        self._render_to_label()

    def set_selected_layer(self, key: str) -> None:
        self.selected_layer = key
        self._render_to_label()

    def _render_to_label(self) -> None:
        if self._video_qimage is not None and not self._video_qimage.isNull():
            composed = QPixmap.fromImage(self._video_qimage)
        else:
            composed = QPixmap(1280, 720)
            composed.fill(QColor("#111520"))

        if composed.isNull():
            return

        cw, ch = composed.width(), composed.height()
        p = QPainter(composed)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

        # Camadas CG + Guias interativas do editor sobre o QPixmap
        self.compositor.render_on_painter(
            p,
            QRectF(0, 0, cw, ch),
            selected_layer=self.selected_layer,
            draw_guides=self.show_guides,
        )

        # Aviso discreto centralizado caso ret==False ou frame.mean()==0 após 2s
        diag = getattr(self, "_diagnostic_text", "")
        if diag:
            diag_w = min(780, cw - 40)
            diag_h = 50
            diag_rect = QRectF((cw - diag_w) / 2.0, (ch - diag_h) / 2.0, diag_w, diag_h)
            p.setPen(QPen(QColor("#F59E0B"), 1.5))
            p.setBrush(QColor(15, 20, 30, 215))
            p.drawRoundedRect(diag_rect, 8, 8)
            p.setPen(QColor("#FBBF24"))
            p.setFont(QFont("Segoe UI", 13, QFont.Weight.Bold))
            p.drawText(diag_rect, Qt.AlignmentFlag.AlignCenter, diag)

        # Etiqueta discreta da fonte ativa no canto inferior esquerdo
        badge_rect = QRectF(14, max(10, ch - 36), min(460, cw - 28), 26)
        p.fillRect(badge_rect, QColor(10, 14, 22, 190))
        p.setPen(QColor("#38BDF8"))
        p.setFont(QFont("Segoe UI", 11, QFont.Weight.Bold))
        p.drawText(
            badge_rect.adjusted(10, 0, -6, 0),
            Qt.AlignmentFlag.AlignVCenter,
            f"PGM • {self._active_source_label}",
        )
        p.end()

        sz = self.lbl_monitor.size()
        if sz.width() > 0 and sz.height() > 0:
            composed = composed.scaled(
                sz,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        self.lbl_monitor.setPixmap(composed)

    def _widget_to_virtual(self, pos: QPointF) -> Optional[QPointF]:
        r = self._display_rect
        if r.width() <= 1 or r.height() <= 1:
            return None
        vx = (pos.x() - r.x()) * (VIRTUAL_W / r.width())
        vy = (pos.y() - r.y()) * (VIRTUAL_H / r.height())
        return QPointF(vx, vy)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            vpt = self._widget_to_virtual(event.position())
            if vpt is not None:
                hit = self.compositor.engine.hit_test(vpt.x(), vpt.y())
                if hit:
                    self.selected_layer = hit
                    cfg = self.compositor.engine.layers[hit]
                    self._dragging_layer = hit
                    self._drag_offset_v = QPointF(vpt.x() - cfg.x, vpt.y() - cfg.y)
                    self.setCursor(Qt.CursorShape.ClosedHandCursor)
                    self.layer_selected.emit(hit)
                    self._render_to_label()
                    return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        vpt = self._widget_to_virtual(event.position())
        if self._dragging_layer and vpt is not None:
            cfg = self.compositor.engine.layers[self._dragging_layer]
            nx = int(max(0, min(VIRTUAL_W - 20, round(vpt.x() - self._drag_offset_v.x()))))
            ny = int(max(0, min(VIRTUAL_H - 20, round(vpt.y() - self._drag_offset_v.y()))))
            cfg.x = nx
            cfg.y = ny
            self.layer_moved.emit(self._dragging_layer, nx, ny)
            self._render_to_label()
            return

        if vpt is not None and self.compositor.engine.hit_test(vpt.x(), vpt.y()):
            self.setCursor(Qt.CursorShape.OpenHandCursor)
        else:
            self.setCursor(Qt.CursorShape.ArrowCursor)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._dragging_layer:
            self._dragging_layer = None
            self.setCursor(Qt.CursorShape.OpenHandCursor)
            self._render_to_label()
            return
        super().mouseReleaseEvent(event)


# =============================================================================
# Diálogo de Edição de Usuário / Julgador do Canal
# =============================================================================

class EditChannelDialog(QDialog):
    def __init__(self, ch: ChannelState, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Editar Canal {ch.channel:02d}")
        self.setMinimumWidth(440)

        layout = QVBoxLayout(self)
        form = QFormLayout()

        self.ed_name = QLineEdit(ch.name)
        self.ed_sub = QLineEdit(ch.subtitle)
        self.ed_cg1 = QPlainTextEdit(ch.cg1_custom_text)
        self.ed_cg1.setPlaceholderText(
            "Opcional — sobrescreve o texto automático do CG 1. Suporta <b>negrito</b>, <i>itálico</i> e <s>tachado</s>."
        )
        self.ed_cg1.setMaximumHeight(88)

        form.addRow("Nome do Julgador / Usuário:", self.ed_name)
        form.addRow("Cargo / Subtítulo:", self.ed_sub)
        form.addRow("Texto Rico Customizado CG 1:", self.ed_cg1)
        layout.addLayout(form)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def values(self):
        return (
            self.ed_name.text().strip(),
            self.ed_sub.text().strip(),
            self.ed_cg1.toPlainText().strip(),
        )


# =============================================================================
# Janela Principal — PlenárioTV Core
# =============================================================================

class PlenarioTVCoreWindow(QMainWindow):
    def __init__(self, app: QApplication) -> None:
        super().__init__()
        self._app = app
        self.config = load_json_config("core_config.json", build_default_core_config())

        self.setWindowTitle("PlenárioTV Core — Mesa de Corte & CG Broadcast (TCE-PE)")
        self.setWindowIcon(create_vector_app_icon("#00A8E8", "TV"))
        self.resize(1480, 900)

        # Estado de Vídeo e Motores Lógicos
        self.out_w = int(self.config.get("output_width", 1280))
        self.out_h = int(self.config.get("output_height", 720))
        self.out_fps = int(self.config.get("output_fps", 25))

        self.ptz_settings = PTZImageSettings.from_dict(self.config.get("ptz", {}))
        xr_cfg = self.config.get("xr16", {})
        self.channel_mgr = PlenaryChannelManager(
            channels_config=self.config.get("channels", []),
            vu_threshold=float(xr_cfg.get("vu_threshold", 0.14)),
            meet_return_channel=int(xr_cfg.get("meet_return_channel", 12)),
        )
        self.channel_mgr.set_mode(self.config.get("mode", "AUTO"))

        active_scene = self.config.get("active_scene", "Pleno")
        scene_layers = (
            self.config.get("scenes", {})
            .get(active_scene, {})
            .get("layers", default_scene_layers())
        )
        self.overlay_engine = OverlayStateEngine(
            initial_layers=scene_layers,
            colegiado_cfg=self.config.get("colegiado_gc", default_colegiado_config()),
            png_slots_cfg=self.config.get("png_overlays", default_png_slots_config()),
        )
        t_cfg = self.config.get("timer", {})
        self.overlay_engine.timer.set_limit(
            int(t_cfg.get("limit_minutes", 5)), int(t_cfg.get("limit_seconds", 0))
        )
        self.compositor = QtOverlayCompositor(self.overlay_engine)

        # Buffers de vídeo recebidos das estações PlenárioTV Cliente e da QCamera local
        self._frame_lock = threading.Lock()
        self._channel_frames_rgb: Dict[int, Any] = {}
        self._local_qimage: Optional[QImage] = None
        self._local_frame_rgb = None
        self._last_program_channel: int = -1
        self._selected_cg_layer: str = "cg1"
        self._updating_studio_ui: bool = False
        self._updating_extra_ui: bool = False
        self._sgs_worker: Optional[SgsFetchWorker] = None

        # Ponte de sinais thread-safe
        self.signals = CoreSignalBridge()
        self.signals.xr16_status_changed.connect(self._on_xr16_status_ui)
        self.signals.channel_mute_updated.connect(self._on_channel_mute_ui)
        self.signals.vu_levels_updated.connect(self._on_vu_levels_ui)
        self.signals.failover_authority_changed.connect(self._on_failover_authority_ui)
        self.signals.failover_state_received.connect(self._on_failover_state_sync_ui)
        self.signals.client_command_received.connect(self._on_client_command_ui)
        self.signals.status_toast.connect(lambda msg: self.statusBar().showMessage(msg, 6000))

        # Saídas Broadcast
        self.virtual_cam = VirtualCamOutput(self.out_w, self.out_h, self.out_fps)
        self.mjpeg_server = MjpegStreamServer(int(self.config["outputs"].get("mjpeg_port", 8080)))
        self.rtsp_output = RtspFfmpegOutput(self.out_w, self.out_h, self.out_fps)
        self.ndi_output = NdiStreamOutput(
            self.config["outputs"].get("ndi_name", "PlenárioTV Core Broadcast (TCE-PE)")
        )

        # Construção da Interface Gráfica
        self._build_ui()
        self._load_scene_into_ui(active_scene)
        self._sync_extra_overlays_ui()

        # Inicialização de Captura Local (QtMultimedia), OSC XR16, Rede UDP e Failover
        self._init_subsystems()

        # Timers Qt (Render de Programa ~25-30fps, Atualização da Lista Dinâmica ~12Hz, Polling SGS)
        self._render_timer = QTimer(self)
        self._render_timer.timeout.connect(self._tick_program_render)
        self._render_timer.start(int(1000 / max(15, self.out_fps)))

        self._ui_sync_timer = QTimer(self)
        self._ui_sync_timer.timeout.connect(self._tick_plenary_and_timer_ui)
        self._ui_sync_timer.start(100)

        self._sgs_poll_timer = QTimer(self)
        self._sgs_poll_timer.timeout.connect(self._trigger_sgs_fetch)
        if self.config["sgs_api"].get("auto_poll", False):
            self._sgs_poll_timer.start(max(5, int(self.config["sgs_api"].get("poll_interval_sec", 15))) * 1000)

        # Monitoramento Windows WTS_SESSION_LOCK para liberar webcam local ao bloquear sessão
        self._win32 = Win32NativeBridge(
            on_session_lock=self._on_win_session_lock,
            on_session_unlock=self._on_win_session_unlock,
        )
        self._win32.attach_to_app(self._app, int(self.winId()), hotkey_spec=None, watch_session=True)

        # Inicia MJPEG automaticamente se habilitado no config
        if self.config["outputs"].get("mjpeg_enabled", True):
            self._toggle_mjpeg_output(True)

    # -------------------------------------------------------------------------
    # Construção da Interface Gráfica (Layout Broadcast Profissional)
    # -------------------------------------------------------------------------

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # 1) BARRA SUPERIOR
        root.addWidget(self._build_top_bar())

        # 2) CORPO PRINCIPAL (Splitter Vertical: Área Monitor+Canais / Painel de Abas)
        main_vsplit = QSplitter(Qt.Orientation.Vertical)
        main_vsplit.setHandleWidth(4)

        upper_widget = QWidget()
        upper_layout = QHBoxLayout(upper_widget)
        upper_layout.setContentsMargins(10, 8, 10, 4)
        upper_layout.setSpacing(10)

        # 2A) Área Central Esquerda — Monitor de Programa & Editor Visual de CG
        monitor_panel = QFrame()
        monitor_panel.setObjectName("CardPanel")
        mon_vbox = QVBoxLayout(monitor_panel)
        mon_vbox.setContentsMargins(8, 8, 8, 8)
        mon_vbox.setSpacing(6)

        mon_hdr = QHBoxLayout()
        lbl_mon = QLabel("📺 MONITOR DE PROGRAMA (PGM 16:9) — Arraste os elementos CG com o mouse")
        lbl_mon.setStyleSheet("font-weight:700; color:#7CC6FE;")
        mon_hdr.addWidget(lbl_mon)
        mon_hdr.addStretch()

        # Botões rápidos sempre visíveis na tela para PNG 1, PNG 2 e GC Colegiado
        self.btn_quick_col = QPushButton("🏛 GC Colegiado")
        self.btn_quick_col.setCheckable(True)
        self.btn_quick_col.setToolTip("Ativar / Desativar GC de Órgão Colegiado no vídeo")
        self.btn_quick_col.toggled.connect(self._on_colegiado_visibility_toggled)
        mon_hdr.addWidget(self.btn_quick_col)

        self.btn_quick_png1 = QPushButton("🖼 PNG 1")
        self.btn_quick_png1.setCheckable(True)
        self.btn_quick_png1.setToolTip("Ligar / Desligar Camada PNG Sobreposta 1")
        self.btn_quick_png1.toggled.connect(lambda c: self._on_png_slot_visibility_toggled("png_slot_1", c))
        mon_hdr.addWidget(self.btn_quick_png1)

        self.btn_quick_png2 = QPushButton("🖼 PNG 2")
        self.btn_quick_png2.setCheckable(True)
        self.btn_quick_png2.setToolTip("Ligar / Desligar Camada PNG Sobreposta 2")
        self.btn_quick_png2.toggled.connect(lambda c: self._on_png_slot_visibility_toggled("png_slot_2", c))
        mon_hdr.addWidget(self.btn_quick_png2)

        self.chk_show_guides = QCheckBox("Guias CG")
        self.chk_show_guides.setChecked(True)
        self.chk_show_guides.toggled.connect(self._on_toggle_guides)
        mon_hdr.addWidget(self.chk_show_guides)
        mon_vbox.addLayout(mon_hdr)

        self.monitor = ProgramMonitorWidget(self.compositor)
        self.monitor.layer_selected.connect(self._on_monitor_layer_selected)
        self.monitor.layer_moved.connect(self._on_monitor_layer_moved)
        mon_vbox.addWidget(self.monitor, stretch=1)

        upper_layout.addWidget(monitor_panel, stretch=7)

        # 2B) Coluna da Direita — Lista Dinâmica de Canais & Plenário
        upper_layout.addWidget(self._build_plenary_column(), stretch=4)

        main_vsplit.addWidget(upper_widget)

        # 3) PAINEL INFERIOR EM ABAS (QTabWidget)
        tabs_wrapper = QWidget()
        tabs_layout = QVBoxLayout(tabs_wrapper)
        tabs_layout.setContentsMargins(10, 4, 10, 8)

        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_tab_ptz(), "🎛️ Controles PTZ")
        self.tabs.addTab(self._build_tab_cg_studio(), "🎨 Overlay / CG Studio")
        self.tabs.addTab(self._build_tab_png_colegiado(), "🖼️ PNGs & GC Colegiado")
        self.tabs.addTab(self._build_tab_outputs(), "🔌 Integrações & Saídas")
        self.tabs.addTab(self._build_tab_sgs_timer(), "⏱️ CG 2, API Pauta & Cronômetro")
        tabs_layout.addWidget(self.tabs)

        main_vsplit.addWidget(tabs_wrapper)
        main_vsplit.setStretchFactor(0, 60)
        main_vsplit.setStretchFactor(1, 40)
        root.addWidget(main_vsplit, stretch=1)

        # Barra de Status
        sb = QStatusBar()
        self.setStatusBar(sb)
        sb.showMessage(f"PlenárioTV Core Portable pronto • IP Local: {get_local_ip()}")

    def _build_top_bar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("TopBar")
        bar.setFixedHeight(52)
        h = QHBoxLayout(bar)
        h.setContentsMargins(14, 6, 14, 6)
        h.setSpacing(10)

        brand = QLabel("PLENÁRIOTV CORE")
        brand.setStyleSheet("font-size:15px; font-weight:800; color:#38BDF8; letter-spacing:1px;")
        h.addWidget(brand)

        # Status Link XR16
        self.lbl_xr16_status = QLabel("● XR16: Buscando (/xinfo UDP 10024)...")
        self.lbl_xr16_status.setObjectName("BadgeWarning")
        h.addWidget(self.lbl_xr16_status)

        # Papel da Instância (Principal / Colab) + Estado de Failover
        h.addWidget(QLabel("Instância:"))
        self.cmb_role = QComboBox()
        self.cmb_role.addItems(["Principal", "Colab"])
        self.cmb_role.setCurrentText(self.config.get("role", "Principal"))
        self.cmb_role.currentTextChanged.connect(self._on_role_changed)
        h.addWidget(self.cmb_role)

        self.lbl_failover_badge = QLabel("Principal (Ativo)")
        self.lbl_failover_badge.setObjectName("BadgeRolePrimary")
        h.addWidget(self.lbl_failover_badge)

        h.addStretch()

        # Seletor de Cenas / Sessões
        h.addWidget(QLabel("Cena / Sessão:"))
        self.cmb_scene = QComboBox()
        self.cmb_scene.addItems(["1ª Câmara", "2ª Câmara", "Pleno"])
        self.cmb_scene.setCurrentText(self.config.get("active_scene", "Pleno"))
        self.cmb_scene.currentTextChanged.connect(self._on_scene_changed)
        h.addWidget(self.cmb_scene)

        # Botão MODO: AUTO / MANUAL
        self.btn_mode = QPushButton("MODO: AUTO")
        self.btn_mode.setMinimumWidth(132)
        self.btn_mode.clicked.connect(self._on_toggle_mode)
        self._refresh_mode_button()
        h.addWidget(self.btn_mode)

        # Botão Salvar Cena
        self.btn_save_scene = QPushButton("💾 Salvar Cena")
        self.btn_save_scene.setObjectName("BtnPrimary")
        self.btn_save_scene.clicked.connect(self._on_save_scene)
        h.addWidget(self.btn_save_scene)

        return bar

    def _build_plenary_column(self) -> QFrame:
        panel = QFrame()
        panel.setObjectName("CardPanel")
        v = QVBoxLayout(panel)
        v.setContentsMargins(8, 8, 8, 8)
        v.setSpacing(6)

        hdr = QHBoxLayout()
        lbl = QLabel("🎙️ CANAIS XR16 & PLENÁRIO (Ordem Dinâmica)")
        lbl.setStyleSheet("font-weight:700; color:#7CC6FE;")
        hdr.addWidget(lbl)
        hdr.addStretch()
        self.lbl_queue_count = QLabel("Fila: 0")
        self.lbl_queue_count.setStyleSheet("color:#FBBF24; font-weight:700;")
        hdr.addWidget(self.lbl_queue_count)
        v.addLayout(hdr)

        self.channel_list = QListWidget()
        self.channel_list.setSpacing(3)
        self.channel_list.itemClicked.connect(self._on_channel_list_clicked)
        v.addWidget(self.channel_list, stretch=1)

        self._row_widgets: Dict[int, ChannelRowWidget] = {}
        self._current_sorted_ids: List[int] = []

        # Botões abaixo da lista: [✏ Editar Usuário] [📌 Fixar/Liberar] [✋ Limpar Fila]
        btns = QHBoxLayout()
        btns.setSpacing(6)

        self.btn_edit_user = QPushButton("✏ Editar Usuário")
        self.btn_edit_user.clicked.connect(self._on_edit_selected_channel)
        btns.addWidget(self.btn_edit_user)

        self.btn_pin_toggle = QPushButton("📌 Fixar/Liberar")
        self.btn_pin_toggle.clicked.connect(self._on_pin_selected_channel)
        btns.addWidget(self.btn_pin_toggle)

        self.btn_clear_queue = QPushButton("✋ Limpar Fila")
        self.btn_clear_queue.clicked.connect(self._on_clear_floor_queue)
        btns.addWidget(self.btn_clear_queue)

        v.addLayout(btns)
        return panel

    # -------------------------------------------------------------------------
    # Aba 1: 🎛️ Controles PTZ (Direcionais + Zoom + Brilho->Contraste->Cor->Temp->Gama)
    # -------------------------------------------------------------------------

    def _build_tab_ptz(self) -> QWidget:
        tab = QWidget()
        layout = QHBoxLayout(tab)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(16)

        # Bloco Esquerdo: D-Pad + Zoom Digital
        grp_ptz = QGroupBox("Movimentação & Zoom Digital (PTZ)")
        ptz_v = QVBoxLayout(grp_ptz)

        dpad = QGridLayout()
        dpad.setSpacing(6)
        btn_up = QPushButton("▲ Cima")
        btn_down = QPushButton("▼ Baixo")
        btn_left = QPushButton("◀ Esquerda")
        btn_right = QPushButton("▶ Direita")
        btn_center = QPushButton("⌖ Centro")
        btn_center.setObjectName("BtnPrimary")

        btn_up.clicked.connect(lambda: self._nudge_ptz(0.0, -0.15))
        btn_down.clicked.connect(lambda: self._nudge_ptz(0.0, 0.15))
        btn_left.clicked.connect(lambda: self._nudge_ptz(-0.15, 0.0))
        btn_right.clicked.connect(lambda: self._nudge_ptz(0.15, 0.0))
        btn_center.clicked.connect(self._center_ptz)

        dpad.addWidget(btn_up, 0, 1)
        dpad.addWidget(btn_left, 1, 0)
        dpad.addWidget(btn_center, 1, 1)
        dpad.addWidget(btn_right, 1, 2)
        dpad.addWidget(btn_down, 2, 1)
        ptz_v.addLayout(dpad)

        zoom_row = QHBoxLayout()
        zoom_row.addWidget(QLabel("Zoom Digital:"))
        self.sld_zoom = QSlider(Qt.Orientation.Horizontal)
        self.sld_zoom.setRange(100, 400)
        self.sld_zoom.setValue(int(self.ptz_settings.zoom * 100))
        self.lbl_zoom_val = QLabel(f"{self.ptz_settings.zoom:.2f}x")
        self.lbl_zoom_val.setFixedWidth(48)
        self.sld_zoom.valueChanged.connect(self._on_ptz_sliders_changed)
        zoom_row.addWidget(self.sld_zoom)
        zoom_row.addWidget(self.lbl_zoom_val)
        ptz_v.addLayout(zoom_row)

        cam_row = QHBoxLayout()
        cam_row.addWidget(QLabel("Câmera Local:"))
        self.cmb_local_cam = QComboBox()
        self._populate_local_cameras()
        self.cmb_local_cam.currentIndexChanged.connect(self._on_local_cam_changed)
        btn_refresh_cam = QPushButton("🔄")
        btn_refresh_cam.setFixedWidth(32)
        btn_refresh_cam.setToolTip("Atualizar webcams locais (DirectShow)")
        btn_refresh_cam.clicked.connect(self._populate_local_cameras)
        cam_row.addWidget(self.cmb_local_cam, stretch=1)
        cam_row.addWidget(btn_refresh_cam)
        ptz_v.addLayout(cam_row)

        btn_reset_ptz = QPushButton("↺ Resetar PTZ & Imagem")
        btn_reset_ptz.clicked.connect(self._reset_ptz_and_color)
        ptz_v.addWidget(btn_reset_ptz)

        layout.addWidget(grp_ptz, stretch=4)

        # Bloco Direito: Ajustes de Imagem na ordem exata:
        # Brilho -> Contraste -> Cor (Saturação) -> Temperatura de Cor -> Gama
        grp_img = QGroupBox("Ajustes de Imagem (Brilho → Contraste → Cor → Temperatura → Gama)")
        img_grid = QGridLayout(grp_img)
        img_grid.setSpacing(8)

        def _add_slider_row(row: int, title: str, min_v: int, max_v: int, cur_v: int, fmt_cb):
            lbl = QLabel(title)
            lbl.setFixedWidth(160)
            sld = QSlider(Qt.Orientation.Horizontal)
            sld.setRange(min_v, max_v)
            sld.setValue(cur_v)
            val_lbl = QLabel(fmt_cb(cur_v))
            val_lbl.setFixedWidth(56)
            val_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            sld.valueChanged.connect(lambda v: val_lbl.setText(fmt_cb(v)))
            sld.valueChanged.connect(self._on_ptz_sliders_changed)
            img_grid.addWidget(lbl, row, 0)
            img_grid.addWidget(sld, row, 1)
            img_grid.addWidget(val_lbl, row, 2)
            return sld, val_lbl

        self.sld_brightness, _ = _add_slider_row(0, "1. Brilho:", -100, 100, self.ptz_settings.brightness, lambda v: f"{v:+d}")
        self.sld_contrast, _ = _add_slider_row(1, "2. Contraste:", -100, 100, self.ptz_settings.contrast, lambda v: f"{v:+d}")
        self.sld_saturation, _ = _add_slider_row(2, "3. Cor (Saturação):", -100, 100, self.ptz_settings.saturation, lambda v: f"{v:+d}")
        self.sld_temperature, _ = _add_slider_row(3, "4. Temperatura de Cor:", -100, 100, self.ptz_settings.temperature, lambda v: f"{v:+d}K")
        self.sld_gamma, _ = _add_slider_row(4, "5. Gama:", 20, 300, int(self.ptz_settings.gamma * 100), lambda v: f"{v/100:.2f}")

        layout.addWidget(grp_img, stretch=7)
        return tab

    # -------------------------------------------------------------------------
    # Aba 2: 🎨 Overlay / CG Studio (Editor Completo de CG)
    # -------------------------------------------------------------------------

    def _build_tab_cg_studio(self) -> QWidget:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        container = QWidget()
        root = QHBoxLayout(container)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(12)

        # Painel Esquerdo: Controles Individuais das 5 Camadas (Exibir, AUTO/MANUAL, Duração, Fixar)
        grp_layers = QGroupBox("Camadas Ativas (Clique para editar no Estúdio)")
        layers_grid = QGridLayout(grp_layers)
        layers_grid.setSpacing(6)
        layers_grid.addWidget(QLabel("Elemento"), 0, 0)
        layers_grid.addWidget(QLabel("Exibir"), 0, 1)
        layers_grid.addWidget(QLabel("Modo"), 0, 2)
        layers_grid.addWidget(QLabel("Duração (s)"), 0, 3)
        layers_grid.addWidget(QLabel("Fixar"), 0, 4)

        self._layer_controls: Dict[str, Dict[str, Any]] = {}
        for row_idx, key in enumerate(["cg1", "cg2", "selo", "relogio", "cronometro"], start=1):
            btn_sel = QPushButton(LAYER_DISPLAY_NAMES[key])
            btn_sel.setCheckable(True)
            btn_sel.setChecked(key == self._selected_cg_layer)
            btn_sel.clicked.connect(lambda _checked, k=key: self._select_cg_layer(k))

            chk_vis = QCheckBox()
            chk_vis.toggled.connect(lambda state, k=key: self._on_layer_vis_toggled(k, state))

            btn_mode = QPushButton("AUTO")
            btn_mode.setFixedWidth(74)
            btn_mode.clicked.connect(lambda _c, k=key: self._on_layer_mode_toggled(k))

            spn_dur = QSpinBox()
            spn_dur.setRange(0, 300)
            spn_dur.setSuffix(" s")
            spn_dur.setFixedWidth(68)
            spn_dur.valueChanged.connect(lambda val, k=key: self._on_layer_duration_changed(k, val))

            btn_pin = QPushButton("📌 Fixar")
            btn_pin.setCheckable(True)
            btn_pin.setFixedWidth(74)
            btn_pin.toggled.connect(lambda state, k=key: self._on_layer_pinned_toggled(k, state))

            layers_grid.addWidget(btn_sel, row_idx, 0)
            layers_grid.addWidget(chk_vis, row_idx, 1, alignment=Qt.AlignmentFlag.AlignCenter)
            layers_grid.addWidget(btn_mode, row_idx, 2)
            layers_grid.addWidget(spn_dur, row_idx, 3)
            layers_grid.addWidget(btn_pin, row_idx, 4)

            self._layer_controls[key] = {
                "select": btn_sel,
                "visible": chk_vis,
                "mode": btn_mode,
                "duration": spn_dur,
                "pin": btn_pin,
            }

        root.addWidget(grp_layers, stretch=5)

        # Painel Direito: Estúdio Completo de Edição do CG Selecionado
        grp_studio = QGroupBox("Estúdio de Edição do Elemento Selecionado")
        studio_grid = QGridLayout(grp_studio)
        studio_grid.setSpacing(6)

        # --- Posicionamento & Limites (Bounding Box + Margens Internas) ---
        box_pos = QGroupBox("Posicionamento, Limites & Margens Internas (1920x1080)")
        pg = QGridLayout(box_pos)
        self.spn_x = QSpinBox(); self.spn_x.setRange(0, VIRTUAL_W)
        self.spn_y = QSpinBox(); self.spn_y.setRange(0, VIRTUAL_H)
        self.spn_w = QSpinBox(); self.spn_w.setRange(20, VIRTUAL_W)
        self.spn_h = QSpinBox(); self.spn_h.setRange(20, VIRTUAL_H)
        self.spn_m_top = QSpinBox(); self.spn_m_top.setRange(0, 300)
        self.spn_m_bot = QSpinBox(); self.spn_m_bot.setRange(0, 300)
        self.spn_m_left = QSpinBox(); self.spn_m_left.setRange(0, 500)
        self.spn_m_right = QSpinBox(); self.spn_m_right.setRange(0, 500)

        for sp in (self.spn_x, self.spn_y, self.spn_w, self.spn_h, self.spn_m_top, self.spn_m_bot, self.spn_m_left, self.spn_m_right):
            sp.valueChanged.connect(self._apply_studio_controls_to_layer)

        pg.addWidget(QLabel("X:"), 0, 0); pg.addWidget(self.spn_x, 0, 1)
        pg.addWidget(QLabel("Y:"), 0, 2); pg.addWidget(self.spn_y, 0, 3)
        pg.addWidget(QLabel("Largura:"), 0, 4); pg.addWidget(self.spn_w, 0, 5)
        pg.addWidget(QLabel("Altura:"), 0, 6); pg.addWidget(self.spn_h, 0, 7)

        pg.addWidget(QLabel("Marg. Sup:"), 1, 0); pg.addWidget(self.spn_m_top, 1, 1)
        pg.addWidget(QLabel("Marg. Inf:"), 1, 2); pg.addWidget(self.spn_m_bot, 1, 3)
        pg.addWidget(QLabel("Marg. Início:"), 1, 4); pg.addWidget(self.spn_m_left, 1, 5)
        pg.addWidget(QLabel("Marg. Fim:"), 1, 6); pg.addWidget(self.spn_m_right, 1, 7)
        studio_grid.addWidget(box_pos, 0, 0, 1, 2)

        # --- Animações de Entrada e Saída ---
        box_anim = QGroupBox("Animações de Entrada e Saída")
        ag = QGridLayout(box_anim)
        self.cmb_anim = QComboBox()
        for code, label in ANIM_TYPES:
            self.cmb_anim.addItem(label, code)
        self.spn_anim_ms = QSpinBox(); self.spn_anim_ms.setRange(0, 3000); self.spn_anim_ms.setSuffix(" ms")
        self.spn_text_delay = QSpinBox(); self.spn_text_delay.setRange(0, 2000); self.spn_text_delay.setSuffix(" ms")
        self.cmb_anim.currentIndexChanged.connect(self._apply_studio_controls_to_layer)
        self.spn_anim_ms.valueChanged.connect(self._apply_studio_controls_to_layer)
        self.spn_text_delay.valueChanged.connect(self._apply_studio_controls_to_layer)

        ag.addWidget(QLabel("Tipo:"), 0, 0); ag.addWidget(self.cmb_anim, 0, 1)
        ag.addWidget(QLabel("Duração:"), 1, 0); ag.addWidget(self.spn_anim_ms, 1, 1)
        ag.addWidget(QLabel("Atraso Texto:"), 2, 0); ag.addWidget(self.spn_text_delay, 2, 1)
        studio_grid.addWidget(box_anim, 1, 0)

        # --- Tipografia Rica ---
        box_typo = QGroupBox("Tipografia Rica & Alinhamento")
        tg = QGridLayout(box_typo)
        self.cmb_font = QFontComboBox()
        self.spn_font_size = QSpinBox(); self.spn_font_size.setRange(10, 160); self.spn_font_size.setSuffix(" px")
        self.btn_font_color = QPushButton("Cor Texto")
        self.btn_font_color.clicked.connect(self._pick_font_color)

        self.btn_bold = QPushButton("B"); self.btn_bold.setCheckable(True); self.btn_bold.setFixedWidth(34)
        self.btn_italic = QPushButton("I"); self.btn_italic.setCheckable(True); self.btn_italic.setFixedWidth(34)
        self.btn_strike = QPushButton("S"); self.btn_strike.setCheckable(True); self.btn_strike.setFixedWidth(34)

        self.cmb_align_h = QComboBox()
        self.cmb_align_h.addItem("Esquerda", "left")
        self.cmb_align_h.addItem("Centro", "center")
        self.cmb_align_h.addItem("Direita", "right")
        self.cmb_align_v = QComboBox()
        self.cmb_align_v.addItem("Topo", "top")
        self.cmb_align_v.addItem("Meio", "middle")
        self.cmb_align_v.addItem("Base", "bottom")

        for w in (self.cmb_font, self.spn_font_size, self.cmb_align_h, self.cmb_align_v):
            if hasattr(w, "currentIndexChanged"):
                w.currentIndexChanged.connect(self._apply_studio_controls_to_layer)
            elif hasattr(w, "valueChanged"):
                w.valueChanged.connect(self._apply_studio_controls_to_layer)
        for b in (self.btn_bold, self.btn_italic, self.btn_strike):
            b.toggled.connect(self._apply_studio_controls_to_layer)

        tg.addWidget(self.cmb_font, 0, 0, 1, 3)
        tg.addWidget(self.spn_font_size, 0, 3)
        style_row = QHBoxLayout()
        style_row.addWidget(self.btn_bold)
        style_row.addWidget(self.btn_italic)
        style_row.addWidget(self.btn_strike)
        style_row.addWidget(self.btn_font_color)
        tg.addLayout(style_row, 1, 0, 1, 4)
        tg.addWidget(QLabel("Alinh. H:"), 2, 0); tg.addWidget(self.cmb_align_h, 2, 1)
        tg.addWidget(QLabel("Alinh. V:"), 2, 2); tg.addWidget(self.cmb_align_v, 2, 3)
        studio_grid.addWidget(box_typo, 1, 1)

        # --- Fundo e Mídia (Cor Sólida / Sem Fundo / PNG ou Sequência Animada) ---
        box_bg = QGroupBox("Fundo e Mídia (Cor Sólida / Transparente / PNG Customizado / Sequência Animada)")
        bgg = QHBoxLayout(box_bg)
        self.cmb_bg_mode = QComboBox()
        self.cmb_bg_mode.addItem("Cor Sólida", "solid")
        self.cmb_bg_mode.addItem("Sem Fundo (Transparente)", "none")
        self.cmb_bg_mode.addItem("Imagem PNG / Sequência Animada", "image")
        self.cmb_bg_mode.currentIndexChanged.connect(self._apply_studio_controls_to_layer)

        self.btn_bg_color = QPushButton("Cor Fundo")
        self.btn_bg_color.clicked.connect(self._pick_bg_color)

        self.spn_bg_opacity = QSpinBox()
        self.spn_bg_opacity.setRange(0, 255)
        self.spn_bg_opacity.setPrefix("Alpha: ")
        self.spn_bg_opacity.valueChanged.connect(self._apply_studio_controls_to_layer)

        self.ed_media_path = QLineEdit()
        self.ed_media_path.setPlaceholderText("./assets/cg1_bar.png ou pasta de sequência PNG...")
        self.ed_media_path.editingFinished.connect(self._apply_studio_controls_to_layer)

        btn_pick_png = QPushButton("📂 PNG/GIF")
        btn_pick_png.clicked.connect(self._pick_media_file)
        btn_pick_seq = QPushButton("🎞 Pasta Seq.")
        btn_pick_seq.clicked.connect(self._pick_media_sequence_dir)

        bgg.addWidget(self.cmb_bg_mode)
        bgg.addWidget(self.btn_bg_color)
        bgg.addWidget(self.spn_bg_opacity)
        bgg.addWidget(self.ed_media_path, stretch=1)
        bgg.addWidget(btn_pick_png)
        bgg.addWidget(btn_pick_seq)
        studio_grid.addWidget(box_bg, 2, 0, 1, 2)

        root.addWidget(grp_studio, stretch=9)
        scroll.setWidget(container)
        return scroll

    # -------------------------------------------------------------------------
    # Aba 3: 🖼️ PNGs Sobrepostos (2 Slots Alfa) & GC Órgão Colegiado (1ª / 2ª / Pleno)
    # -------------------------------------------------------------------------

    def _build_tab_png_colegiado(self) -> QWidget:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        container = QWidget()
        root = QHBoxLayout(container)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(12)

        # ---- PAINEL ESQUERDO: GC ÓRGÃO COLEGIADO (1ª Câmara / 2ª Câmara / Pleno) ----
        grp_col = QGroupBox("🏛️ GC Órgão Colegiado (1ª Câmara / 2ª Câmara / Pleno)")
        col_v = QVBoxLayout(grp_col)
        col_v.setSpacing(8)

        # Barra de seleção rápida + botão Ativar/Desativar no vídeo
        sel_row = QHBoxLayout()
        sel_row.setSpacing(6)
        self._col_option_btns: Dict[str, QPushButton] = {}
        for opt in COLEGIADO_OPTIONS:
            btn = QPushButton(opt)
            btn.setCheckable(True)
            btn.clicked.connect(lambda _c, o=opt: self._on_select_colegiado_option(o))
            sel_row.addWidget(btn)
            self._col_option_btns[opt] = btn

        self.btn_col_onair = QPushButton("📺 Exibir no Vídeo")
        self.btn_col_onair.setCheckable(True)
        self.btn_col_onair.toggled.connect(self._on_colegiado_visibility_toggled)
        sel_row.addWidget(self.btn_col_onair)
        col_v.addLayout(sel_row)

        # Campos de personalização salvos individualmente por opção (1ª Câmara / 2ª Câmara / Pleno)
        cg = QGridLayout()
        cg.setSpacing(6)

        self.ed_col_text = QLineEdit()
        self.ed_col_text.setPlaceholderText("Texto exibido no GC (suporta <b>negrito</b>, <i>itálico</i>)...")
        self.ed_col_text.textChanged.connect(self._on_colegiado_fields_changed)
        cg.addWidget(QLabel("Texto:"), 0, 0)
        cg.addWidget(self.ed_col_text, 0, 1, 1, 5)

        self.cmb_col_font = QFontComboBox()
        self.spn_col_size = QSpinBox(); self.spn_col_size.setRange(12, 120); self.spn_col_size.setSuffix(" px")
        self.btn_col_bold = QPushButton("B"); self.btn_col_bold.setCheckable(True); self.btn_col_bold.setFixedWidth(30)
        self.btn_col_italic = QPushButton("I"); self.btn_col_italic.setCheckable(True); self.btn_col_italic.setFixedWidth(30)
        self.btn_col_txt_color = QPushButton("Cor Texto")
        self.btn_col_txt_color.clicked.connect(self._pick_colegiado_text_color)

        self.cmb_col_font.currentIndexChanged.connect(self._on_colegiado_fields_changed)
        self.spn_col_size.valueChanged.connect(self._on_colegiado_fields_changed)
        self.btn_col_bold.toggled.connect(self._on_colegiado_fields_changed)
        self.btn_col_italic.toggled.connect(self._on_colegiado_fields_changed)

        cg.addWidget(QLabel("Fonte:"), 1, 0)
        cg.addWidget(self.cmb_col_font, 1, 1, 1, 2)
        cg.addWidget(self.spn_col_size, 1, 3)
        style_h = QHBoxLayout()
        style_h.setSpacing(4)
        style_h.addWidget(self.btn_col_bold)
        style_h.addWidget(self.btn_col_italic)
        style_h.addWidget(self.btn_col_txt_color)
        cg.addLayout(style_h, 1, 4, 1, 2)

        self.cmb_col_bg_mode = QComboBox()
        self.cmb_col_bg_mode.addItem("Cor Sólida", "solid")
        self.cmb_col_bg_mode.addItem("Faixa Gráfica PNG", "image")
        self.cmb_col_bg_mode.addItem("Sem Fundo", "none")
        self.cmb_col_bg_mode.currentIndexChanged.connect(self._on_colegiado_fields_changed)

        self.btn_col_bg_color = QPushButton("Cor Fundo")
        self.btn_col_bg_color.clicked.connect(self._pick_colegiado_bg_color)
        self.spn_col_bg_alpha = QSpinBox()
        self.spn_col_bg_alpha.setRange(0, 255)
        self.spn_col_bg_alpha.setPrefix("Opac.: ")
        self.spn_col_bg_alpha.valueChanged.connect(self._on_colegiado_fields_changed)
        self.btn_col_bg_png = QPushButton("📂 Faixa PNG")
        self.btn_col_bg_png.clicked.connect(self._pick_colegiado_bg_png)

        cg.addWidget(QLabel("Fundo:"), 2, 0)
        cg.addWidget(self.cmb_col_bg_mode, 2, 1, 1, 2)
        cg.addWidget(self.btn_col_bg_color, 2, 3)
        cg.addWidget(self.spn_col_bg_alpha, 2, 4)
        cg.addWidget(self.btn_col_bg_png, 2, 5)

        self.spn_col_x = QSpinBox(); self.spn_col_x.setRange(0, VIRTUAL_W)
        self.spn_col_y = QSpinBox(); self.spn_col_y.setRange(0, VIRTUAL_H)
        self.spn_col_w = QSpinBox(); self.spn_col_w.setRange(80, VIRTUAL_W)
        self.spn_col_h = QSpinBox(); self.spn_col_h.setRange(28, VIRTUAL_H)
        for sp in (self.spn_col_x, self.spn_col_y, self.spn_col_w, self.spn_col_h):
            sp.valueChanged.connect(self._on_colegiado_fields_changed)

        cg.addWidget(QLabel("X:"), 3, 0); cg.addWidget(self.spn_col_x, 3, 1)
        cg.addWidget(QLabel("Y:"), 3, 2); cg.addWidget(self.spn_col_y, 3, 3)
        cg.addWidget(QLabel("Larg./Alt.:"), 3, 4)
        wh_row = QHBoxLayout()
        wh_row.setSpacing(4)
        wh_row.addWidget(self.spn_col_w)
        wh_row.addWidget(self.spn_col_h)
        cg.addLayout(wh_row, 3, 5)

        col_v.addLayout(cg)
        root.addWidget(grp_col, stretch=6)

        # ---- PAINEL DIREITO: 2 SLOTS INDEPENDENTES DE IMAGEM PNG COM CANAL ALFA ----
        grp_pngs = QGroupBox("🖼️ Camadas PNG Sobrepostas (Canal Alfa — QR Code, Avisos, Selos)")
        pngs_v = QVBoxLayout(grp_pngs)
        pngs_v.setSpacing(8)

        self._png_slot_widgets: Dict[str, Dict[str, Any]] = {}
        for idx_s, slot_key in enumerate(PNG_SLOT_KEYS, start=1):
            card = QFrame()
            card.setObjectName("CardPanel")
            g = QGridLayout(card)
            g.setContentsMargins(8, 6, 8, 6)
            g.setSpacing(6)

            chk_on = QCheckBox(f"Exibir PNG {idx_s} no vídeo")
            chk_on.setStyleSheet("font-weight:700; color:#7CC6FE;")
            chk_on.toggled.connect(lambda c, k=slot_key: self._on_png_slot_visibility_toggled(k, c))

            ed_path = QLineEdit()
            ed_path.setPlaceholderText(f"Selecione um arquivo .png com transparência (Slot {idx_s})...")
            ed_path.setReadOnly(True)

            btn_load = QPushButton("📂 Carregar .PNG")
            btn_load.clicked.connect(lambda _c, k=slot_key: self._pick_png_slot_file(k))
            btn_clear = QPushButton("✕")
            btn_clear.setFixedWidth(30)
            btn_clear.setToolTip("Limpar imagem deste slot")
            btn_clear.clicked.connect(lambda _c, k=slot_key: self._clear_png_slot(k))

            spn_x = QSpinBox(); spn_x.setRange(0, VIRTUAL_W); spn_x.setPrefix("X: ")
            spn_y = QSpinBox(); spn_y.setRange(0, VIRTUAL_H); spn_y.setPrefix("Y: ")
            spn_scale = QSpinBox(); spn_scale.setRange(10, 300); spn_scale.setSuffix(" %"); spn_scale.setPrefix("Escala: ")
            spn_alpha = QSpinBox(); spn_alpha.setRange(0, 255); spn_alpha.setPrefix("Opac.: ")

            for sp in (spn_x, spn_y, spn_scale, spn_alpha):
                sp.valueChanged.connect(lambda _v, k=slot_key: self._on_png_slot_params_changed(k))

            g.addWidget(chk_on, 0, 0, 1, 2)
            g.addWidget(ed_path, 0, 2, 1, 2)
            g.addWidget(btn_load, 0, 4)
            g.addWidget(btn_clear, 0, 5)
            g.addWidget(spn_x, 1, 0, 1, 2)
            g.addWidget(spn_y, 1, 2)
            g.addWidget(spn_scale, 1, 3, 1, 2)
            g.addWidget(spn_alpha, 1, 5)

            pngs_v.addWidget(card)
            self._png_slot_widgets[slot_key] = {
                "visible": chk_on,
                "path": ed_path,
                "x": spn_x,
                "y": spn_y,
                "scale": spn_scale,
                "opacity": spn_alpha,
            }

        root.addWidget(grp_pngs, stretch=6)
        scroll.setWidget(container)
        return scroll

    # -------------------------------------------------------------------------
    # Aba 4: 🔌 Integrações & Saídas (VirtualCam, MJPEG/RTSP/NDI, Retorno Meet)
    # -------------------------------------------------------------------------

    def _build_tab_outputs(self) -> QWidget:
        tab = QWidget()
        layout = QGridLayout(tab)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(12)

        # 1) Webcam Virtual (Google Meet)
        grp_vcam = QGroupBox("📹 Webcam Virtual (pyvirtualcam / OBS Virtual Camera → Google Meet)")
        vl = QVBoxLayout(grp_vcam)
        self.btn_vcam = QPushButton("▶ Iniciar Webcam Virtual")
        self.btn_vcam.setCheckable(True)
        self.btn_vcam.toggled.connect(self._toggle_virtual_cam)
        self.lbl_vcam_status = QLabel("Status: Parada")
        vl.addWidget(self.btn_vcam)
        vl.addWidget(self.lbl_vcam_status)
        vl.addStretch()
        layout.addWidget(grp_vcam, 0, 0)

        # 2) Servidor Streaming de Saída (MJPEG / RTSP / NDI para OBS & VLC)
        grp_stream = QGroupBox("📡 Servidor de Streaming de Saída (OBS Studio / VLC via IP Local)")
        sg = QGridLayout(grp_stream)

        # MJPEG
        self.spn_mjpeg_port = QSpinBox()
        self.spn_mjpeg_port.setRange(1024, 65535)
        self.spn_mjpeg_port.setValue(int(self.config["outputs"].get("mjpeg_port", 8080)))
        self.btn_mjpeg = QPushButton("▶ Iniciar MJPEG")
        self.btn_mjpeg.setCheckable(True)
        self.btn_mjpeg.toggled.connect(self._toggle_mjpeg_output)
        self.ed_mjpeg_url = QLineEdit(f"http://{get_local_ip()}:{self.spn_mjpeg_port.value()}/stream.mjpg")
        self.ed_mjpeg_url.setReadOnly(True)
        btn_copy_mjpeg = QPushButton("📋 Copiar URL")
        btn_copy_mjpeg.clicked.connect(lambda: QApplication.clipboard().setText(self.ed_mjpeg_url.text()))

        sg.addWidget(QLabel("MJPEG Porta:"), 0, 0)
        sg.addWidget(self.spn_mjpeg_port, 0, 1)
        sg.addWidget(self.btn_mjpeg, 0, 2)
        sg.addWidget(self.ed_mjpeg_url, 0, 3)
        sg.addWidget(btn_copy_mjpeg, 0, 4)

        # RTSP
        self.ed_rtsp_url = QLineEdit(self.config["outputs"].get("rtsp_url", "rtsp://127.0.0.1:8554/plenariotv"))
        self.btn_rtsp = QPushButton("▶ Iniciar RTSP")
        self.btn_rtsp.setCheckable(True)
        self.btn_rtsp.toggled.connect(self._toggle_rtsp_output)
        self.lbl_rtsp_status = QLabel("Parado")
        sg.addWidget(QLabel("RTSP URL:"), 1, 0)
        sg.addWidget(self.ed_rtsp_url, 1, 1, 1, 2)
        sg.addWidget(self.btn_rtsp, 1, 3)
        sg.addWidget(self.lbl_rtsp_status, 1, 4)

        # NDI
        self.ed_ndi_name = QLineEdit(self.config["outputs"].get("ndi_name", "PlenárioTV Core Broadcast (TCE-PE)"))
        self.btn_ndi = QPushButton("▶ Iniciar NDI")
        self.btn_ndi.setCheckable(True)
        self.btn_ndi.toggled.connect(self._toggle_ndi_output)
        self.lbl_ndi_status = QLabel("Parado")
        sg.addWidget(QLabel("Fonte NDI:"), 2, 0)
        sg.addWidget(self.ed_ndi_name, 2, 1, 1, 2)
        sg.addWidget(self.btn_ndi, 2, 3)
        sg.addWidget(self.lbl_ndi_status, 2, 4)

        layout.addWidget(grp_stream, 0, 1, 1, 2)

        # 3) Retorno de Áudio do Google Meet na XR16
        grp_meet = QGroupBox("🎧 Retorno de Áudio do Google Meet (Mesa Behringer XR16)")
        mh = QHBoxLayout(grp_meet)
        mh.addWidget(QLabel("Canal XR16 reservado para retorno do Google Meet:"))
        self.cmb_meet_ch = QComboBox()
        for ch in range(1, 17):
            self.cmb_meet_ch.addItem(f"Canal {ch:02d} (/ch/{ch:02d}/mix/on)", ch)
        cur_meet = int(self.config["xr16"].get("meet_return_channel", 12))
        idx = self.cmb_meet_ch.findData(cur_meet)
        if idx >= 0:
            self.cmb_meet_ch.setCurrentIndex(idx)
        self.cmb_meet_ch.currentIndexChanged.connect(self._on_meet_channel_changed)
        mh.addWidget(self.cmb_meet_ch)
        mh.addWidget(QLabel("(Excluído do corte automático de câmeras locais)"))
        mh.addStretch()
        layout.addWidget(grp_meet, 1, 0, 1, 3)

        return tab

    # -------------------------------------------------------------------------
    # Aba 4: ⏱️ CG 2, API Pauta (SGS TCE-PE) & Cronômetro
    # -------------------------------------------------------------------------

    def _build_tab_sgs_timer(self) -> QWidget:
        tab = QWidget()
        layout = QHBoxLayout(tab)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(12)

        # Bloco 1: API Pública do SGS (TCE-PE)
        grp_sgs = QGroupBox("🌐 API Pública SGS (TCE-PE) — Processo Atual em Pauta")
        sg = QGridLayout(grp_sgs)
        sgs_cfg = self.config.get("sgs_api", {})

        self.ed_sgs_url = QLineEdit(sgs_cfg.get("base_url", DEFAULT_SGS_BASE_URL))
        self.dt_sgs_date = QDateEdit()
        self.dt_sgs_date.setCalendarPopup(True)
        self.dt_sgs_date.setDisplayFormat("yyyy-MM-dd")
        self.dt_sgs_date.setDate(QDate.currentDate())

        self.lbl_sgs_colegiado = QLabel(map_scene_to_colegiado(self.config.get("active_scene", "Pleno")))
        self.lbl_sgs_colegiado.setStyleSheet("color:#38BDF8; font-weight:700;")

        self.btn_sgs_fetch = QPushButton("🔄 Buscar Processo Atual")
        self.btn_sgs_fetch.setObjectName("BtnPrimary")
        self.btn_sgs_fetch.clicked.connect(self._trigger_sgs_fetch)

        self.chk_sgs_autopoll = QCheckBox("Polling Automático")
        self.chk_sgs_autopoll.setChecked(bool(sgs_cfg.get("auto_poll", False)))
        self.chk_sgs_autopoll.toggled.connect(self._on_sgs_autopoll_toggled)

        self.spn_sgs_interval = QSpinBox()
        self.spn_sgs_interval.setRange(5, 300)
        self.spn_sgs_interval.setValue(int(sgs_cfg.get("poll_interval_sec", 15)))
        self.spn_sgs_interval.setSuffix(" s")
        self.spn_sgs_interval.valueChanged.connect(self._on_sgs_interval_changed)

        self.chk_sgs_autopublish = QCheckBox("Publicar direto no CG 2")
        self.chk_sgs_autopublish.setChecked(bool(sgs_cfg.get("auto_publish_cg2", True)))

        self.lbl_sgs_state = QLabel("Aguardando consulta...")
        self.lbl_sgs_state.setStyleSheet("color:#94A3B8; font-size:11px;")

        sg.addWidget(QLabel("Base URL:"), 0, 0)
        sg.addWidget(self.ed_sgs_url, 0, 1, 1, 3)
        sg.addWidget(QLabel("Data Sessão:"), 1, 0)
        sg.addWidget(self.dt_sgs_date, 1, 1)
        sg.addWidget(QLabel("Colegiado (Cena):"), 1, 2)
        sg.addWidget(self.lbl_sgs_colegiado, 1, 3)
        sg.addWidget(self.chk_sgs_autopoll, 2, 0, 1, 2)
        sg.addWidget(self.spn_sgs_interval, 2, 2)
        sg.addWidget(self.chk_sgs_autopublish, 2, 3)
        sg.addWidget(self.btn_sgs_fetch, 3, 0, 1, 4)
        sg.addWidget(self.lbl_sgs_state, 4, 0, 1, 4)
        layout.addWidget(grp_sgs, stretch=5)

        # Bloco 2: Edição Manual do CG 2 (com trava de caracteres/linha + [📤 Enviar Texto])
        grp_cg2 = QGroupBox("📝 Edição Manual do CG 2 (Atualiza ao vivo apenas ao clicar Enviar)")
        cg2_v = QVBoxLayout(grp_cg2)

        top_cg2 = QHBoxLayout()
        top_cg2.addWidget(QLabel("Trava caract./linha:"))
        self.spn_cg2_maxchars = QSpinBox()
        self.spn_cg2_maxchars.setRange(20, 200)
        self.spn_cg2_maxchars.setValue(int(sgs_cfg.get("max_chars_per_line", 85)))
        top_cg2.addWidget(self.spn_cg2_maxchars)

        btn_b = QPushButton("<b>B</b>"); btn_b.setFixedWidth(30)
        btn_i = QPushButton("<i>I</i>"); btn_i.setFixedWidth(30)
        btn_s = QPushButton("<s>S</s>"); btn_s.setFixedWidth(30)
        btn_b.clicked.connect(lambda: self._wrap_cg2_selection("b"))
        btn_i.clicked.connect(lambda: self._wrap_cg2_selection("i"))
        btn_s.clicked.connect(lambda: self._wrap_cg2_selection("s"))
        top_cg2.addWidget(btn_b)
        top_cg2.addWidget(btn_i)
        top_cg2.addWidget(btn_s)
        top_cg2.addStretch()
        cg2_v.addLayout(top_cg2)

        self.txt_cg2_editor = QPlainTextEdit()
        self.txt_cg2_editor.setPlaceholderText("Digite a pauta geral ou busque via API SGS...\nClique em [Enviar Texto] para ir ao ar.")
        self.txt_cg2_editor.textChanged.connect(self._enforce_cg2_line_limit)
        cg2_v.addWidget(self.txt_cg2_editor)

        cg2_btns = QHBoxLayout()
        self.btn_send_cg2 = QPushButton("📤 Enviar Texto")
        self.btn_send_cg2.setObjectName("BtnSuccess")
        self.btn_send_cg2.clicked.connect(self._on_send_cg2_manual)
        btn_clear_cg2 = QPushButton("Limpar CG 2")
        btn_clear_cg2.clicked.connect(self._on_clear_cg2)
        cg2_btns.addWidget(self.btn_send_cg2)
        cg2_btns.addWidget(btn_clear_cg2)
        cg2_v.addLayout(cg2_btns)
        layout.addWidget(grp_cg2, stretch=5)

        # Bloco 3: Relógio & Cronômetro de Sessão/Fala
        grp_timer = QGroupBox("⏱️ Relógio & Cronômetro de Fala")
        tv = QVBoxLayout(grp_timer)

        self.lbl_timer_big = QLabel("00:00:00")
        self.lbl_timer_big.setObjectName("TimerDisplay")
        self.lbl_timer_big.setAlignment(Qt.AlignmentFlag.AlignCenter)
        tv.addWidget(self.lbl_timer_big)

        lim_row = QHBoxLayout()
        lim_row.addWidget(QLabel("Limite:"))
        self.spn_lim_min = QSpinBox(); self.spn_lim_min.setRange(0, 180); self.spn_lim_min.setSuffix(" min")
        self.spn_lim_sec = QSpinBox(); self.spn_lim_sec.setRange(0, 59); self.spn_lim_sec.setSuffix(" s")
        t_cfg = self.config.get("timer", {})
        self.spn_lim_min.setValue(int(t_cfg.get("limit_minutes", 5)))
        self.spn_lim_sec.setValue(int(t_cfg.get("limit_seconds", 0)))
        self.spn_lim_min.valueChanged.connect(self._on_timer_limit_changed)
        self.spn_lim_sec.valueChanged.connect(self._on_timer_limit_changed)
        lim_row.addWidget(self.spn_lim_min)
        lim_row.addWidget(self.spn_lim_sec)
        tv.addLayout(lim_row)

        t_btns = QHBoxLayout()
        btn_start = QPushButton("▶ Iniciar")
        btn_start.setObjectName("BtnSuccess")
        btn_pause = QPushButton("⏸ Pausar")
        btn_reset = QPushButton("↺ Zerar")
        btn_reset.setObjectName("BtnDanger")
        btn_start.clicked.connect(self._on_timer_start)
        btn_pause.clicked.connect(self._on_timer_pause)
        btn_reset.clicked.connect(self._on_timer_reset)
        t_btns.addWidget(btn_start)
        t_btns.addWidget(btn_pause)
        t_btns.addWidget(btn_reset)
        tv.addLayout(t_btns)

        self.chk_clock_quick = QCheckBox("Exibir Relógio (Hora Certa 1 Hz)")
        self.chk_clock_quick.setChecked(self.overlay_engine.layers["relogio"].visible)
        self.chk_clock_quick.toggled.connect(lambda st: self._on_layer_vis_toggled("relogio", st))
        tv.addWidget(self.chk_clock_quick)

        layout.addWidget(grp_timer, stretch=3)
        return tab

    # -------------------------------------------------------------------------
    # Inicialização de Subsistemas (XR16, Rede UDP, Failover, Câmera Local)
    # -------------------------------------------------------------------------

    def _init_subsystems(self) -> None:
        xr_cfg = self.config.get("xr16", {})
        net_cfg = self.config.get("network", {})

        # 1) Captura da Câmera Local do Servidor via PySide6.QtMultimedia nativo
        #    (instanciada e iniciada ESTRITAMENTE na GUI Thread do Qt com parent=self)
        self.local_capturer = LocalVideoCapturer(
            source_type="webcam",
            camera_name=str(self.config.get("local_camera_name", "")),
            width=1280,
            height=720,
            fps=self.out_fps,
            on_qimage=self._on_local_camera_qimage,
            on_frame=self._on_local_camera_frame,
            on_status=self._on_local_camera_status,
            parent=self,
        )
        # Inicia na GUI Thread assim que o loop de eventos Qt estiver ativo
        QTimer.singleShot(0, self.local_capturer.start)

        # 2) Cliente OSC Behringer XR16 (porta UDP 10024)
        self.xr16 = XR16Client(
            host=str(xr_cfg.get("host", "")),
            port=int(xr_cfg.get("port", 10024)),
            num_channels=int(xr_cfg.get("num_channels", 11)),
            keepalive_sec=float(xr_cfg.get("keepalive_sec", 6.0)),
            on_connection_changed=lambda ok, ip, info: self.signals.xr16_status_changed.emit(ok, ip, info),
            on_channel_mute_changed=lambda ch, is_open: self.signals.channel_mute_updated.emit(ch, is_open),
            on_vu_levels=lambda lvls: self.signals.vu_levels_updated.emit(lvls),
        )

        # 3) Servidor de Rede UDP (Discovery 5000, Controle 5001, Vídeo 5003/5004, Áudio 5005)
        self.net_server = CoreNetworkServer(
            discovery_port=int(net_cfg.get("discovery_port", 5000)),
            control_port=int(net_cfg.get("control_port", 5001)),
            ingest_port=int(net_cfg.get("video_ingest_port", 5003)),
            return_port=int(net_cfg.get("video_return_port", 5004)),
            audio_port=int(net_cfg.get("audio_loopback_port", 5005)),
            on_client_command=lambda cmd, ch, ip, msg: self.signals.client_command_received.emit(cmd, ch, ip, msg),
            on_client_video_frame=self._on_remote_video_jpeg,
        )

        # 4) Gerenciador de Failover Principal / Colab (UDP Porta 5002)
        self.failover = CoreFailoverManager(
            role=self.config.get("role", "Principal"),
            port=int(net_cfg.get("failover_port", 5002)),
            peer_ip=str(net_cfg.get("failover_peer_ip", "255.255.255.255")),
            timeout_sec=float(net_cfg.get("failover_timeout_sec", 2.0)),
            get_state_cb=self._export_failover_state,
            on_state_sync=lambda st: self.signals.failover_state_received.emit(st),
            on_authority_changed=lambda active, label: self.signals.failover_authority_changed.emit(active, label),
        )

        is_auth = self.failover.is_active_authority
        self.xr16.set_authority(is_auth)
        self.net_server.set_authority(is_auth, self.failover.role)

        self.xr16.start()
        self.net_server.start()
        self.failover.start()

    # -------------------------------------------------------------------------
    # Callbacks de Vídeo & Renderização do Programa (25–30 FPS)
    # -------------------------------------------------------------------------

    def _on_local_camera_status(self, msg: str) -> None:
        if msg:
            self.signals.status_toast.emit(f"📷 {msg}")

    def _on_local_camera_qimage(self, qimg: QImage) -> None:
        with self._frame_lock:
            self._local_qimage = qimg

    def _on_local_camera_frame(self, frame_rgb) -> None:
        with self._frame_lock:
            self._local_frame_rgb = frame_rgb

    def _ptz_is_neutral(self) -> bool:
        p = self.ptz_settings
        return (
            abs(p.zoom - 1.0) < 1e-3
            and abs(p.pan) < 1e-3
            and abs(p.tilt) < 1e-3
            and p.brightness == 0
            and p.contrast == 0
            and p.saturation == 0
            and p.temperature == 0
            and abs(p.gamma - 1.0) < 1e-3
        )

    def _on_remote_video_jpeg(self, channel: int, jpeg_bytes: bytes) -> None:
        try:
            import cv2  # type: ignore
            import numpy as np  # type: ignore

            arr = np.frombuffer(jpeg_bytes, dtype=np.uint8)
            frame_bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
            if frame_bgr is not None:
                frame_rgb = bgr_to_contiguous_rgb(frame_bgr)
                with self._frame_lock:
                    self._channel_frames_rgb[channel] = frame_rgb
        except Exception as exc:
            logger.debug("Erro ao decodificar JPEG remoto do canal %d: %s", channel, exc)

    def _tick_program_render(self) -> None:
        active_ch = self.channel_mgr.active_video_channel

        # Se mudou o canal ativo no Programa, aciona CG 1 automaticamente (modo AUTO)
        if active_ch != self._last_program_channel:
            self._last_program_channel = active_ch
            if active_ch > 0:
                ch_st = self.channel_mgr.get_channel(active_ch)
                if ch_st:
                    self.overlay_engine.trigger_cg1_for_speaker(ch_st.formatted_cg1_text())
            else:
                self.overlay_engine.trigger_cg1_for_speaker("")

        # Seleciona quadro fonte (Warm Stream do PlenárioTV Cliente já em RAM -> corte < 100ms!)
        use_remote = False
        raw_rgb = None
        local_qimg: Optional[QImage] = None
        with self._frame_lock:
            if active_ch > 0 and active_ch in self._channel_frames_rgb:
                raw_rgb = self._channel_frames_rgb[active_ch]
                use_remote = True
            else:
                local_qimg = self._local_qimage
                raw_rgb = self._local_frame_rgb

        src_label = "CÂMERA LOCAL (PLENÁRIO)"
        diag_text = self.local_capturer.get_diagnostic_message() if hasattr(self, "local_capturer") else ""
        if active_ch > 0:
            st = self.channel_mgr.get_channel(active_ch)
            pin_tag = " [FIXADO]" if self.channel_mgr.pinned_channel == active_ch else ""
            src_label = f"CH {active_ch:02d} — {st.name if st else ''}{pin_tag}"
            if use_remote:
                diag_text = ""

        try:
            if not use_remote and local_qimg is not None and not local_qimg.isNull():
                # Caminho direto nativo QtMultimedia (sem conversão OpenCV quando PTZ/Cor neutros)
                if self._ptz_is_neutral():
                    if local_qimg.width() == self.out_w and local_qimg.height() == self.out_h:
                        base_qimg = local_qimg
                    else:
                        base_qimg = local_qimg.scaled(
                            self.out_w,
                            self.out_h,
                            Qt.AspectRatioMode.IgnoreAspectRatio,
                            Qt.TransformationMode.SmoothTransformation,
                        )
                else:
                    rgb_arr = qimage_to_rgb_numpy(local_qimg)
                    if rgb_arr is not None:
                        graded_rgb = apply_ptz_and_color(rgb_arr, self.ptz_settings, (self.out_w, self.out_h))
                        base_qimg = rgb_frame_to_qimage(graded_rgb)
                    else:
                        base_qimg = local_qimg.scaled(
                            self.out_w,
                            self.out_h,
                            Qt.AspectRatioMode.IgnoreAspectRatio,
                            Qt.TransformationMode.SmoothTransformation,
                        )
            else:
                if raw_rgb is None:
                    cam_label = str(self.config.get("local_camera_name", "") or "padrão")
                    diag_text = diag_text or f"Aguardando câmera local ({cam_label})"
                    raw_rgb = make_placeholder_frame(self.out_w, self.out_h, title=diag_text)

                graded_rgb = apply_ptz_and_color(raw_rgb, self.ptz_settings, (self.out_w, self.out_h))
                base_qimg = rgb_frame_to_qimage(graded_rgb)
        except ImportError:
            base_qimg = QImage(self.out_w, self.out_h, QImage.Format.Format_RGB888)
            base_qimg.fill(QColor("#111622"))
        except Exception as exc:
            logger.debug("Erro ao converter quadro PGM para QImage: %s", exc)
            base_qimg = QImage(self.out_w, self.out_h, QImage.Format.Format_RGB888)
            base_qimg.fill(QColor("#111622"))

        # Atualiza Monitor de Programa no Core (com guias interativas e diagnóstico se sem sinal)
        self.monitor.set_frame_and_label(base_qimg, src_label, diagnostic_text=diag_text)

        # Renderiza saída limpa (sem guias de seleção) se instância for autoridade ativa
        if not self.failover.is_active_authority:
            return

        need_clean_out = (
            self.virtual_cam.active
            or self.mjpeg_server.active
            or self.rtsp_output.active
            or self.ndi_output.active
            or bool(self.net_server._clients)
        )
        if not need_clean_out:
            return

        clean_qimg = base_qimg.convertToFormat(QImage.Format.Format_RGBA8888)
        painter = QPainter(clean_qimg)
        self.compositor.render_on_painter(
            painter, QRectF(0, 0, self.out_w, self.out_h), selected_layer=None, draw_guides=False
        )
        painter.end()

        try:
            import cv2  # type: ignore
            import numpy as np  # type: ignore

            ptr = clean_qimg.constBits()
            rgba = np.frombuffer(ptr, dtype=np.uint8).reshape((self.out_h, self.out_w, 4))
            rgb_out = rgba[:, :, :3]

            if self.virtual_cam.active:
                self.virtual_cam.send_rgb_frame(rgb_out)
            if self.rtsp_output.active:
                self.rtsp_output.send_rgb_frame(rgb_out)
            if self.ndi_output.active:
                self.ndi_output.send_rgba_frame(rgba)

            if self.mjpeg_server.active or self.net_server._clients:
                bgr_out = cv2.cvtColor(rgb_out, cv2.COLOR_RGB2BGR)
                ok, enc = cv2.imencode(".jpg", bgr_out, [int(cv2.IMWRITE_JPEG_QUALITY), 72])
                if ok:
                    jpg_bytes = enc.tobytes()
                    if self.mjpeg_server.active:
                        self.mjpeg_server.update_jpeg(jpg_bytes)
                    if self.net_server._clients:
                        # Retorno compacto para as bancadas PlenárioTV Cliente
                        ret_small = cv2.resize(bgr_out, (640, 360), interpolation=cv2.INTER_LINEAR)
                        ok2, enc2 = cv2.imencode(".jpg", ret_small, [int(cv2.IMWRITE_JPEG_QUALITY), 60])
                        if ok2:
                            self.net_server.broadcast_program_frame(enc2.tobytes())
        except Exception as exc:
            logger.debug("Erro no dispatch das saídas de vídeo: %s", exc)

    # -------------------------------------------------------------------------
    # Atualização Dinâmica da Lista de Canais, Estados Clientes e Cronômetro
    # -------------------------------------------------------------------------

    def _tick_plenary_and_timer_ui(self) -> None:
        self.channel_mgr.refresh_online_status(timeout_sec=5.0)
        sorted_channels = self.channel_mgr.get_sorted_channels()
        new_order = [c.channel for c in sorted_channels]

        self.lbl_queue_count.setText(f"Fila: {len(self.channel_mgr.floor_queue)}")

        # Reconstrói ordem da lista apenas quando a ordenação realmente mudou (zero flicker!)
        if new_order != self._current_sorted_ids:
            selected_ch = self._get_selected_channel_id()
            self._current_sorted_ids = new_order
            self.channel_list.clear()
            self._row_widgets.clear()
            for ch in sorted_channels:
                item = QListWidgetItem(self.channel_list)
                item.setData(Qt.ItemDataRole.UserRole, ch.channel)
                row_w = ChannelRowWidget(ch.channel)
                row_w.pin_clicked.connect(self._on_pin_channel)
                row_w.mic_clicked.connect(self._on_operator_toggle_mic)
                item.setSizeHint(row_w.sizeHint())
                self.channel_list.addItem(item)
                self.channel_list.setItemWidget(item, row_w)
                self._row_widgets[ch.channel] = row_w
                if ch.channel == selected_ch:
                    self.channel_list.setCurrentItem(item)

        # Atualiza valores de VU, badges e status de cada linha
        active_vid = self.channel_mgr.active_video_channel
        pinned = self.channel_mgr.pinned_channel
        for ch in sorted_channels:
            w = self._row_widgets.get(ch.channel)
            if w:
                w.update_state(
                    st=ch,
                    queue_pos=self.channel_mgr.get_floor_position(ch.channel),
                    is_pinned=(pinned == ch.channel),
                    is_active_video=(active_vid == ch.channel),
                )

            # Envia telemetria de estado aos terminais PlenárioTV Cliente conectados
            if ch.online:
                stream_mode = "live" if (active_vid == ch.channel or ch.mic_open) else "warm"
                self.net_server.send_state_to_client(
                    ch.channel,
                    {
                        "cmd": "STATE_UPDATE",
                        "channel": ch.channel,
                        "mic_open": ch.mic_open,
                        "speaking": ch.speaking,
                        "active_video_channel": active_vid,
                        "floor_position": self.channel_mgr.get_floor_position(ch.channel),
                        "stream_mode": stream_mode,
                        "server_role": self.failover.role,
                    },
                )

        # Atualiza display do Cronômetro na aba 5
        t_txt = self.overlay_engine.timer.formatted_text()
        self.lbl_timer_big.setText(t_txt)
        overtime = self.overlay_engine.timer.is_overtime()
        target_obj = "TimerDisplayOvertime" if overtime else "TimerDisplay"
        if self.lbl_timer_big.objectName() != target_obj:
            self.lbl_timer_big.setObjectName(target_obj)
            self.lbl_timer_big.style().unpolish(self.lbl_timer_big)
            self.lbl_timer_big.style().polish(self.lbl_timer_big)

        # Sincroniza checkboxes de visibilidade das camadas caso auto-ocultação tenha ocorrido
        self._updating_studio_ui = True
        for key, ctrls in self._layer_controls.items():
            vis = self.overlay_engine.layers[key].visible
            if ctrls["visible"].isChecked() != vis:
                ctrls["visible"].setChecked(vis)
        self._updating_studio_ui = False

    # -------------------------------------------------------------------------
    # Eventos de Rede, XR16 e Failover
    # -------------------------------------------------------------------------

    def _on_xr16_status_ui(self, connected: bool, ip: str, info: str) -> None:
        if connected:
            self.lbl_xr16_status.setText(f"● XR16 Conectada ({ip}) • {info}")
            self.lbl_xr16_status.setObjectName("BadgeConnected")
        else:
            self.lbl_xr16_status.setText(f"● XR16: {info or 'Buscando...'}")
            self.lbl_xr16_status.setObjectName("BadgeDisconnected" if "Erro" in info else "BadgeWarning")
        self.lbl_xr16_status.style().unpolish(self.lbl_xr16_status)
        self.lbl_xr16_status.style().polish(self.lbl_xr16_status)

    def _on_channel_mute_ui(self, channel: int, is_open: bool) -> None:
        self.channel_mgr.set_channel_mic_open(channel, is_open)

    def _on_vu_levels_ui(self, levels: Dict[int, float]) -> None:
        self.channel_mgr.update_vu_levels(levels)

    def _on_client_command_ui(self, cmd: str, channel: int, ip: str, _msg: Dict[str, Any]) -> None:
        if channel >= 1:
            self.channel_mgr.mark_station_seen(channel, ip)
        if cmd == "MIC_TOGGLE":
            ch = self.channel_mgr.get_channel(channel)
            if ch:
                new_state = not ch.mic_open
                self.xr16.set_channel_open(channel, new_state)
                # Atualização otimista local (< 10ms) para resposta imediata na interface e corte
                self.channel_mgr.set_channel_mic_open(channel, new_state)
        elif cmd == "FLOOR_TOGGLE":
            pos = self.channel_mgr.toggle_floor_request(channel)
            if pos is not None:
                self.signals.status_toast.emit(f"✋ Canal {channel:02d} pediu a palavra ({pos}º na fila).")

    def _export_failover_state(self) -> Dict[str, Any]:
        return {
            "active_scene": self.cmb_scene.currentText(),
            "plenary": self.channel_mgr.get_sync_snapshot(),
            "cg2_text": self.overlay_engine.cg2_text,
            "timer": self.overlay_engine.timer.export_state(),
            "colegiado_gc": self.overlay_engine.export_colegiado_config(),
            "png_overlays": self.overlay_engine.export_png_slots_config(),
        }

    def _on_failover_state_sync_ui(self, state: Dict[str, Any]) -> None:
        if "plenary" in state:
            self.channel_mgr.apply_sync_snapshot(state["plenary"])
        if "cg2_text" in state:
            self.overlay_engine.cg2_text = str(state["cg2_text"])
        if "timer" in state:
            self.overlay_engine.timer.apply_state(state["timer"])
        if "colegiado_gc" in state and isinstance(state["colegiado_gc"], dict):
            self.overlay_engine.load_colegiado_config(state["colegiado_gc"])
            self._sync_extra_overlays_ui()
        if "png_overlays" in state and isinstance(state["png_overlays"], dict):
            self.overlay_engine.load_png_slots_config(state["png_overlays"])
            self._sync_extra_overlays_ui()
        scene = state.get("active_scene")
        if scene and scene != self.cmb_scene.currentText() and self.cmb_scene.findText(scene) >= 0:
            self.cmb_scene.setCurrentText(scene)

    def _on_failover_authority_ui(self, active: bool, label: str) -> None:
        self.xr16.set_authority(active)
        self.net_server.set_authority(active, label)
        self.lbl_failover_badge.setText(label)
        if "ASSUMIU" in label:
            self.lbl_failover_badge.setObjectName("BadgeWarning")
        elif active:
            self.lbl_failover_badge.setObjectName("BadgeRolePrimary")
        else:
            self.lbl_failover_badge.setObjectName("BadgeRoleColab")
        self.lbl_failover_badge.style().unpolish(self.lbl_failover_badge)
        self.lbl_failover_badge.style().polish(self.lbl_failover_badge)
        self.statusBar().showMessage(f"Failover: {label}", 7000)

    def _on_role_changed(self, role: str) -> None:
        self.config["role"] = role
        self.failover.set_role(role)

    # -------------------------------------------------------------------------
    # Ações da Barra Superior & Lista de Canais
    # -------------------------------------------------------------------------

    def _on_toggle_mode(self) -> None:
        new_mode = "MANUAL" if self.channel_mgr.mode == "AUTO" else "AUTO"
        self.channel_mgr.set_mode(new_mode)
        self.config["mode"] = new_mode
        self._refresh_mode_button()

    def _refresh_mode_button(self) -> None:
        is_auto = self.channel_mgr.mode == "AUTO"
        self.btn_mode.setText("MODO: AUTO" if is_auto else "MODO: MANUAL")
        self.btn_mode.setObjectName("BtnSuccess" if is_auto else "BtnWarning")
        self.btn_mode.style().unpolish(self.btn_mode)
        self.btn_mode.style().polish(self.btn_mode)

    def _on_scene_changed(self, scene_name: str) -> None:
        self.config["active_scene"] = scene_name
        self._load_scene_into_ui(scene_name)
        colegiado = map_scene_to_colegiado(scene_name)
        self.lbl_sgs_colegiado.setText(colegiado)
        self.statusBar().showMessage(f"Cena alterada para '{scene_name}' (Colegiado SGS: {colegiado}).", 5000)

    def _load_scene_into_ui(self, scene_name: str) -> None:
        layers_dict = (
            self.config.get("scenes", {})
            .get(scene_name, {})
            .get("layers", default_scene_layers())
        )
        self.overlay_engine.load_scene_layers(layers_dict)
        self._refresh_layer_matrix_controls()
        self._select_cg_layer(self._selected_cg_layer)

    def _on_save_scene(self) -> None:
        scene = self.cmb_scene.currentText()
        self.config.setdefault("scenes", {})[scene] = {
            "colegiado": map_scene_to_colegiado(scene),
            "layers": self.overlay_engine.export_scene_layers(),
        }
        self.config["active_scene"] = scene
        self.config["mode"] = self.channel_mgr.mode
        self.config["ptz"] = self.ptz_settings.to_dict()
        self.config["channels"] = self.channel_mgr.export_channels_config()
        self.config["colegiado_gc"] = self.overlay_engine.export_colegiado_config()
        self.config["png_overlays"] = self.overlay_engine.export_png_slots_config()
        cam_data = self.cmb_local_cam.currentData()
        if isinstance(cam_data, str):
            self.config["local_camera_name"] = cam_data
        self.config["sgs_api"]["base_url"] = self.ed_sgs_url.text().strip()
        self.config["sgs_api"]["auto_poll"] = self.chk_sgs_autopoll.isChecked()
        self.config["sgs_api"]["poll_interval_sec"] = self.spn_sgs_interval.value()
        self.config["sgs_api"]["auto_publish_cg2"] = self.chk_sgs_autopublish.isChecked()
        self.config["sgs_api"]["max_chars_per_line"] = self.spn_cg2_maxchars.value()
        self.config["timer"]["limit_minutes"] = self.spn_lim_min.value()
        self.config["timer"]["limit_seconds"] = self.spn_lim_sec.value()
        self.config["outputs"]["mjpeg_port"] = self.spn_mjpeg_port.value()
        self.config["outputs"]["rtsp_url"] = self.ed_rtsp_url.text().strip()
        self.config["outputs"]["ndi_name"] = self.ed_ndi_name.text().strip()
        path = save_json_config("core_config.json", self.config)
        self.statusBar().showMessage(f"Cena '{scene}', PNGs e GC Colegiado salvos em {path}", 5000)

    def _get_selected_channel_id(self) -> Optional[int]:
        item = self.channel_list.currentItem()
        if item is None:
            return None
        return int(item.data(Qt.ItemDataRole.UserRole))

    def _on_channel_list_clicked(self, item: QListWidgetItem) -> None:
        ch_id = int(item.data(Qt.ItemDataRole.UserRole))
        if self.channel_mgr.mode == "MANUAL":
            self.channel_mgr.select_manual_channel(ch_id)

    def _on_operator_toggle_mic(self, ch_id: int) -> None:
        ch = self.channel_mgr.get_channel(ch_id)
        if ch:
            new_open = not ch.mic_open
            self.xr16.set_channel_open(ch_id, new_open)
            self.channel_mgr.set_channel_mic_open(ch_id, new_open)

    def _on_pin_channel(self, ch_id: int) -> None:
        pinned = self.channel_mgr.set_pinned_channel(ch_id)
        if pinned is not None:
            self.statusBar().showMessage(f"📌 Canal {pinned:02d} FIXADO no Programa.", 4000)
        else:
            self.statusBar().showMessage("📌 PIN liberado — retomando regra ativa.", 4000)

    def _on_pin_selected_channel(self) -> None:
        ch_id = self._get_selected_channel_id()
        if ch_id is None:
            if self.channel_mgr.pinned_channel is not None:
                self.channel_mgr.set_pinned_channel(None)
                self.statusBar().showMessage("📌 PIN liberado.", 3000)
            return
        self._on_pin_channel(ch_id)

    def _on_edit_selected_channel(self) -> None:
        ch_id = self._get_selected_channel_id()
        if ch_id is None:
            QMessageBox.information(self, "Editar Usuário", "Selecione um canal na lista primeiro.")
            return
        ch = self.channel_mgr.get_channel(ch_id)
        if not ch:
            return
        dlg = EditChannelDialog(ch, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            name, sub, cg1 = dlg.values()
            self.channel_mgr.update_user_metadata(ch_id, name, sub, cg1)
            self.config["channels"] = self.channel_mgr.export_channels_config()
            save_json_config("core_config.json", self.config)
            if self.channel_mgr.active_video_channel == ch_id:
                self.overlay_engine.trigger_cg1_for_speaker(ch.formatted_cg1_text())

    def _on_clear_floor_queue(self) -> None:
        self.channel_mgr.clear_floor_queue()
        self.statusBar().showMessage("✋ Fila de 'Pedir a Palavra' limpa.", 4000)

    # -------------------------------------------------------------------------
    # Ações PTZ & Cor (Câmera Local via PySide6.QtMultimedia)
    # -------------------------------------------------------------------------

    def _nudge_ptz(self, dx: float, dy: float) -> None:
        self.ptz_settings.pan = max(-1.0, min(1.0, self.ptz_settings.pan + dx))
        self.ptz_settings.tilt = max(-1.0, min(1.0, self.ptz_settings.tilt + dy))

    def _center_ptz(self) -> None:
        self.ptz_settings.pan = 0.0
        self.ptz_settings.tilt = 0.0

    def _on_ptz_sliders_changed(self) -> None:
        self.ptz_settings.zoom = self.sld_zoom.value() / 100.0
        self.lbl_zoom_val.setText(f"{self.ptz_settings.zoom:.2f}x")
        self.ptz_settings.brightness = self.sld_brightness.value()
        self.ptz_settings.contrast = self.sld_contrast.value()
        self.ptz_settings.saturation = self.sld_saturation.value()
        self.ptz_settings.temperature = self.sld_temperature.value()
        self.ptz_settings.gamma = self.sld_gamma.value() / 100.0

    def _reset_ptz_and_color(self) -> None:
        self.ptz_settings.reset()
        self.sld_zoom.setValue(100)
        self.sld_brightness.setValue(0)
        self.sld_contrast.setValue(0)
        self.sld_saturation.setValue(0)
        self.sld_temperature.setValue(0)
        self.sld_gamma.setValue(100)

    def _populate_local_cameras(self) -> None:
        self.cmb_local_cam.blockSignals(True)
        self.cmb_local_cam.clear()
        saved_name = str(self.config.get("local_camera_name", "") or "")
        cameras = enumerate_webcams()
        for desc in cameras:
            self.cmb_local_cam.addItem(f"📷 {desc}", desc)
        if not cameras:
            self.cmb_local_cam.addItem("📷 Nenhuma câmera detectada (QMediaDevices)", "")

        pos = self.cmb_local_cam.findData(saved_name) if saved_name else -1
        if pos >= 0:
            self.cmb_local_cam.setCurrentIndex(pos)
        elif self.cmb_local_cam.count() > 0:
            self.cmb_local_cam.setCurrentIndex(0)
            first_desc = str(self.cmb_local_cam.itemData(0) or "")
            if first_desc:
                self.config["local_camera_name"] = first_desc
        self.cmb_local_cam.blockSignals(False)

    def _on_local_cam_changed(self) -> None:
        cam_name = str(self.cmb_local_cam.currentData() or "")
        if not cam_name:
            return
        self.config["local_camera_name"] = cam_name
        with self._frame_lock:
            self._local_qimage = None
            self._local_frame_rgb = None
        if hasattr(self, "local_capturer"):
            self.local_capturer.set_source("webcam", camera_name=cam_name)
        save_json_config("core_config.json", self.config)
        self.statusBar().showMessage(f"Câmera local do servidor alterada para '{cam_name}' (PyAV DirectShow).", 4000)

    # -------------------------------------------------------------------------
    # Ações CG Studio & Monitor Visual Interativo
    # -------------------------------------------------------------------------

    def _on_toggle_guides(self, checked: bool) -> None:
        self.monitor.show_guides = checked
        self.monitor._render_to_label()

    def _on_monitor_layer_selected(self, key: str) -> None:
        if key in ("colegiado",) or key in PNG_SLOT_KEYS:
            self.monitor.set_selected_layer(key)
            if hasattr(self, "tabs"):
                self.tabs.setCurrentIndex(2)  # Aba 🖼️ PNGs & GC Colegiado
            return
        self._select_cg_layer(key)

    def _on_monitor_layer_moved(self, key: str, x: int, y: int) -> None:
        if key == "colegiado":
            self._updating_extra_ui = True
            self.spn_col_x.setValue(x)
            self.spn_col_y.setValue(y)
            self._updating_extra_ui = False
            self.overlay_engine.sync_active_colegiado_from_layer()
            self._persist_extra_overlays()
            return

        if key in PNG_SLOT_KEYS and key in self._png_slot_widgets:
            self._updating_extra_ui = True
            self._png_slot_widgets[key]["x"].setValue(x)
            self._png_slot_widgets[key]["y"].setValue(y)
            self._updating_extra_ui = False
            self._persist_extra_overlays()
            return

        if key == self._selected_cg_layer:
            self._updating_studio_ui = True
            self.spn_x.setValue(x)
            self.spn_y.setValue(y)
            self._updating_studio_ui = False

    def _refresh_layer_matrix_controls(self) -> None:
        self._updating_studio_ui = True
        for key, ctrls in self._layer_controls.items():
            cfg = self.overlay_engine.layers[key]
            ctrls["visible"].setChecked(cfg.visible)
            ctrls["mode"].setText(cfg.mode)
            ctrls["duration"].setValue(cfg.auto_duration_sec)
            ctrls["pin"].setChecked(cfg.pinned)
        self._updating_studio_ui = False

    def _select_cg_layer(self, key: str) -> None:
        if key not in self._layer_controls:
            self.monitor.set_selected_layer(key)
            return
        self._selected_cg_layer = key
        self.monitor.set_selected_layer(key)
        cfg = self.overlay_engine.layers[key]

        self._updating_studio_ui = True
        for k, ctrls in self._layer_controls.items():
            ctrls["select"].setChecked(k == key)

        self.spn_x.setValue(cfg.x)
        self.spn_y.setValue(cfg.y)
        self.spn_w.setValue(cfg.width)
        self.spn_h.setValue(cfg.height)
        self.spn_m_top.setValue(cfg.margin_top)
        self.spn_m_bot.setValue(cfg.margin_bottom)
        self.spn_m_left.setValue(cfg.margin_left)
        self.spn_m_right.setValue(cfg.margin_right)

        idx_anim = self.cmb_anim.findData(cfg.anim_type)
        if idx_anim >= 0:
            self.cmb_anim.setCurrentIndex(idx_anim)
        self.spn_anim_ms.setValue(cfg.anim_duration_ms)
        self.spn_text_delay.setValue(cfg.text_delay_ms)

        self.cmb_font.setCurrentFont(QFont(cfg.font_family))
        self.spn_font_size.setValue(cfg.font_size)
        self.btn_font_color.setStyleSheet(f"background:{cfg.font_color}; color:#000; font-weight:700;")
        self.btn_bold.setChecked(cfg.bold)
        self.btn_italic.setChecked(cfg.italic)
        self.btn_strike.setChecked(cfg.strikethrough)

        idx_ah = self.cmb_align_h.findData(cfg.align_h)
        if idx_ah >= 0:
            self.cmb_align_h.setCurrentIndex(idx_ah)
        idx_av = self.cmb_align_v.findData(cfg.align_v)
        if idx_av >= 0:
            self.cmb_align_v.setCurrentIndex(idx_av)

        idx_bg = self.cmb_bg_mode.findData(cfg.bg_mode)
        if idx_bg >= 0:
            self.cmb_bg_mode.setCurrentIndex(idx_bg)
        self.btn_bg_color.setStyleSheet(f"background:{cfg.bg_color}; color:#FFF;")
        self.spn_bg_opacity.setValue(cfg.bg_opacity)
        self.ed_media_path.setText(cfg.image_path)
        self._updating_studio_ui = False

    def _apply_studio_controls_to_layer(self) -> None:
        if self._updating_studio_ui:
            return
        cfg = self.overlay_engine.layers[self._selected_cg_layer]
        cfg.x = self.spn_x.value()
        cfg.y = self.spn_y.value()
        cfg.width = self.spn_w.value()
        cfg.height = self.spn_h.value()
        cfg.margin_top = self.spn_m_top.value()
        cfg.margin_bottom = self.spn_m_bot.value()
        cfg.margin_left = self.spn_m_left.value()
        cfg.margin_right = self.spn_m_right.value()

        cfg.anim_type = str(self.cmb_anim.currentData() or "none")
        cfg.anim_duration_ms = self.spn_anim_ms.value()
        cfg.text_delay_ms = self.spn_text_delay.value()

        cfg.font_family = self.cmb_font.currentFont().family()
        cfg.font_size = self.spn_font_size.value()
        cfg.bold = self.btn_bold.isChecked()
        cfg.italic = self.btn_italic.isChecked()
        cfg.strikethrough = self.btn_strike.isChecked()
        cfg.align_h = str(self.cmb_align_h.currentData() or "left")
        cfg.align_v = str(self.cmb_align_v.currentData() or "middle")

        cfg.bg_mode = str(self.cmb_bg_mode.currentData() or "solid")
        cfg.bg_opacity = self.spn_bg_opacity.value()
        new_media = self.ed_media_path.text().strip()
        if new_media != cfg.image_path:
            cfg.image_path = new_media
            self.compositor.media_cache.invalidate()
        self.monitor._render_to_label()

    def _on_layer_vis_toggled(self, key: str, visible: bool) -> None:
        if self._updating_studio_ui:
            return
        if key == "cronometro":
            self.overlay_engine.timer.visible = visible
        self.overlay_engine.set_layer_visible(key, visible)
        if key == "relogio" and hasattr(self, "chk_clock_quick"):
            self.chk_clock_quick.blockSignals(True)
            self.chk_clock_quick.setChecked(visible)
            self.chk_clock_quick.blockSignals(False)

    def _on_layer_mode_toggled(self, key: str) -> None:
        cfg = self.overlay_engine.layers[key]
        cfg.mode = "MANUAL" if cfg.mode == "AUTO" else "AUTO"
        self._layer_controls[key]["mode"].setText(cfg.mode)

    def _on_layer_duration_changed(self, key: str, seconds: int) -> None:
        if not self._updating_studio_ui:
            self.overlay_engine.layers[key].auto_duration_sec = seconds

    def _on_layer_pinned_toggled(self, key: str, pinned: bool) -> None:
        if self._updating_studio_ui:
            return
        self.overlay_engine.layers[key].pinned = pinned
        if pinned:
            self.overlay_engine.set_layer_visible(key, True)

    def _pick_font_color(self) -> None:
        cfg = self.overlay_engine.layers[self._selected_cg_layer]
        c = QColorDialog.getColor(QColor(cfg.font_color), self, "Cor da Fonte")
        if c.isValid():
            cfg.font_color = c.name()
            self.btn_font_color.setStyleSheet(f"background:{cfg.font_color}; color:#000; font-weight:700;")

    def _pick_bg_color(self) -> None:
        cfg = self.overlay_engine.layers[self._selected_cg_layer]
        c = QColorDialog.getColor(QColor(cfg.bg_color), self, "Cor de Fundo")
        if c.isValid():
            cfg.bg_color = c.name()
            self.btn_bg_color.setStyleSheet(f"background:{cfg.bg_color}; color:#FFF;")

    def _pick_media_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Importar Arte PNG / GIF / APNG",
            str(get_assets_dir()),
            "Imagens (*.png *.gif *.webp *.jpg)",
        )
        if path:
            self.ed_media_path.setText(make_portable_path(path))
            self.cmb_bg_mode.setCurrentIndex(self.cmb_bg_mode.findData("image"))
            self._apply_studio_controls_to_layer()

    def _pick_media_sequence_dir(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self, "Selecionar Pasta de Sequência PNG Animada", str(get_assets_dir())
        )
        if folder:
            self.ed_media_path.setText(make_portable_path(folder))
            self.cmb_bg_mode.setCurrentIndex(self.cmb_bg_mode.findData("image"))
            self._apply_studio_controls_to_layer()

    # -------------------------------------------------------------------------
    # Ações GC Órgão Colegiado (1ª Câmara / 2ª Câmara / Pleno) & 2 Slots PNG Alfa
    # -------------------------------------------------------------------------

    def _sync_extra_overlays_ui(self) -> None:
        """Sincroniza controles da aba 'PNGs & GC Colegiado' e botões rápidos do monitor."""
        self._updating_extra_ui = True
        try:
            active_opt = self.overlay_engine.colegiado_active_option
            prof = self.overlay_engine.colegiado_profiles[active_opt]
            col_vis = bool(self.overlay_engine.layers["colegiado"].visible)

            for opt, btn in self._col_option_btns.items():
                is_sel = opt == active_opt
                btn.setChecked(is_sel)
                btn.setObjectName("BtnPrimary" if is_sel else "")
                btn.style().unpolish(btn)
                btn.style().polish(btn)

            self.btn_col_onair.setChecked(col_vis)
            self.btn_col_onair.setText("📺 NO AR (Ativo)" if col_vis else "📺 Exibir no Vídeo")
            self.btn_col_onair.setObjectName("BtnSuccess" if col_vis else "")
            self.btn_col_onair.style().unpolish(self.btn_col_onair)
            self.btn_col_onair.style().polish(self.btn_col_onair)

            self.btn_quick_col.setChecked(col_vis)
            self.btn_quick_col.setText(f"🏛 {active_opt}" if col_vis else "🏛 GC Colegiado")
            self.btn_quick_col.setObjectName("BtnSuccess" if col_vis else "")
            self.btn_quick_col.style().unpolish(self.btn_quick_col)
            self.btn_quick_col.style().polish(self.btn_quick_col)

            self.ed_col_text.setText(str(prof.get("text", active_opt)))
            self.cmb_col_font.setCurrentFont(QFont(str(prof.get("font_family", "Segoe UI"))))
            self.spn_col_size.setValue(int(prof.get("font_size", 30)))
            self.btn_col_bold.setChecked(bool(prof.get("bold", True)))
            self.btn_col_italic.setChecked(bool(prof.get("italic", False)))
            txt_c = str(prof.get("font_color", "#FFFFFF"))
            self.btn_col_txt_color.setStyleSheet(f"background:{txt_c}; color:#000; font-weight:700;")

            bg_mode_idx = self.cmb_col_bg_mode.findData(str(prof.get("bg_mode", "solid")))
            if bg_mode_idx >= 0:
                self.cmb_col_bg_mode.setCurrentIndex(bg_mode_idx)
            bg_c = str(prof.get("bg_color", "#0F172A"))
            self.btn_col_bg_color.setStyleSheet(f"background:{bg_c}; color:#FFF; font-weight:700;")
            self.spn_col_bg_alpha.setValue(int(prof.get("bg_opacity", 230)))
            self.spn_col_x.setValue(int(prof.get("x", 390)))
            self.spn_col_y.setValue(int(prof.get("y", 46)))
            self.spn_col_w.setValue(int(prof.get("width", 540)))
            self.spn_col_h.setValue(int(prof.get("height", 68)))

            # 2 Slots independentes de PNG com canal alfa
            quick_btns = {
                "png_slot_1": (self.btn_quick_png1, "🖼 PNG 1"),
                "png_slot_2": (self.btn_quick_png2, "🖼 PNG 2"),
            }
            for slot_key in PNG_SLOT_KEYS:
                layer = self.overlay_engine.layers[slot_key]
                wdict = self._png_slot_widgets[slot_key]
                wdict["visible"].setChecked(bool(layer.visible))
                wdict["path"].setText(layer.image_path)
                wdict["x"].setValue(int(layer.x))
                wdict["y"].setValue(int(layer.y))
                wdict["scale"].setValue(int(layer.scale_percent))
                wdict["opacity"].setValue(int(layer.bg_opacity))

                qbtn, qlabel = quick_btns[slot_key]
                qbtn.setChecked(bool(layer.visible))
                qbtn.setText(f"{qlabel} ●" if layer.visible else qlabel)
                qbtn.setObjectName("BtnSuccess" if layer.visible else "")
                qbtn.style().unpolish(qbtn)
                qbtn.style().polish(qbtn)
        finally:
            self._updating_extra_ui = False

    def _persist_extra_overlays(self) -> None:
        self.config["colegiado_gc"] = self.overlay_engine.export_colegiado_config()
        self.config["png_overlays"] = self.overlay_engine.export_png_slots_config()
        save_json_config("core_config.json", self.config)

    def _on_select_colegiado_option(self, opt: str) -> None:
        self.overlay_engine.select_colegiado_option(opt)
        self._sync_extra_overlays_ui()
        self._persist_extra_overlays()
        self.monitor._render_to_label()
        self.statusBar().showMessage(f"🏛 GC Órgão Colegiado alterado para '{opt}'.", 4000)

    def _on_colegiado_visibility_toggled(self, visible: bool) -> None:
        if self._updating_extra_ui:
            return
        self.overlay_engine.set_layer_visible("colegiado", visible)
        self._sync_extra_overlays_ui()
        self._persist_extra_overlays()
        self.monitor._render_to_label()

    def _on_colegiado_fields_changed(self) -> None:
        if self._updating_extra_ui:
            return
        self.overlay_engine.update_active_colegiado_profile(
            text=self.ed_col_text.text(),
            font_family=self.cmb_col_font.currentFont().family(),
            font_size=self.spn_col_size.value(),
            bold=self.btn_col_bold.isChecked(),
            italic=self.btn_col_italic.isChecked(),
            bg_mode=str(self.cmb_col_bg_mode.currentData() or "solid"),
            bg_opacity=self.spn_col_bg_alpha.value(),
            x=self.spn_col_x.value(),
            y=self.spn_col_y.value(),
            width=self.spn_col_w.value(),
            height=self.spn_col_h.value(),
        )
        self._persist_extra_overlays()
        self.monitor._render_to_label()

    def _pick_colegiado_text_color(self) -> None:
        prof = self.overlay_engine.colegiado_profiles[self.overlay_engine.colegiado_active_option]
        c = QColorDialog.getColor(QColor(str(prof.get("font_color", "#FFFFFF"))), self, "Cor do Texto — GC Colegiado")
        if c.isValid():
            self.overlay_engine.update_active_colegiado_profile(font_color=c.name())
            self._sync_extra_overlays_ui()
            self._persist_extra_overlays()
            self.monitor._render_to_label()

    def _pick_colegiado_bg_color(self) -> None:
        prof = self.overlay_engine.colegiado_profiles[self.overlay_engine.colegiado_active_option]
        c = QColorDialog.getColor(QColor(str(prof.get("bg_color", "#0F172A"))), self, "Cor de Fundo — GC Colegiado")
        if c.isValid():
            self.overlay_engine.update_active_colegiado_profile(bg_color=c.name(), bg_mode="solid")
            self._sync_extra_overlays_ui()
            self._persist_extra_overlays()
            self.monitor._render_to_label()

    def _pick_colegiado_bg_png(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Selecionar Faixa Gráfica PNG para GC Colegiado",
            str(get_assets_dir()),
            "Imagens PNG (*.png *.webp *.gif)",
        )
        if path:
            portable_p = make_portable_path(path)
            self.overlay_engine.update_active_colegiado_profile(image_path=portable_p, bg_mode="image")
            self.compositor.media_cache.invalidate()
            self._sync_extra_overlays_ui()
            self._persist_extra_overlays()
            self.monitor._render_to_label()

    def _on_png_slot_visibility_toggled(self, slot_key: str, visible: bool) -> None:
        if self._updating_extra_ui:
            return
        layer = self.overlay_engine.layers[slot_key]
        if visible and not layer.image_path:
            # Se o usuário ativou um slot ainda sem imagem, abre seletor imediatamente
            self._pick_png_slot_file(slot_key)
            return
        self.overlay_engine.set_layer_visible(slot_key, visible)
        self._sync_extra_overlays_ui()
        self._persist_extra_overlays()
        self.monitor._render_to_label()

    def _pick_png_slot_file(self, slot_key: str) -> None:
        idx_num = 1 if slot_key == "png_slot_1" else 2
        path, _ = QFileDialog.getOpenFileName(
            self,
            f"Selecionar Imagem PNG com Canal Alfa (Slot PNG {idx_num})",
            str(get_assets_dir()),
            "Imagens PNG (*.png);;Todas as Imagens (*.png *.webp *.gif)",
        )
        if not path:
            self._sync_extra_overlays_ui()
            return
        layer = self.overlay_engine.layers[slot_key]
        layer.image_path = make_portable_path(path)
        layer.bg_mode = "image"
        self.compositor.media_cache.invalidate()
        self.overlay_engine.set_layer_visible(slot_key, True)
        self._sync_extra_overlays_ui()
        self._persist_extra_overlays()
        self.monitor._render_to_label()
        self.statusBar().showMessage(f"🖼️ PNG {idx_num} carregado e ativado: {layer.image_path}", 4500)

    def _clear_png_slot(self, slot_key: str) -> None:
        layer = self.overlay_engine.layers[slot_key]
        layer.image_path = ""
        self.overlay_engine.set_layer_visible(slot_key, False)
        self.compositor.media_cache.invalidate()
        self._sync_extra_overlays_ui()
        self._persist_extra_overlays()
        self.monitor._render_to_label()

    def _on_png_slot_params_changed(self, slot_key: str) -> None:
        if self._updating_extra_ui:
            return
        wdict = self._png_slot_widgets[slot_key]
        layer = self.overlay_engine.layers[slot_key]
        layer.x = wdict["x"].value()
        layer.y = wdict["y"].value()
        layer.scale_percent = wdict["scale"].value()
        layer.bg_opacity = wdict["opacity"].value()
        self._persist_extra_overlays()
        self.monitor._render_to_label()

    # -------------------------------------------------------------------------
    # Ações Integrações & Saídas
    # -------------------------------------------------------------------------

    def _toggle_virtual_cam(self, checked: bool) -> None:
        if checked:
            ok, msg = self.virtual_cam.start()
            self.lbl_vcam_status.setText(f"Status: {msg}")
            if not ok:
                self.btn_vcam.blockSignals(True)
                self.btn_vcam.setChecked(False)
                self.btn_vcam.blockSignals(False)
            else:
                self.btn_vcam.setText("⏹ Parar Webcam Virtual")
        else:
            self.virtual_cam.stop()
            self.btn_vcam.setText("▶ Iniciar Webcam Virtual")
            self.lbl_vcam_status.setText("Status: Parada")

    def _toggle_mjpeg_output(self, checked: bool) -> None:
        if checked:
            port = self.spn_mjpeg_port.value()
            ok, msg = self.mjpeg_server.start(port)
            self.ed_mjpeg_url.setText(f"http://{get_local_ip()}:{port}/stream.mjpg")
            if ok:
                self.btn_mjpeg.blockSignals(True)
                self.btn_mjpeg.setChecked(True)
                self.btn_mjpeg.setText("⏹ Parar MJPEG")
                self.btn_mjpeg.blockSignals(False)
            else:
                self.btn_mjpeg.blockSignals(True)
                self.btn_mjpeg.setChecked(False)
                self.btn_mjpeg.blockSignals(False)
                self.statusBar().showMessage(msg, 6000)
        else:
            self.mjpeg_server.stop()
            self.btn_mjpeg.setText("▶ Iniciar MJPEG")

    def _toggle_rtsp_output(self, checked: bool) -> None:
        if checked:
            ok, msg = self.rtsp_output.start(self.ed_rtsp_url.text().strip())
            self.lbl_rtsp_status.setText(msg)
            if not ok:
                self.btn_rtsp.blockSignals(True)
                self.btn_rtsp.setChecked(False)
                self.btn_rtsp.blockSignals(False)
            else:
                self.btn_rtsp.setText("⏹ Parar RTSP")
        else:
            self.rtsp_output.stop()
            self.btn_rtsp.setText("▶ Iniciar RTSP")
            self.lbl_rtsp_status.setText("Parado")

    def _toggle_ndi_output(self, checked: bool) -> None:
        if checked:
            self.ndi_output.source_name = self.ed_ndi_name.text().strip() or "PlenárioTV Core Broadcast (TCE-PE)"
            ok, msg = self.ndi_output.start()
            self.lbl_ndi_status.setText(msg)
            if not ok:
                self.btn_ndi.blockSignals(True)
                self.btn_ndi.setChecked(False)
                self.btn_ndi.blockSignals(False)
            else:
                self.btn_ndi.setText("⏹ Parar NDI")
        else:
            self.ndi_output.stop()
            self.btn_ndi.setText("▶ Iniciar NDI")
            self.lbl_ndi_status.setText("Parado")

    def _on_meet_channel_changed(self) -> None:
        ch = int(self.cmb_meet_ch.currentData() or 12)
        self.channel_mgr.meet_return_channel = ch
        self.config["xr16"]["meet_return_channel"] = ch

    # -------------------------------------------------------------------------
    # Ações API Pública SGS (TCE-PE), Edição Manual CG 2 e Cronômetro
    # -------------------------------------------------------------------------

    def _on_sgs_autopoll_toggled(self, checked: bool) -> None:
        if checked:
            self._sgs_poll_timer.start(max(5, self.spn_sgs_interval.value()) * 1000)
            self._trigger_sgs_fetch()
        else:
            self._sgs_poll_timer.stop()

    def _on_sgs_interval_changed(self, secs: int) -> None:
        if self._sgs_poll_timer.isActive():
            self._sgs_poll_timer.start(max(5, secs) * 1000)

    def _trigger_sgs_fetch(self) -> None:
        if self._sgs_worker is not None and self._sgs_worker.isRunning():
            return
        base_url = self.ed_sgs_url.text().strip() or DEFAULT_SGS_BASE_URL
        colegiado = map_scene_to_colegiado(self.cmb_scene.currentText())
        data_sessao = self.dt_sgs_date.date().toString("yyyy-MM-dd")

        self.lbl_sgs_state.setText(f"Consultando SGS ({colegiado} • {data_sessao})...")
        self._sgs_worker = SgsFetchWorker(base_url, colegiado, data_sessao, parent=self)
        self._sgs_worker.processo_recebido.connect(self._on_sgs_processo_ok)
        self._sgs_worker.sem_processo.connect(self._on_sgs_empty)
        self._sgs_worker.erro_requisicao.connect(self._on_sgs_error)
        self._sgs_worker.start()

    def _on_sgs_processo_ok(self, proc: ProcessoPauta) -> None:
        formatted = proc.format_for_cg2(max_chars_per_line=self.spn_cg2_maxchars.value())
        self.txt_cg2_editor.blockSignals(True)
        self.txt_cg2_editor.setPlainText(formatted)
        self.txt_cg2_editor.blockSignals(False)
        self.lbl_sgs_state.setText(f"✔ Processo {proc.numero_processo} carregado ({proc.relator}).")
        if self.chk_sgs_autopublish.isChecked():
            self.overlay_engine.publish_cg2_text(formatted)
            self.overlay_engine.set_layer_visible("cg2", True)

    def _on_sgs_empty(self, msg: str) -> None:
        # HTTP 200 vazio: mantém estado limpo sem erro
        self.lbl_sgs_state.setText(msg)

    def _on_sgs_error(self, msg: str) -> None:
        # HTTP 400/500 ou timeout: alerta discreto na barra de status sem travar o sistema
        self.lbl_sgs_state.setText(f"⚠ {msg}")
        self.statusBar().showMessage(f"⚠ API SGS: {msg}", 7000)

    def _enforce_cg2_line_limit(self) -> None:
        max_c = self.spn_cg2_maxchars.value()
        text = self.txt_cg2_editor.toPlainText()
        lines = text.splitlines()
        changed = False
        clamped = []
        for ln in lines:
            if len(ln) > max_c:
                clamped.append(ln[:max_c])
                changed = True
            else:
                clamped.append(ln)
        if changed:
            cursor = self.txt_cg2_editor.textCursor()
            pos = cursor.position()
            self.txt_cg2_editor.blockSignals(True)
            self.txt_cg2_editor.setPlainText("\n".join(clamped))
            cursor.setPosition(min(pos, len(self.txt_cg2_editor.toPlainText())))
            self.txt_cg2_editor.setTextCursor(cursor)
            self.txt_cg2_editor.blockSignals(False)

    def _wrap_cg2_selection(self, tag: str) -> None:
        cursor = self.txt_cg2_editor.textCursor()
        sel = cursor.selectedText()
        if sel:
            cursor.insertText(f"<{tag}>{sel}</{tag}>")

    def _on_send_cg2_manual(self) -> None:
        txt = self.txt_cg2_editor.toPlainText().strip()
        self.overlay_engine.publish_cg2_text(txt)
        if txt:
            self.overlay_engine.set_layer_visible("cg2", True)
        self.statusBar().showMessage("📤 Texto publicado ao vivo no CG 2.", 4000)

    def _on_clear_cg2(self) -> None:
        self.txt_cg2_editor.clear()
        self.overlay_engine.publish_cg2_text("")
        self.overlay_engine.set_layer_visible("cg2", False)

    def _on_timer_limit_changed(self) -> None:
        self.overlay_engine.timer.set_limit(self.spn_lim_min.value(), self.spn_lim_sec.value())

    def _on_timer_start(self) -> None:
        self.overlay_engine.timer.start()
        self.overlay_engine.set_layer_visible("cronometro", True)

    def _on_timer_pause(self) -> None:
        self.overlay_engine.timer.pause()

    def _on_timer_reset(self) -> None:
        self.overlay_engine.timer.reset()
        self.overlay_engine.set_layer_visible("cronometro", False)

    # -------------------------------------------------------------------------
    # Bloqueio de Sessão Windows & Encerramento Limpo
    # -------------------------------------------------------------------------

    def _on_win_session_lock(self) -> None:
        self.local_capturer.pause_for_session_lock()

    def _on_win_session_unlock(self) -> None:
        self.local_capturer.resume_from_session_unlock()

    def closeEvent(self, event) -> None:
        self._render_timer.stop()
        self._ui_sync_timer.stop()
        self._sgs_poll_timer.stop()
        self._win32.cleanup(self._app)
        self.local_capturer.stop()
        self.xr16.stop()
        self.net_server.stop()
        self.failover.stop()
        self.virtual_cam.stop()
        self.mjpeg_server.stop()
        self.rtsp_output.stop()
        self.ndi_output.stop()
        super().closeEvent(event)


# Alias de compatibilidade interna
VozInCoreWindow = PlenarioTVCoreWindow


def main() -> int:
    configure_logging("PlenarioTV_Core")
    elevate_process_priority()

    app = QApplication(sys.argv)
    app.setApplicationName("PlenárioTV Core")
    app.setStyleSheet(BROADCAST_DARK_QSS)

    win = PlenarioTVCoreWindow(app)
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
