"""
vozin.video_pipeline — Pipeline de Vídeo Nativo QtMultimedia (PySide6), PTZ/Cor,
Warm Stream, Áudio Loopback WASAPI e Saídas Broadcast (VirtualCam, MJPEG, RTSP, NDI).

Principais responsabilidades:
- Captura de webcams 100% nativa via ``PySide6.QtMultimedia`` (``QMediaDevices``,
  ``QCamera``, ``QMediaCaptureSession``, ``QVideoSink``), eliminando problemas de
  decodificação DirectShow/MSMF do OpenCV (ex.: Logitech BRIO / HP HD Camera).
- OpenCV (``cv2``) mantido exclusivamente para redimensionamento, PTZ/Cor e compressão
  JPEG de baixa latência no envio de rede (Warm Stream / Live Stream / MJPEG).
- Suporte a captura de Tela Cheia (``mss``) e Janela Específica (Win32) e liberação
  imediata da webcam em ``WTS_SESSION_LOCK``.
- Saídas Broadcast do PlenárioTV Core:
  * Webcam Virtual (``pyvirtualcam`` / OBS Virtual Camera) para Google Meet
  * Servidor HTTP MJPEG nativo (``http://<ip>:<porta>/stream.mjpg``) para OBS Studio e VLC
  * Ponte RTSP opcional via FFmpeg e NDI opcional via ``NDIlib``
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
import threading
import time
from dataclasses import asdict, dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("vozin.video_pipeline")

DEFAULT_CAPTURE_WIDTH = 1280
DEFAULT_CAPTURE_HEIGHT = 720

_IR_CAMERA_RE = re.compile(r"\b(ir|infrared|windows\s+hello|depth)\b", re.IGNORECASE)


# =============================================================================
# Parâmetros PTZ & Color Grading (Ordem Lógica Obrigatória)
# =============================================================================

@dataclass
class PTZImageSettings:
    """Ajustes de PTZ Digital e Imagem (Brilho -> Contraste -> Cor -> Temperatura -> Gama)."""

    pan: float = 0.0           # -1.0 (esquerda) .. +1.0 (direita)
    tilt: float = 0.0          # -1.0 (cima)     .. +1.0 (baixo)
    zoom: float = 1.0          # 1.0 .. 4.0

    # Ordem lógica solicitada:
    brightness: int = 0        # -100 .. +100 (Brilho)
    contrast: int = 0          # -100 .. +100 (Contraste)
    saturation: int = 0        # -100 .. +100 (Cor / Saturação)
    temperature: int = 0       # -100 (Frio) .. +100 (Quente) (Temperatura de Cor)
    gamma: float = 1.0         # 0.20 .. 3.00 (Gama)

    def reset(self) -> None:
        self.pan = 0.0
        self.tilt = 0.0
        self.zoom = 1.0
        self.brightness = 0
        self.contrast = 0
        self.saturation = 0
        self.temperature = 0
        self.gamma = 1.0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "PTZImageSettings":
        base = cls()
        valid = set(asdict(base).keys())
        return cls(**{k: v for k, v in data.items() if k in valid})


_GAMMA_LUT_CACHE: Dict[int, Any] = {}


# =============================================================================
# Utilitários de Conversão QImage <-> NumPy RGB Contíguo & Compressão JPEG
# =============================================================================

def bgr_to_contiguous_rgb(frame):
    """Converte quadro OpenCV (BGR/BGRA/Gray) em array RGB ``uint8`` contíguo."""
    import cv2  # type: ignore
    import numpy as np  # type: ignore

    if frame is None:
        return None
    if frame.dtype != np.uint8:
        frame = np.clip(frame, 0, 255).astype(np.uint8)
    if frame.ndim == 2:
        rgb = cv2.cvtColor(frame, cv2.COLOR_GRAY2RGB)
    elif frame.shape[2] == 4:
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGRA2RGB)
    else:
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
    return np.ascontiguousarray(rgb)


def rgb_frame_to_qimage(frame_rgb):
    """Converte array RGB contíguo (H, W, 3) em ``QImage`` independente via ``.copy()``."""
    import numpy as np  # type: ignore
    from PySide6.QtGui import QImage

    frame = np.ascontiguousarray(frame_rgb, dtype=np.uint8)
    h, w = frame.shape[:2]
    bytes_per_line = w * 3
    try:
        return QImage(frame.data, w, h, bytes_per_line, QImage.Format.Format_RGB888).copy()
    except TypeError:
        return QImage(frame.tobytes(), w, h, bytes_per_line, QImage.Format.Format_RGB888).copy()


def qimage_to_rgb_numpy(qimg):
    """
    Converte ``QImage`` em array NumPy RGB ``uint8`` contíguo ``(H, W, 3)``,
    respeitando o padding de linha (``bytesPerLine``) do Qt6 sem distorções.
    """
    import numpy as np  # type: ignore
    from PySide6.QtGui import QImage

    if qimg is None or qimg.isNull():
        return None
    if qimg.format() != QImage.Format.Format_RGB888:
        qimg = qimg.convertToFormat(QImage.Format.Format_RGB888)
    w = qimg.width()
    h = qimg.height()
    bpl = qimg.bytesPerLine()
    ptr = qimg.constBits()
    raw = np.frombuffer(ptr, dtype=np.uint8, count=h * bpl).reshape((h, bpl))
    rgb = raw[:, : w * 3].reshape((h, w, 3))
    return np.ascontiguousarray(rgb)


def encode_qimage_to_jpeg(qimg, target_size: Optional[Tuple[int, int]] = None, quality: int = 72) -> Optional[bytes]:
    """Redimensiona e comprime um ``QImage`` em JPEG via OpenCV para envio de rede."""
    try:
        import cv2  # type: ignore

        rgb = qimage_to_rgb_numpy(qimg)
        if rgb is None:
            return None
        if target_size is not None:
            tw, th = int(target_size[0]), int(target_size[1])
            if tw > 0 and th > 0 and (rgb.shape[1] != tw or rgb.shape[0] != th):
                rgb = cv2.resize(rgb, (tw, th), interpolation=cv2.INTER_LINEAR)
        bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
        ok, enc = cv2.imencode(".jpg", bgr, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
        return enc.tobytes() if ok else None
    except Exception as exc:
        logger.debug("Erro ao comprimir JPEG: %s", exc)
        return None


def apply_ptz_and_color(frame_rgb, settings: PTZImageSettings, out_size: Tuple[int, int] = (1280, 720)):
    """
    Aplica Zoom/Pan/Tilt digital e cadeia de cor otimizada em OpenCV/NumPy (RGB contíguo):
    1. Zoom + Pan/Tilt digital
    2. Brilho
    3. Contraste
    4. Cor (Saturação)
    5. Temperatura de Cor
    6. Gama (via LUT pré-calculada)
    """
    import cv2  # type: ignore
    import numpy as np  # type: ignore

    if frame_rgb is None:
        return None

    h, w = frame_rgb.shape[:2]
    img = frame_rgb

    # 1) Digital PTZ (Zoom + Pan/Tilt)
    zoom = max(1.0, min(4.0, float(settings.zoom)))
    if zoom > 1.01:
        crop_w = max(16, int(w / zoom))
        crop_h = max(16, int(h / zoom))
        max_dx = (w - crop_w) / 2.0
        max_dy = (h - crop_h) / 2.0
        cx = (w / 2.0) + max(-1.0, min(1.0, settings.pan)) * max_dx
        cy = (h / 2.0) + max(-1.0, min(1.0, settings.tilt)) * max_dy
        x1 = max(0, min(w - crop_w, int(cx - crop_w / 2.0)))
        y1 = max(0, min(h - crop_h, int(cy - crop_h / 2.0)))
        img = img[y1 : y1 + crop_h, x1 : x1 + crop_w]

    target_w, target_h = out_size
    if img.shape[1] != target_w or img.shape[0] != target_h:
        img = cv2.resize(img, (target_w, target_h), interpolation=cv2.INTER_LINEAR)

    # 2) Brilho & 3) Contraste
    if settings.brightness != 0 or settings.contrast != 0:
        alpha = 1.0 + (settings.contrast / 100.0)
        beta = float(settings.brightness) * 1.28 + 128.0 * (1.0 - alpha)
        img = cv2.convertScaleAbs(img, alpha=max(0.05, alpha), beta=beta)

    # 4) Cor (Saturação) — espaço RGB
    if settings.saturation != 0:
        hsv = cv2.cvtColor(img, cv2.COLOR_RGB2HSV).astype(np.float32)
        sat_scale = max(0.0, 1.0 + settings.saturation / 100.0)
        hsv[:, :, 1] = np.clip(hsv[:, :, 1] * sat_scale, 0, 255)
        img = cv2.cvtColor(hsv.astype(np.uint8), cv2.COLOR_HSV2RGB)

    # 5) Temperatura de Cor (RGB: vermelho = canal 0, azul = canal 2)
    if settings.temperature != 0:
        temp = settings.temperature / 100.0
        r_gain = max(0.4, min(1.6, 1.0 + 0.28 * temp))
        b_gain = max(0.4, min(1.6, 1.0 - 0.28 * temp))
        f = img.astype(np.float32)
        f[:, :, 0] *= r_gain
        f[:, :, 2] *= b_gain
        img = np.clip(f, 0, 255).astype(np.uint8)

    # 6) Gama (LUT rápida)
    gamma = max(0.2, min(3.0, float(settings.gamma)))
    if abs(gamma - 1.0) > 0.02:
        key = int(round(gamma * 100))
        lut = _GAMMA_LUT_CACHE.get(key)
        if lut is None:
            inv_g = 1.0 / gamma
            lut = np.array([((i / 255.0) ** inv_g) * 255.0 for i in range(256)], dtype=np.uint8)
            _GAMMA_LUT_CACHE[key] = lut
        img = cv2.LUT(img, lut)

    return np.ascontiguousarray(img)


def make_placeholder_frame(
    width: int = 1280,
    height: int = 720,
    title: str = "PlenarioTV • Aguardando sinal de camera",
    subtitle: str = "",
):
    """Gera quadro elegante de standby em RGB contíguo quando nenhuma câmera está ativa."""
    import cv2  # type: ignore
    import numpy as np  # type: ignore

    w = max(160, int(width))
    h = max(90, int(height))
    frame = np.zeros((h, w, 3), dtype=np.uint8)
    frame[:, :] = (16, 20, 28)
    cv2.rectangle(frame, (16, 16), (w - 16, h - 16), (46, 56, 74), 1)

    font = cv2.FONT_HERSHEY_SIMPLEX
    scale = max(0.45, min(0.95, w / 860.0))
    thickness = 2 if w >= 640 else 1

    clean_title = (
        title.replace("í", "i").replace("Í", "I")
        .replace("á", "a").replace("ã", "a").replace("â", "a")
        .replace("é", "e").replace("ê", "e")
        .replace("ó", "o").replace("ô", "o").replace("õ", "o")
        .replace("ú", "u").replace("ç", "c").replace("•", "-")
    )
    (tw, th), _ = cv2.getTextSize(clean_title, font, scale, thickness)
    tx = max(16, (w - tw) // 2)
    ty = (h + th) // 2 - (10 if subtitle else 0)
    cv2.putText(frame, clean_title, (tx, ty), font, scale, (190, 208, 232), thickness, cv2.LINE_AA)

    if subtitle:
        clean_sub = (
            subtitle.replace("í", "i").replace("á", "a").replace("ã", "a")
            .replace("é", "e").replace("ó", "o").replace("ú", "u").replace("ç", "c")
        )
        sub_scale = max(0.38, scale * 0.72)
        (sw, sh), _ = cv2.getTextSize(clean_sub, font, sub_scale, 1)
        sx = max(16, (w - sw) // 2)
        sy = min(h - 18, ty + sh + 16)
        cv2.putText(frame, clean_sub, (sx, sy), font, sub_scale, (120, 142, 170), 1, cv2.LINE_AA)

    return np.ascontiguousarray(frame)


# =============================================================================
# Enumeração & Captura Nativa via PySide6.QtMultimedia (QMediaDevices / QCamera / QVideoSink)
# =============================================================================

def is_infrared_camera_name(name: str) -> bool:
    """Retorna True para sensores infravermelhos / Windows Hello / Depth que não geram RGB."""
    if not name:
        return False
    low = name.lower()
    if "ir camera" in low or "infrared" in low or "windows hello" in low:
        return True
    return bool(_IR_CAMERA_RE.search(name))


def enumerate_qt_cameras(include_infrared: bool = False) -> List[str]:
    """
    Lista as câmeras disponíveis nativamente via ``PySide6.QtMultimedia.QMediaDevices.videoInputs()``,
    retornando diretamente ``device.description()`` (sem ``pygrabber`` e sem índices numéricos).
    """
    try:
        from PySide6.QtMultimedia import QMediaDevices

        devices = QMediaDevices.videoInputs()
        all_names: List[str] = []
        filtered: List[str] = []
        for dev in devices:
            desc = (dev.description() or "").strip()
            if not desc:
                continue
            all_names.append(desc)
            if include_infrared or not is_infrared_camera_name(desc):
                filtered.append(desc)

        result = filtered if filtered else all_names
        if result:
            logger.info("Câmeras QtMultimedia detectadas: %s", result)
            return result
    except Exception as exc:
        logger.debug("QMediaDevices.videoInputs() indisponível: %s", exc)

    return []


def enumerate_webcams() -> List[str]:
    """Alias público que retorna a lista de ``device.description()`` das câmeras QtMultimedia."""
    return enumerate_qt_cameras(include_infrared=False)


def find_qt_camera_device(camera_description: str = ""):
    """Localiza o ``QCameraDevice`` correspondente a ``device.description()`` (ou o primeiro RGB válido)."""
    try:
        from PySide6.QtMultimedia import QMediaDevices

        devices = QMediaDevices.videoInputs()
        if not devices:
            return None

        wanted = (camera_description or "").strip()
        if wanted:
            for dev in devices:
                if (dev.description() or "").strip() == wanted:
                    return dev
            # Busca parcial case-insensitive como fallback
            wanted_low = wanted.lower()
            for dev in devices:
                if wanted_low in (dev.description() or "").strip().lower():
                    return dev

        # Primeiro dispositivo não-IR disponível
        for dev in devices:
            if not is_infrared_camera_name(dev.description() or ""):
                return dev
        return devices[0]
    except Exception as exc:
        logger.debug("Erro ao localizar QCameraDevice '%s': %s", camera_description, exc)
        return None


class LocalVideoCapturer:
    """
    Controlador unificado de captura de vídeo do PlenárioTV Core e PlenárioTV Cliente:
    - **Webcam**: captura 100% nativa via ``PySide6.QtMultimedia`` (``QCamera`` +
      ``QMediaCaptureSession`` + ``QVideoSink``), convertendo cada frame no sinal
      ``videoFrameChanged`` com ``frame.toImage().convertToFormat(QImage.Format.Format_RGB888).copy()``.
    - **Tela Cheia / Janela Específica**: captura via ``mss`` em thread dedicada.
    - **Sessão Windows**: ``pause_for_session_lock()`` interrompe a ``QCamera`` e libera o
      dispositivo USB; ``resume_from_session_unlock()`` retoma automaticamente.
    """

    def __init__(
        self,
        source_type: str = "webcam",     # "webcam" | "screen" | "window"
        camera_name: str = "",
        window_hwnd: int = 0,
        width: int = DEFAULT_CAPTURE_WIDTH,
        height: int = DEFAULT_CAPTURE_HEIGHT,
        fps: int = 25,
        on_qimage: Optional[Callable[[Any], None]] = None,
        on_frame: Optional[Callable[[Any], None]] = None,
    ) -> None:
        self.source_type = source_type
        self.camera_name = str(camera_name or "").strip()
        self.window_hwnd = int(window_hwnd)
        self.width = int(width) if width > 0 else DEFAULT_CAPTURE_WIDTH
        self.height = int(height) if height > 0 else DEFAULT_CAPTURE_HEIGHT
        self.fps = max(5, int(fps))
        self.on_qimage = on_qimage
        self.on_frame = on_frame

        self._running = False
        self._paused_lock = False
        self._lock = threading.RLock()
        self._latest_qimage = None
        self._latest_frame = None
        self._diagnostic_msg: str = ""
        self._active_device_name: str = ""

        # Objetos nativos QtMultimedia (vivem na thread GUI Qt)
        self._camera = None
        self._capture_session = None
        self._video_sink = None

        # Thread dedicada apenas para captura de Tela Cheia / Janela (mss)
        self._screen_thread: Optional[threading.Thread] = None

    @property
    def active_device_name(self) -> str:
        return self._active_device_name or self.camera_name

    def get_latest_qimage(self):
        with self._lock:
            return self._latest_qimage

    def get_latest_frame(self):
        with self._lock:
            return self._latest_frame

    def get_diagnostic_message(self) -> str:
        with self._lock:
            return self._diagnostic_msg

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            src = self.source_type
            paused = self._paused_lock

        if not paused:
            if src == "webcam":
                self._start_qt_camera()
            else:
                self._ensure_screen_thread()

    def stop(self) -> None:
        with self._lock:
            self._running = False
        self._stop_qt_camera()

    def set_source(self, source_type: str, camera_name: str = "", window_hwnd: int = 0) -> None:
        with self._lock:
            self.source_type = source_type
            self.camera_name = str(camera_name or "").strip()
            self.window_hwnd = int(window_hwnd)
            running = self._running
            paused = self._paused_lock

        if not running or paused:
            return

        if source_type == "webcam":
            self._start_qt_camera()
        else:
            self._stop_qt_camera()
            self._ensure_screen_thread()

    def pause_for_session_lock(self) -> None:
        """Libera a webcam USB imediatamente ao detectar WTS_SESSION_LOCK."""
        with self._lock:
            self._paused_lock = True
        self._stop_qt_camera()
        logger.info("Captura de vídeo pausada e câmera USB liberada (WTS_SESSION_LOCK).")

    def resume_from_session_unlock(self) -> None:
        """Retoma a captura automaticamente ao detectar WTS_SESSION_UNLOCK."""
        with self._lock:
            self._paused_lock = False
            running = self._running
            src = self.source_type
        if running and src == "webcam":
            self._start_qt_camera()
        logger.info("Captura de vídeo retomada (WTS_SESSION_UNLOCK).")

    # -------------------------------------------------------------------------
    # Pipeline Nativo PySide6.QtMultimedia (QCamera + QMediaCaptureSession + QVideoSink)
    # -------------------------------------------------------------------------

    def _start_qt_camera(self) -> None:
        self._stop_qt_camera()
        try:
            from PySide6.QtMultimedia import QCamera, QMediaCaptureSession, QVideoSink

            device = find_qt_camera_device(self.camera_name)
            if device is None:
                with self._lock:
                    self._diagnostic_msg = "Nenhuma câmera detectada (QtMultimedia)"
                logger.warning("Nenhuma câmera encontrada via QMediaDevices.videoInputs().")
                return

            self._active_device_name = (device.description() or "").strip()
            self.camera_name = self._active_device_name

            self._camera = QCamera(device)
            self._video_sink = QVideoSink()
            self._capture_session = QMediaCaptureSession()
            self._capture_session.setCamera(self._camera)
            self._capture_session.setVideoSink(self._video_sink)

            self._video_sink.videoFrameChanged.connect(self._on_qt_video_frame)
            self._camera.errorOccurred.connect(self._on_qt_camera_error)

            with self._lock:
                self._diagnostic_msg = ""

            self._camera.start()
            logger.info("Câmera iniciada via PySide6.QtMultimedia: '%s'.", self._active_device_name)
        except Exception as exc:
            with self._lock:
                self._diagnostic_msg = f"Erro QtMultimedia: {exc}"
            logger.warning("Falha ao iniciar QCamera '%s': %s", self.camera_name, exc)

    def _stop_qt_camera(self) -> None:
        if self._video_sink is not None:
            try:
                self._video_sink.videoFrameChanged.disconnect(self._on_qt_video_frame)
            except Exception:
                pass
        if self._camera is not None:
            try:
                self._camera.stop()
            except Exception:
                pass
            try:
                self._camera.deleteLater()
            except Exception:
                pass
        if self._capture_session is not None:
            try:
                self._capture_session.setCamera(None)
                self._capture_session.setVideoSink(None)
            except Exception:
                pass
        self._camera = None
        self._video_sink = None
        self._capture_session = None

    def _on_qt_camera_error(self, _error, error_string: str) -> None:
        msg = f"Sem sinal ({self._active_device_name}): {error_string}"
        with self._lock:
            self._diagnostic_msg = msg
        logger.warning("Erro na QCamera '%s': %s", self._active_device_name, error_string)

    def _on_qt_video_frame(self, frame) -> None:
        from PySide6.QtGui import QImage

        if not self._running or self._paused_lock or self.source_type != "webcam":
            return
        if frame is None or not frame.isValid():
            return

        # Conversão nativa Qt6 exigida: frame.toImage().convertToFormat(Format_RGB888).copy()
        qimg = frame.toImage().convertToFormat(QImage.Format.Format_RGB888).copy()
        if qimg.isNull():
            return

        with self._lock:
            self._latest_qimage = qimg
            self._diagnostic_msg = ""
            cb_qimg = self.on_qimage
            cb_np = self.on_frame

        if cb_qimg:
            try:
                cb_qimg(qimg)
            except Exception as exc:
                logger.debug("Erro no callback on_qimage: %s", exc)

        if cb_np:
            try:
                rgb = qimage_to_rgb_numpy(qimg)
                if rgb is not None:
                    with self._lock:
                        self._latest_frame = rgb
                    cb_np(rgb)
            except Exception as exc:
                logger.debug("Erro no callback on_frame: %s", exc)

    # -------------------------------------------------------------------------
    # Captura de Tela Cheia / Janela Específica (mss)
    # -------------------------------------------------------------------------

    def _ensure_screen_thread(self) -> None:
        if self._screen_thread is None or not self._screen_thread.is_alive():
            self._screen_thread = threading.Thread(
                target=self._screen_loop, name="ScreenCapturer", daemon=True
            )
            self._screen_thread.start()

    def _screen_loop(self) -> None:
        try:
            import cv2  # type: ignore
            import numpy as np  # type: ignore
        except ImportError:
            return

        sct = None
        interval = 1.0 / float(self.fps)
        try:
            while True:
                t0 = time.monotonic()
                with self._lock:
                    running = self._running
                    paused = self._paused_lock
                    src_type = self.source_type
                    win_hwnd = self.window_hwnd
                    cb_qimg = self.on_qimage
                    cb_np = self.on_frame

                if not running or src_type == "webcam":
                    break

                if paused:
                    time.sleep(0.25)
                    continue

                frame_rgb = None
                try:
                    import mss  # type: ignore

                    if sct is None:
                        sct = mss.mss()
                    if src_type == "window" and win_hwnd:
                        from vozin.win32_native import get_window_rect

                        rect = get_window_rect(win_hwnd)
                        if rect:
                            region = {"left": rect[0], "top": rect[1], "width": rect[2], "height": rect[3]}
                        else:
                            region = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
                    else:
                        region = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]

                    shot = np.array(sct.grab(region))
                    rgb = cv2.cvtColor(shot, cv2.COLOR_BGRA2RGB)
                    frame_rgb = np.ascontiguousarray(
                        cv2.resize(rgb, (self.width, self.height), interpolation=cv2.INTER_LINEAR)
                    )
                except Exception as exc:
                    logger.debug("Erro na captura mss (%s): %s", src_type, exc)
                    frame_rgb = make_placeholder_frame(self.width, self.height, "Captura de tela indisponivel")

                if frame_rgb is not None:
                    qimg = None
                    try:
                        qimg = rgb_frame_to_qimage(frame_rgb)
                    except Exception:
                        qimg = None
                    with self._lock:
                        self._latest_frame = frame_rgb
                        if qimg is not None:
                            self._latest_qimage = qimg
                        self._diagnostic_msg = ""
                    if qimg is not None and cb_qimg:
                        try:
                            cb_qimg(qimg)
                        except Exception:
                            pass
                    if cb_np:
                        try:
                            cb_np(frame_rgb)
                        except Exception:
                            pass

                dt = time.monotonic() - t0
                if dt < interval:
                    time.sleep(interval - dt)
        finally:
            if sct is not None:
                try:
                    sct.close()
                except Exception:
                    pass


# =============================================================================
# Captura de Áudio Loopback WASAPI (soundcard) — Enviado Somente com Mic LIGADO
# =============================================================================

class WasapiLoopbackCapturer:
    """
    Captura áudio do sistema (Loopback WASAPI via ``soundcard``) no PlenárioTV Cliente.
    Invoca ``on_pcm_chunk(pcm_int16_bytes)`` APENAS quando ``enabled`` e ``mic_open`` são True.
    """

    def __init__(
        self,
        samplerate: int = 48000,
        blocksize: int = 960,
        on_pcm_chunk: Optional[Callable[[bytes], None]] = None,
    ) -> None:
        self.samplerate = samplerate
        self.blocksize = blocksize
        self.on_pcm_chunk = on_pcm_chunk
        self.enabled: bool = False
        self.mic_open: bool = False
        self._running = False
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, name="WASAPI-Loopback", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False

    def _loop(self) -> None:
        try:
            import numpy as np  # type: ignore
            import soundcard as sc  # type: ignore
        except ImportError:
            logger.info("Biblioteca 'soundcard' não disponível; compartilhamento de som do PC desativado.")
            return

        while self._running:
            if not (self.enabled and self.mic_open):
                time.sleep(0.1)
                continue
            try:
                speaker = sc.default_speaker()
                mic = sc.get_microphone(id=str(speaker.name), include_loopback=True)
                with mic.recorder(samplerate=self.samplerate, channels=2, blocksize=self.blocksize) as rec:
                    while self._running and self.enabled and self.mic_open:
                        data = rec.record(numframes=self.blocksize)
                        pcm = np.clip(data * 32767.0, -32768, 32767).astype(np.int16).tobytes()
                        if self.on_pcm_chunk:
                            self.on_pcm_chunk(pcm)
            except Exception as exc:
                logger.debug("Erro no loopback WASAPI: %s", exc)
                time.sleep(0.8)


# =============================================================================
# Saídas Broadcast do PlenárioTV Core: VirtualCam + MJPEG HTTP + RTSP + NDI
# =============================================================================

class VirtualCamOutput:
    """Envia o vídeo de Programa composto (RGB) para Webcam Virtual (OBS Virtual Camera / pyvirtualcam)."""

    def __init__(self, width: int = 1280, height: int = 720, fps: int = 30) -> None:
        self.width = width
        self.height = height
        self.fps = fps
        self._cam = None
        self.active = False
        self.device_name = ""
        self.last_error = ""

    def start(self) -> Tuple[bool, str]:
        if self.active:
            return True, f"Ativa ({self.device_name})"
        try:
            import pyvirtualcam  # type: ignore

            try:
                self._cam = pyvirtualcam.Camera(
                    width=self.width,
                    height=self.height,
                    fps=self.fps,
                    fmt=pyvirtualcam.PixelFormat.RGB,
                    backend="obs",
                )
            except Exception:
                self._cam = pyvirtualcam.Camera(
                    width=self.width,
                    height=self.height,
                    fps=self.fps,
                    fmt=pyvirtualcam.PixelFormat.RGB,
                )
            self.active = True
            self.device_name = getattr(self._cam, "device", "OBS Virtual Camera")
            self.last_error = ""
            logger.info("VirtualCam iniciada: %s (%dx%d @ %dfps)", self.device_name, self.width, self.height, self.fps)
            return True, f"Ativa: {self.device_name}"
        except Exception as exc:
            self.active = False
            self.last_error = str(exc)
            logger.warning("Falha ao iniciar Webcam Virtual: %s", exc)
            return False, f"Indisponível: {exc}"

    def send_rgb_frame(self, rgb_frame) -> None:
        if not self.active or self._cam is None or rgb_frame is None:
            return
        try:
            self._cam.send(rgb_frame)
        except Exception as exc:
            logger.debug("Erro ao enviar frame para VirtualCam: %s", exc)

    def stop(self) -> None:
        self.active = False
        if self._cam is not None:
            try:
                self._cam.close()
            except Exception:
                pass
            self._cam = None


class MjpegStreamServer:
    """
    Servidor HTTP MJPEG integrado (compatível nativamente com OBS Studio e VLC via IP local).
    Endpoint: ``http://<IP_LOCAL>:<PORTA>/stream.mjpg``
    """

    def __init__(self, port: int = 8080) -> None:
        self.port = int(port)
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._latest_jpeg: bytes = b""
        self._frame_cond = threading.Condition()
        self._clients_count = 0
        self.active = False

    @property
    def clients_count(self) -> int:
        return self._clients_count

    def update_jpeg(self, jpeg_bytes: bytes) -> None:
        if not self.active or not jpeg_bytes:
            return
        with self._frame_cond:
            self._latest_jpeg = jpeg_bytes
            self._frame_cond.notify_all()

    def start(self, port: Optional[int] = None) -> Tuple[bool, str]:
        if self.active:
            return True, f"Rodando na porta {self.port}"
        if port is not None:
            self.port = int(port)

        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                if self.path in ("/", "/index.html"):
                    html = (
                        "<html><body style='margin:0;background:#0F1117;display:flex;"
                        "justify-content:center;align-items:center;height:100vh;'>"
                        "<img src='/stream.mjpg' style='max-width:100%;max-height:100%;'/>"
                        "</body></html>"
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html)))
                    self.end_headers()
                    self.wfile.write(html)
                    return

                if self.path.startswith("/stream"):
                    self.send_response(200)
                    self.send_header("Age", "0")
                    self.send_header("Cache-Control", "no-cache, private")
                    self.send_header("Pragma", "no-cache")
                    self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=PLENARIOTVFRAME")
                    self.end_headers()
                    parent._clients_count += 1
                    try:
                        while parent.active:
                            with parent._frame_cond:
                                parent._frame_cond.wait(timeout=0.5)
                                frame = parent._latest_jpeg
                            if not frame:
                                continue
                            self.wfile.write(
                                b"--PLENARIOTVFRAME\r\n"
                                b"Content-Type: image/jpeg\r\n"
                                + f"Content-Length: {len(frame)}\r\n\r\n".encode("ascii")
                                + frame
                                + b"\r\n"
                            )
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                    finally:
                        parent._clients_count = max(0, parent._clients_count - 1)
                    return

                self.send_error(404)

        try:
            self._server = ThreadingHTTPServer(("0.0.0.0", self.port), _Handler)
            self._server.daemon_threads = True
            self.active = True
            self._thread = threading.Thread(
                target=self._server.serve_forever, name="MJPEG-Server", daemon=True
            )
            self._thread.start()
            logger.info("Servidor MJPEG iniciado em 0.0.0.0:%d/stream.mjpg", self.port)
            return True, f"Ativo na porta {self.port}"
        except Exception as exc:
            self.active = False
            return False, f"Erro ao abrir porta {self.port}: {exc}"

    def stop(self) -> None:
        self.active = False
        with self._frame_cond:
            self._frame_cond.notify_all()
        if self._server:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None


class RtspFfmpegOutput:
    """Saída RTSP opcional via FFmpeg (publica H.264 ultrabaixa latência para servidor RTSP/MediaMTX)."""

    def __init__(self, width: int = 1280, height: int = 720, fps: int = 25) -> None:
        self.width = width
        self.height = height
        self.fps = fps
        self.active = False
        self._proc: Optional[subprocess.Popen] = None

    def start(self, rtsp_url: str) -> Tuple[bool, str]:
        if self.active:
            return True, f"RTSP ativo ({rtsp_url})"
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            return False, "FFmpeg não encontrado no PATH (use MJPEG ou coloque ffmpeg.exe na pasta)."
        cmd = [
            ffmpeg,
            "-y",
            "-f", "rawvideo",
            "-vcodec", "rawvideo",
            "-pix_fmt", "rgb24",
            "-s", f"{self.width}x{self.height}",
            "-r", str(self.fps),
            "-i", "-",
            "-c:v", "libx264",
            "-preset", "ultrafast",
            "-tune", "zerolatency",
            "-f", "rtsp",
            "-rtsp_transport", "tcp",
            rtsp_url,
        ]
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self.active = True
            return True, f"Publicando RTSP em {rtsp_url}"
        except Exception as exc:
            self.active = False
            return False, f"Erro FFmpeg RTSP: {exc}"

    def send_rgb_frame(self, rgb_frame) -> None:
        if not self.active or self._proc is None or self._proc.stdin is None or rgb_frame is None:
            return
        try:
            self._proc.stdin.write(rgb_frame.tobytes())
        except Exception:
            self.stop()

    def stop(self) -> None:
        self.active = False
        if self._proc:
            try:
                if self._proc.stdin:
                    self._proc.stdin.close()
                self._proc.terminate()
            except Exception:
                pass
            self._proc = None


class NdiStreamOutput:
    """Saída NDI opcional (utiliza ``NDIlib`` / ``ndi-python`` quando instalado no Windows)."""

    def __init__(self, source_name: str = "PlenárioTV Core Broadcast (TCE-PE)") -> None:
        self.source_name = source_name
        self.active = False
        self._ndi = None
        self._sender = None
        self._frame_struct = None

    def start(self) -> Tuple[bool, str]:
        if self.active:
            return True, f"NDI ativo ({self.source_name})"
        try:
            import NDIlib as ndi  # type: ignore

            if not ndi.initialize():
                return False, "Falha ao inicializar NDI Runtime."
            send_settings = ndi.SendCreate()
            send_settings.ndi_name = self.source_name
            self._sender = ndi.send_create(send_settings)
            if self._sender is None:
                return False, "Falha ao criar emissor NDI."
            self._ndi = ndi
            self._frame_struct = ndi.VideoFrameV2()
            self._frame_struct.FourCC = ndi.FOURCC_VIDEO_TYPE_RGBA
            self.active = True
            return True, f"NDI ativo: {self.source_name}"
        except ImportError:
            return False, "Pacote ndi-python/NDI Runtime não instalado (MJPEG pronto para OBS/VLC)."
        except Exception as exc:
            return False, f"Erro NDI: {exc}"

    def send_rgba_frame(self, rgba_frame) -> None:
        if not self.active or not self._ndi or not self._sender or rgba_frame is None:
            return
        try:
            self._frame_struct.data = rgba_frame
            self._ndi.send_send_video_v2(self._sender, self._frame_struct)
        except Exception as exc:
            logger.debug("Erro NDI send: %s", exc)

    def stop(self) -> None:
        self.active = False
        if self._ndi and self._sender:
            try:
                self._ndi.send_destroy(self._sender)
            except Exception:
                pass
        self._sender = None
