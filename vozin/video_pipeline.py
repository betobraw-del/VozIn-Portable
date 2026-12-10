"""
vozin.video_pipeline — Pipeline de Vídeo de Baixa Latência, PTZ/Color Grading,
Warm Stream, Áudio Loopback WASAPI e Saídas Broadcast (VirtualCam, MJPEG, RTSP, NDI).

Principais responsabilidades:
- Captura de vídeo resiliente (Webcam OpenCV, Tela Cheia via ``mss`` ou Janela Específica)
  com suporte a pausa/liberação imediata do dispositivo USB em ``WTS_SESSION_LOCK``.
- Processamento PTZ Digital (Pan, Tilt, Zoom 1.0x–4.0x) e ajustes de imagem na ordem:
  **Brilho -> Contraste -> Cor (Saturação) -> Temperatura de Cor -> Gama**.
- Captura de Áudio Loopback WASAPI via ``soundcard`` (enviado somente com microfone LIGADO).
- Saídas Broadcast do VozInCore:
  * Webcam Virtual (``pyvirtualcam`` / OBS Virtual Camera) para Google Meet
  * Servidor HTTP MJPEG nativo (``http://<ip>:<porta>/stream.mjpg``) para OBS Studio e VLC
  * Ponte RTSP opcional via FFmpeg e NDI opcional via ``NDIlib``
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import threading
import time
from dataclasses import asdict, dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("vozin.video_pipeline")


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


def apply_ptz_and_color(frame_bgr, settings: PTZImageSettings, out_size: Tuple[int, int] = (1280, 720)):
    """
    Aplica Zoom/Pan/Tilt digital e cadeia de cor otimizada em OpenCV/NumPy:
    1. Zoom + Pan/Tilt digital
    2. Brilho
    3. Contraste
    4. Cor (Saturação)
    5. Temperatura de Cor
    6. Gama (via LUT pré-calculada)
    """
    import cv2  # type: ignore
    import numpy as np  # type: ignore

    if frame_bgr is None:
        return None

    h, w = frame_bgr.shape[:2]
    img = frame_bgr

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
        alpha = 1.0 + (settings.contrast / 100.0)  # 0.0 .. 2.0
        beta = float(settings.brightness) * 1.28 + 128.0 * (1.0 - alpha)
        img = cv2.convertScaleAbs(img, alpha=max(0.05, alpha), beta=beta)

    # 4) Cor (Saturação)
    if settings.saturation != 0:
        hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV).astype(np.float32)
        sat_scale = max(0.0, 1.0 + settings.saturation / 100.0)
        hsv[:, :, 1] = np.clip(hsv[:, :, 1] * sat_scale, 0, 255)
        img = cv2.cvtColor(hsv.astype(np.uint8), cv2.COLOR_HSV2BGR)

    # 5) Temperatura de Cor (BGR: azul = canal 0, vermelho = canal 2)
    if settings.temperature != 0:
        temp = settings.temperature / 100.0
        b_gain = max(0.4, min(1.6, 1.0 - 0.28 * temp))
        r_gain = max(0.4, min(1.6, 1.0 + 0.28 * temp))
        f = img.astype(np.float32)
        f[:, :, 0] *= b_gain
        f[:, :, 2] *= r_gain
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

    return img


def make_placeholder_frame(width: int = 1280, height: int = 720, title: str = "VOZIN • SEM SINAL DE CÂMERA"):
    """Gera quadro elegante de standby quando não há webcam física conectada."""
    import cv2  # type: ignore
    import numpy as np  # type: ignore

    frame = np.zeros((height, width, 3), dtype=np.uint8)
    frame[:, :] = (24, 18, 15)  # BGR escuro broadcast
    cv2.rectangle(frame, (40, 40), (width - 40, height - 40), (58, 44, 38), 2)
    cv2.putText(
        frame,
        title,
        (width // 2 - 280, height // 2),
        cv2.FONT_HERSHEY_SIMPLEX,
        1.0,
        (232, 168, 0),
        2,
        cv2.LINE_AA,
    )
    return frame


def enumerate_webcams(max_index: int = 5) -> List[Tuple[int, str]]:
    """Enumera webcams locais disponíveis de forma rápida e segura."""
    cams: List[Tuple[int, str]] = []
    try:
        import cv2  # type: ignore
        import sys

        backend = cv2.CAP_DSHOW if sys.platform == "win32" else cv2.CAP_ANY
        for idx in range(max_index):
            cap = cv2.VideoCapture(idx, backend)
            if cap is not None and cap.isOpened():
                cams.append((idx, f"Webcam {idx}"))
                cap.release()
    except Exception:
        pass
    if not cams:
        cams.append((0, "Webcam 0 (Padrão)"))
    return cams


# =============================================================================
# Captura Resiliente com Pausa de Sessão Windows (Webcam / Tela Cheia / Janela)
# =============================================================================

class LocalVideoCapturer:
    """
    Thread de captura de vídeo para VozInCore (câmera local) e VozInPonto (webcam / tela / janela).

    Suporta ``pause_for_session_lock()`` e ``resume_from_session_unlock()`` acionados por
    ``WM_WTSSESSION_CHANGE`` para liberar imediatamente o driver USB da webcam ao bloquear o PC.
    """

    def __init__(
        self,
        source_type: str = "webcam",     # "webcam" | "screen" | "window"
        camera_index: int = 0,
        window_hwnd: int = 0,
        width: int = 1280,
        height: int = 720,
        fps: int = 25,
        on_frame: Optional[Callable[[Any], None]] = None,
    ) -> None:
        self.source_type = source_type
        self.camera_index = int(camera_index)
        self.window_hwnd = int(window_hwnd)
        self.width = int(width)
        self.height = int(height)
        self.fps = max(5, int(fps))
        self.on_frame = on_frame

        self._running = False
        self._paused_lock = False
        self._reopen_needed = False
        self._lock = threading.Lock()
        self._latest_frame = None
        self._thread: Optional[threading.Thread] = None

    def set_source(self, source_type: str, camera_index: int = 0, window_hwnd: int = 0) -> None:
        with self._lock:
            self.source_type = source_type
            self.camera_index = int(camera_index)
            self.window_hwnd = int(window_hwnd)
            self._reopen_needed = True

    def pause_for_session_lock(self) -> None:
        """Libera a webcam USB imediatamente ao detectar WTS_SESSION_LOCK."""
        with self._lock:
            self._paused_lock = True
            self._reopen_needed = True
        logger.info("Captura de vídeo pausada e dispositivo USB liberado (WTS_SESSION_LOCK).")

    def resume_from_session_unlock(self) -> None:
        """Retoma a captura automaticamente ao detectar WTS_SESSION_UNLOCK."""
        with self._lock:
            self._paused_lock = False
            self._reopen_needed = True
        logger.info("Captura de vídeo retomada (WTS_SESSION_UNLOCK).")

    def get_latest_frame(self):
        with self._lock:
            return self._latest_frame

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, name="VideoCapturer", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False

    def _open_camera(self, index: int):
        import cv2  # type: ignore
        import sys

        backend = cv2.CAP_DSHOW if sys.platform == "win32" else cv2.CAP_ANY
        cap = cv2.VideoCapture(index, backend)
        if cap is not None and cap.isOpened():
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
            cap.set(cv2.CAP_PROP_FPS, self.fps)
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            return cap
        if cap is not None:
            cap.release()
        return None

    def _loop(self) -> None:
        try:
            import cv2  # type: ignore
            import numpy as np  # type: ignore
        except ImportError:
            logger.warning("OpenCV/NumPy não instalados; captura de vídeo em modo inativo.")
            return

        cap = None
        sct = None
        interval = 1.0 / float(self.fps)

        try:
            while self._running:
                t0 = time.monotonic()
                with self._lock:
                    paused = self._paused_lock
                    reopen = self._reopen_needed
                    src_type = self.source_type
                    cam_idx = self.camera_index
                    win_hwnd = self.window_hwnd
                    self._reopen_needed = False

                if paused:
                    if cap is not None:
                        cap.release()
                        cap = None
                    time.sleep(0.25)
                    continue

                if reopen and cap is not None:
                    cap.release()
                    cap = None

                frame = None

                if src_type == "webcam":
                    if cap is None:
                        cap = self._open_camera(cam_idx)
                    if cap is not None:
                        ok, f = cap.read()
                        if ok and f is not None:
                            frame = f
                        else:
                            cap.release()
                            cap = None
                    if frame is None:
                        frame = make_placeholder_frame(self.width, self.height, f"WEBCAM {cam_idx} INDISPONIVEL")

                elif src_type in ("screen", "window"):
                    if cap is not None:
                        cap.release()
                        cap = None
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
                        frame = cv2.cvtColor(shot, cv2.COLOR_BGRA2BGR)
                        frame = cv2.resize(frame, (self.width, self.height), interpolation=cv2.INTER_LINEAR)
                    except Exception as exc:
                        logger.debug("Erro na captura mss (%s): %s", src_type, exc)
                        frame = make_placeholder_frame(self.width, self.height, "CAPTURA DE TELA INDISPONIVEL")

                if frame is not None:
                    with self._lock:
                        self._latest_frame = frame
                    if self.on_frame:
                        try:
                            self.on_frame(frame)
                        except Exception:
                            pass

                dt = time.monotonic() - t0
                if dt < interval:
                    time.sleep(interval - dt)
        finally:
            if cap is not None:
                cap.release()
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
    Captura áudio do sistema (Loopback WASAPI via ``soundcard``) no VozInPonto.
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
# Saídas Broadcast do VozInCore: VirtualCam + MJPEG HTTP + RTSP + NDI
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
                    self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=VOZINFRAME")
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
                                b"--VOZINFRAME\r\n"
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

    def __init__(self, source_name: str = "VozInCore Broadcast (TCE-PE)") -> None:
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
