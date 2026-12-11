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

import json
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


def bgr_to_contiguous_rgb(frame):
    """
    Converte qualquer quadro OpenCV (BGR, BGRA ou Grayscale) em array RGB ``uint8``
    contíguo em memória: ``np.ascontiguousarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))``.
    """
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
    """
    Converte quadro RGB contíguo (H, W, 3) em ``QImage`` independente de buffer via ``.copy()``.
    O ``.copy()`` é obrigatório para impedir que o GC do Python libere o buffer antes do paint.
    """
    import numpy as np  # type: ignore
    from PySide6.QtGui import QImage

    frame = np.ascontiguousarray(frame_rgb, dtype=np.uint8)
    h, w = frame.shape[:2]
    bytes_per_line = w * 3
    try:
        return QImage(frame.data, w, h, bytes_per_line, QImage.Format.Format_RGB888).copy()
    except TypeError:
        # Compatibilidade com builds PySide6 + NumPy 2.x que exigem buffer 1D/bytes
        return QImage(frame.tobytes(), w, h, bytes_per_line, QImage.Format.Format_RGB888).copy()


def apply_ptz_and_color(frame_rgb, settings: PTZImageSettings, out_size: Tuple[int, int] = (1280, 720)):
    """
    Aplica Zoom/Pan/Tilt digital e cadeia de cor otimizada em OpenCV/NumPy (entrada e saída RGB contígua):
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
        alpha = 1.0 + (settings.contrast / 100.0)  # 0.0 .. 2.0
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
    width: int = 640,
    height: int = 480,
    title: str = "Sem sinal de video",
    subtitle: str = "",
):
    """Gera quadro discreto centralizado em RGB contíguo (nunca tela preta silenciosa)."""
    import cv2  # type: ignore
    import numpy as np  # type: ignore

    w = max(160, int(width))
    h = max(90, int(height))
    frame = np.zeros((h, w, 3), dtype=np.uint8)
    frame[:, :] = (16, 20, 28)  # RGB escuro broadcast
    cv2.rectangle(frame, (12, 12), (w - 12, h - 12), (46, 56, 74), 1)

    font = cv2.FONT_HERSHEY_SIMPLEX
    scale = max(0.45, min(0.95, w / 820.0))
    thickness = 2 if w >= 640 else 1

    # Remove acentos para compatibilidade total com cv2.putText (ASCII)
    clean_title = (
        title.replace("í", "i").replace("Í", "I")
        .replace("á", "a").replace("ã", "a").replace("â", "a")
        .replace("é", "e").replace("ê", "e")
        .replace("ó", "o").replace("ô", "o").replace("õ", "o")
        .replace("ú", "u").replace("ç", "c")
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


DEFAULT_CAPTURE_WIDTH = 640
DEFAULT_CAPTURE_HEIGHT = 480

_IR_CAMERA_RE = re.compile(r"\b(ir|infrared|windows\s+hello|depth)\b", re.IGNORECASE)

# Script PowerShell C# DirectShow COM (ICreateDevEnum + CLSID_VideoInputDeviceCategory)
# Fallback zero-dependência caso pygrabber não esteja instalado no Windows
_PS_DSHOW_ENUM_SCRIPT = r"""
$code = @"
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.ComTypes;

public class DShowEnum {
    [ComImport, Guid("29840822-5B84-11D0-BD3B-00A0C911CE86"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface ICreateDevEnum {
        [PreserveSig]
        int CreateClassEnumerator(ref Guid pType, out IEnumMoniker ppEnumMoniker, int dwFlags);
    }

    [ComImport, Guid("55272A00-42CB-11CE-8135-00AA004BB851"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IPropertyBag {
        [PreserveSig]
        int Read([MarshalAs(UnmanagedType.LPWStr)] string pszPropName, out object pVar, IntPtr pErrorLog);
    }

    public static string[] ListDevices() {
        var list = new List<string>();
        Guid clsidDevEnum = new Guid("62BE5D10-60EB-11d0-BD3B-00A0C911CE86");
        Guid clsidVideoIn = new Guid("860BB310-5D01-11d0-BD3B-00A0C911CE86");
        Guid iidBag = new Guid("55272A00-42CB-11CE-8135-00AA004BB851");
        Type t = Type.GetTypeFromCLSID(clsidDevEnum);
        ICreateDevEnum devEnum = (ICreateDevEnum)Activator.CreateInstance(t);
        IEnumMoniker enumMon;
        if (devEnum.CreateClassEnumerator(ref clsidVideoIn, out enumMon, 0) != 0 || enumMon == null)
            return list.ToArray();
        IMoniker[] mon = new IMoniker[1];
        IntPtr fetched = IntPtr.Zero;
        while (enumMon.Next(1, mon, fetched) == 0 && mon[0] != null) {
            try {
                object bagObj;
                mon[0].BindToStorage(null, null, ref iidBag, out bagObj);
                IPropertyBag bag = (IPropertyBag)bagObj;
                object val;
                if (bag.Read("FriendlyName", out val, IntPtr.Zero) == 0 && val != null)
                    list.Add(val.ToString());
                else
                    list.Add("Camera");
            } catch {
                list.Add("Camera");
            }
            Marshal.ReleaseComObject(mon[0]);
        }
        Marshal.ReleaseComObject(enumMon);
        Marshal.ReleaseComObject(devEnum);
        return list.ToArray();
    }
}
"@
Add-Type -TypeDefinition $code -Language CSharp | Out-Null
[DShowEnum]::ListDevices() | ConvertTo-Json -Compress
"""


def _is_windows() -> bool:
    import os
    import sys

    return sys.platform == "win32" or os.name == "nt"


def is_infrared_camera_name(name: str) -> bool:
    """Retorna True para câmeras infravermelhas / Windows Hello / Depth que entregam tela preta."""
    if not name:
        return False
    low = name.lower()
    if "ir camera" in low or "infrared" in low or "windows hello" in low:
        return True
    return bool(_IR_CAMERA_RE.search(name))


def get_dshow_camera_names(max_index: int = 6) -> Dict[int, str]:
    """
    Mapeia os nomes reais das câmeras DirectShow do Windows (ex.: ``'Logitech Brio'``,
    ``'HP HD Camera'``) para seus índices exatos (0 a ``max_index - 1``):
    1. Preferencial: ``pygrabber`` (``FilterGraph().get_input_devices()``).
    2. Fallback automático: DirectShow COM (``ICreateDevEnum``) via PowerShell sem console.
    """
    if not _is_windows():
        return {}

    # 1) pygrabber — ordem exata do grafo DirectShow (0, 1, 2, ...)
    try:
        from pygrabber.dshow_graph import FilterGraph  # type: ignore

        graph = FilterGraph()
        devices = graph.get_input_devices() or []
        mapping = {
            idx: str(name).strip()
            for idx, name in enumerate(devices[:max_index])
            if str(name).strip()
        }
        if mapping:
            logger.info("Câmeras DirectShow detectadas via pygrabber: %s", mapping)
            return mapping
    except ImportError:
        logger.debug("pygrabber não instalado; tentando fallback DirectShow COM via PowerShell.")
    except Exception as exc:
        logger.debug("Erro ao listar câmeras via pygrabber: %s", exc)

    # 2) Fallback DirectShow COM via PowerShell (mesma ordem CLSID_VideoInputDeviceCategory)
    try:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", _PS_DSHOW_ENUM_SCRIPT],
            capture_output=True,
            text=True,
            timeout=5.0,
            creationflags=creationflags,
        )
        raw = (proc.stdout or "").strip()
        if proc.returncode == 0 and raw:
            parsed = json.loads(raw)
            if isinstance(parsed, str):
                parsed = [parsed]
            if isinstance(parsed, list):
                mapping = {
                    idx: str(name).strip()
                    for idx, name in enumerate(parsed[:max_index])
                    if str(name).strip()
                }
                if mapping:
                    logger.info("Câmeras DirectShow detectadas via COM/PowerShell: %s", mapping)
                    return mapping
    except Exception as exc:
        logger.debug("Fallback DirectShow PowerShell indisponível: %s", exc)

    return {}


def _frame_brightness_mean(frame) -> float:
    """Calcula a média de brilho do quadro com segurança (0.0 se vazio/inválido)."""
    if frame is None or getattr(frame, "size", 0) == 0:
        return 0.0
    try:
        return float(frame.mean())
    except Exception:
        return 0.0


def _format_shape(frame) -> str:
    if frame is None:
        return "None"
    try:
        return str(tuple(int(x) for x in frame.shape)).replace(" ", "")
    except Exception:
        return "None"


def open_camera_with_fallback(
    index: int,
    width: int = 1280,
    height: int = 720,
    fps: int = 25,
    msmf_probe_reads: int = 20,
) -> Tuple[Any, str]:
    """
    Abre a webcam no Windows com fallback automático de backend:
    1. Tenta primeiro ``cv2.VideoCapture(idx, cv2.CAP_MSMF)`` (Media Foundation — resolve
       quadros zerados na Logitech Brio e HP HD Camera) testando até ``20`` leituras.
    2. Se não abrir ou retornar quadros pretos (``frame.mean() < 1.0``) nas primeiras 20
       leituras, faz fallback para ``cv2.VideoCapture(idx, cv2.CAP_DSHOW)`` forçando
       ``MJPG`` + ``1280x720``.

    Retorna ``(cap, backend_name)``, onde ``backend_name`` é ``"MSMF"``, ``"DSHOW"``,
    ``"DEFAULT"`` ou ``"NONE"``.
    """
    import os
    import cv2  # type: ignore

    idx = int(index)
    target_fps = max(5, int(fps))

    if not _is_windows():
        cap = cv2.VideoCapture(idx)
        if cap is not None and cap.isOpened():
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            return cap, "DEFAULT"
        if cap is not None:
            cap.release()
        return None, "NONE"

    # Evita congelamentos/quadros pretos em transformações de hardware do Media Foundation
    os.environ.setdefault("OPENCV_VIDEOIO_MSMF_ENABLE_HW_TRANSFORMS", "0")

    # 1) Tentativa prioritária: Media Foundation (CAP_MSMF)
    cap_msmf = None
    try:
        cap_msmf = cv2.VideoCapture(idx, cv2.CAP_MSMF)
        if cap_msmf is not None and cap_msmf.isOpened():
            cap_msmf.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            msmf_ok = False
            for _ in range(max(1, int(msmf_probe_reads))):
                ok, frame = cap_msmf.read()
                if ok and frame is not None and frame.size > 0 and _frame_brightness_mean(frame) >= 1.0:
                    msmf_ok = True
                    break
                time.sleep(0.03)
            if msmf_ok:
                logger.info(
                    "Webcam %d aberta via CAP_MSMF (%.0fx%.0f).",
                    idx,
                    cap_msmf.get(cv2.CAP_PROP_FRAME_WIDTH),
                    cap_msmf.get(cv2.CAP_PROP_FRAME_HEIGHT),
                )
                return cap_msmf, "MSMF"
            logger.warning(
                "Webcam %d em CAP_MSMF retornou quadros pretos nas primeiras %d leituras; fallback para CAP_DSHOW.",
                idx,
                msmf_probe_reads,
            )
            cap_msmf.release()
            cap_msmf = None
        elif cap_msmf is not None:
            cap_msmf.release()
            cap_msmf = None
    except Exception as exc:
        logger.debug("Falha ao abrir webcam %d via CAP_MSMF: %s", idx, exc)
        if cap_msmf is not None:
            try:
                cap_msmf.release()
            except Exception:
                pass

    # 2) Fallback: DirectShow (CAP_DSHOW) forçando MJPG + 1280x720
    cap_dshow = cv2.VideoCapture(idx, cv2.CAP_DSHOW)
    if cap_dshow is not None and cap_dshow.isOpened():
        cap_dshow.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        cap_dshow.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
        cap_dshow.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
        cap_dshow.set(cv2.CAP_PROP_FPS, target_fps)
        cap_dshow.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        logger.info(
            "Webcam %d aberta via fallback CAP_DSHOW MJPG (%.0fx%.0f).",
            idx,
            cap_dshow.get(cv2.CAP_PROP_FRAME_WIDTH),
            cap_dshow.get(cv2.CAP_PROP_FRAME_HEIGHT),
        )
        return cap_dshow, "DSHOW"

    if cap_dshow is not None:
        cap_dshow.release()
    return None, "NONE"


def open_dshow_capture(
    index: int,
    width: int = 1280,
    height: int = 720,
    fps: int = 25,
    warmup_frames: int = 20,
):
    """Wrapper compatível que delega para ``open_camera_with_fallback`` (MSMF -> DSHOW MJPG)."""
    cap, _backend = open_camera_with_fallback(
        index=index,
        width=width,
        height=height,
        fps=fps,
        msmf_probe_reads=warmup_frames,
    )
    return cap


# =============================================================================
# Registro Singleton de Câmeras (Garante UMA única instância VideoCapture/dispositivo)
# =============================================================================

class _SharedCameraStream:
    """Mantém exatamente UMA instância ``cv2.VideoCapture`` para um índice de webcam."""

    WARMUP_SECONDS = 2.0

    def __init__(
        self,
        camera_index: int,
        width: int = DEFAULT_CAPTURE_WIDTH,
        height: int = DEFAULT_CAPTURE_HEIGHT,
        fps: int = 25,
    ) -> None:
        self.camera_index = int(camera_index)
        self.width = int(width) if width > 0 else DEFAULT_CAPTURE_WIDTH
        self.height = int(height) if height > 0 else DEFAULT_CAPTURE_HEIGHT
        self.fps = max(5, int(fps))

        self._lock = threading.Lock()
        self._subscribers: Dict[int, Callable[[Any], None]] = {}
        self._running = False
        self._paused = False
        self._latest_frame = None
        self._diagnostic_msg: str = ""
        self._backend_name: str = "NONE"
        self._thread: Optional[threading.Thread] = None

    def add_subscriber(self, sub_id: int, callback: Callable[[Any], None]) -> None:
        with self._lock:
            self._subscribers[sub_id] = callback
            need_start = not self._running
            if need_start:
                self._running = True
        if need_start:
            self._thread = threading.Thread(
                target=self._capture_loop,
                name=f"SharedWebcam-{self.camera_index}",
                daemon=True,
            )
            self._thread.start()

    def remove_subscriber(self, sub_id: int) -> bool:
        """Remove assinante. Retorna True se não restarem assinantes e a câmera foi encerrada."""
        with self._lock:
            self._subscribers.pop(sub_id, None)
            empty = len(self._subscribers) == 0
            if empty:
                self._running = False
        thread = self._thread
        if empty and thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.5)
        return empty

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            self._paused = bool(paused)

    def get_latest_frame(self):
        with self._lock:
            return self._latest_frame

    def get_diagnostic_message(self) -> str:
        with self._lock:
            return self._diagnostic_msg

    def is_active(self) -> bool:
        with self._lock:
            return self._running and not self._paused

    def _capture_loop(self) -> None:
        try:
            import cv2  # noqa: F401
        except ImportError:
            logger.warning("OpenCV não instalado; SharedCameraStream inativo.")
            return

        cap = None
        backend_name = "NONE"
        opened_at = 0.0
        consecutive_ret_false = 0
        interval = 1.0 / float(self.fps)

        try:
            while True:
                t0 = time.monotonic()
                with self._lock:
                    running = self._running
                    paused = self._paused
                    subs = list(self._subscribers.values())

                if not running:
                    break

                if paused:
                    if cap is not None:
                        cap.release()
                        cap = None
                        backend_name = "NONE"
                    time.sleep(0.25)
                    continue

                if cap is None:
                    cap, backend_name = open_camera_with_fallback(
                        self.camera_index,
                        width=self.width,
                        height=self.height,
                        fps=self.fps,
                        msmf_probe_reads=20,
                    )
                    opened_at = time.monotonic()
                    consecutive_ret_false = 0
                    with self._lock:
                        self._backend_name = backend_name

                frame_rgb = None
                diag_msg = ""

                if cap is not None:
                    ok, raw = cap.read()
                    mean_val = _frame_brightness_mean(raw) if ok else 0.0
                    shape_str = _format_shape(raw)
                    in_warmup = (time.monotonic() - opened_at) < self.WARMUP_SECONDS

                    if ok and raw is not None and raw.size > 0 and mean_val >= 1.0:
                        frame_rgb = bgr_to_contiguous_rgb(raw)
                        consecutive_ret_false = 0
                        diag_msg = ""
                    elif in_warmup:
                        # Durante os primeiros 2s (warm-up do sensor): descarta quadros escuros
                        # mantendo o loop de leitura contínuo sem encerrar nem travar a captura
                        consecutive_ret_false = 0 if ok else (consecutive_ret_false + 1)
                        diag_msg = ""
                    else:
                        # Após 2s sem sinal válido: mantém loop ativo e exibe diagnóstico detalhado
                        diag_msg = (
                            f"Sem sinal [{backend_name} idx={self.camera_index} "
                            f"ret={bool(ok)} shape={shape_str} mean={mean_val:.1f}]"
                        )
                        frame_rgb = make_placeholder_frame(
                            max(640, self.width),
                            max(360, self.height),
                            title=diag_msg,
                        )
                        if not ok:
                            consecutive_ret_false += 1
                            if consecutive_ret_false >= 75:
                                logger.warning(
                                    "Webcam %d (%s) retornou ret=False por %d leituras; tentando reabrir...",
                                    self.camera_index,
                                    backend_name,
                                    consecutive_ret_false,
                                )
                                cap.release()
                                cap = None
                                backend_name = "NONE"
                                consecutive_ret_false = 0
                        else:
                            # ret=True mas mean < 1.0: NÃO fecha nem trava a captura; segue lendo
                            consecutive_ret_false = 0
                else:
                    diag_msg = (
                        f"Sem sinal [{backend_name} idx={self.camera_index} "
                        f"ret=False shape=None mean=0.0]"
                    )
                    frame_rgb = make_placeholder_frame(
                        max(640, self.width),
                        max(360, self.height),
                        title=diag_msg,
                    )

                with self._lock:
                    self._diagnostic_msg = diag_msg
                    if frame_rgb is not None:
                        self._latest_frame = frame_rgb

                if frame_rgb is not None:
                    for cb in subs:
                        try:
                            cb(frame_rgb)
                        except Exception as exc:
                            logger.debug("Erro no callback de quadro da webcam %d: %s", self.camera_index, exc)

                dt = time.monotonic() - t0
                if dt < interval:
                    time.sleep(interval - dt)
        finally:
            if cap is not None:
                cap.release()
                logger.info("Webcam %d liberada (SharedCameraStream encerrado).", self.camera_index)


class SharedCameraRegistry:
    """
    Gerenciador Singleton de dispositivos de webcam por processo.

    Impede que múltiplas threads (ex.: Warm Stream, Self-Preview PiP, Monitor Local ou
    re-varredura do dropdown) abram duas instâncias ``cv2.VideoCapture`` para a mesma webcam.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._streams: Dict[int, _SharedCameraStream] = {}
        self._next_sub_id = 1

    def subscribe(
        self,
        camera_index: int,
        callback: Callable[[Any], None],
        width: int = DEFAULT_CAPTURE_WIDTH,
        height: int = DEFAULT_CAPTURE_HEIGHT,
        fps: int = 25,
    ) -> int:
        idx = int(camera_index)
        with self._lock:
            sub_id = self._next_sub_id
            self._next_sub_id += 1
            stream = self._streams.get(idx)
            if stream is None:
                stream = _SharedCameraStream(idx, width=width, height=height, fps=fps)
                self._streams[idx] = stream
            stream.add_subscriber(sub_id, callback)
            return sub_id

    def unsubscribe(self, camera_index: int, sub_id: int) -> None:
        idx = int(camera_index)
        stream = None
        with self._lock:
            stream = self._streams.get(idx)
        if stream is not None:
            empty = stream.remove_subscriber(sub_id)
            if empty:
                with self._lock:
                    if self._streams.get(idx) is stream:
                        del self._streams[idx]

    def set_paused(self, camera_index: int, paused: bool) -> None:
        with self._lock:
            stream = self._streams.get(int(camera_index))
        if stream is not None:
            stream.set_paused(paused)

    def is_device_open(self, camera_index: int) -> bool:
        with self._lock:
            stream = self._streams.get(int(camera_index))
            return stream is not None and stream.is_active()

    def active_indices(self) -> List[int]:
        with self._lock:
            return [idx for idx, s in self._streams.items() if s.is_active()]

    def get_latest_frame(self, camera_index: int):
        with self._lock:
            stream = self._streams.get(int(camera_index))
        return stream.get_latest_frame() if stream is not None else None

    def get_diagnostic_message(self, camera_index: int) -> str:
        with self._lock:
            stream = self._streams.get(int(camera_index))
        return stream.get_diagnostic_message() if stream is not None else ""


CAMERA_REGISTRY = SharedCameraRegistry()


def enumerate_webcams(max_index: int = 6) -> List[Tuple[int, str]]:
    """
    Lista webcams disponíveis mapeando os nomes reais DirectShow (ex.: ``'Logitech Brio'``,
    ``'HP HD Camera'``) aos índices exatos ``0..5`` via ``pygrabber`` (ou DirectShow COM),
    filtrando automaticamente dispositivos infravermelhos (``IR Camera`` / Windows Hello).

    Se não houver lista DirectShow (ex.: Linux), realiza varredura segura via OpenCV
    sem reabrir índices já ativos no ``CAMERA_REGISTRY``.
    """
    cams: List[Tuple[int, str]] = []

    # 1) No Windows, obtém nomes reais exatos dos dispositivos DirectShow (índices 0..5)
    dshow_names = get_dshow_camera_names(max_index=max_index)
    if dshow_names:
        for idx in sorted(dshow_names.keys()):
            if idx >= max_index:
                continue
            name = dshow_names[idx]
            if is_infrared_camera_name(name):
                logger.info("Ignorando dispositivo infravermelho DirectShow [%d]: %s", idx, name)
                continue
            cams.append((idx, f"{name} (Índice {idx})"))
        if cams:
            return cams

    # 2) Fallback OpenCV (quando sem nomes DirectShow ou fora do Windows)
    try:
        import cv2  # type: ignore

        win = _is_windows()
        for idx in range(max_index):
            if CAMERA_REGISTRY.is_device_open(idx):
                cams.append((idx, f"Webcam {idx}"))
                continue

            cap = cv2.VideoCapture(idx, cv2.CAP_DSHOW) if win else cv2.VideoCapture(idx)
            try:
                if cap is not None and cap.isOpened():
                    cams.append((idx, f"Webcam {idx}"))
            finally:
                if cap is not None:
                    cap.release()
    except Exception as exc:
        logger.debug("Erro ao enumerar webcams: %s", exc)

    if not cams:
        cams.append((0, "Webcam 0 (Padrão)"))
    return cams


# =============================================================================
# Captura Resiliente com Pausa de Sessão Windows (Webcam / Tela Cheia / Janela)
# =============================================================================

class LocalVideoCapturer:
    """
    Controlador de captura de vídeo para VozInCore (câmera local) e VozInPonto
    (webcam compartilhada via ``CAMERA_REGISTRY``, tela cheia ``mss`` ou janela específica).

    - Garante estritamente UMA única instância ``cv2.VideoCapture`` por dispositivo via
      ``CAMERA_REGISTRY`` (Warm Stream e Self-Preview recebem o mesmo quadro sem conflito).
    - Suporta ``pause_for_session_lock()`` e ``resume_from_session_unlock()`` acionados por
      ``WM_WTSSESSION_CHANGE`` para liberar o dispositivo USB ao bloquear a sessão do Windows.
    """

    def __init__(
        self,
        source_type: str = "webcam",     # "webcam" | "screen" | "window"
        camera_index: int = 0,
        window_hwnd: int = 0,
        width: int = DEFAULT_CAPTURE_WIDTH,
        height: int = DEFAULT_CAPTURE_HEIGHT,
        fps: int = 25,
        on_frame: Optional[Callable[[Any], None]] = None,
    ) -> None:
        self.source_type = source_type
        self.camera_index = int(camera_index)
        self.window_hwnd = int(window_hwnd)
        self.width = int(width) if width > 0 else DEFAULT_CAPTURE_WIDTH
        self.height = int(height) if height > 0 else DEFAULT_CAPTURE_HEIGHT
        self.fps = max(5, int(fps))
        self.on_frame = on_frame

        self._running = False
        self._paused_lock = False
        self._lock = threading.RLock()
        self._latest_frame = None
        self._cam_sub_id: Optional[int] = None
        self._cam_sub_index: Optional[int] = None
        self._screen_thread: Optional[threading.Thread] = None

    def _attach_webcam_locked(self) -> None:
        self._detach_webcam_locked()
        if self._paused_lock or not self._running or self.source_type != "webcam":
            return
        idx = self.camera_index
        self._cam_sub_index = idx
        self._cam_sub_id = CAMERA_REGISTRY.subscribe(
            idx,
            self._handle_shared_frame,
            width=self.width,
            height=self.height,
            fps=self.fps,
        )

    def _detach_webcam_locked(self) -> None:
        if self._cam_sub_id is not None and self._cam_sub_index is not None:
            sub_id = self._cam_sub_id
            sub_idx = self._cam_sub_index
            self._cam_sub_id = None
            self._cam_sub_index = None
            CAMERA_REGISTRY.unsubscribe(sub_idx, sub_id)

    def _handle_shared_frame(self, frame) -> None:
        with self._lock:
            if not self._running or self._paused_lock or self.source_type != "webcam":
                return
            self._latest_frame = frame
            cb = self.on_frame
        if cb:
            try:
                cb(frame)
            except Exception as exc:
                logger.debug("Erro no callback LocalVideoCapturer: %s", exc)

    def set_source(self, source_type: str, camera_index: int = 0, window_hwnd: int = 0) -> None:
        with self._lock:
            self.source_type = source_type
            self.camera_index = int(camera_index)
            self.window_hwnd = int(window_hwnd)
            if self._running:
                if self.source_type == "webcam":
                    self._attach_webcam_locked()
                else:
                    self._detach_webcam_locked()
                    self._ensure_screen_thread_locked()

    def pause_for_session_lock(self) -> None:
        """Libera a webcam USB imediatamente ao detectar WTS_SESSION_LOCK."""
        with self._lock:
            self._paused_lock = True
            self._detach_webcam_locked()
        logger.info("Captura de vídeo pausada e dispositivo USB liberado (WTS_SESSION_LOCK).")

    def resume_from_session_unlock(self) -> None:
        """Retoma a captura automaticamente ao detectar WTS_SESSION_UNLOCK."""
        with self._lock:
            self._paused_lock = False
            if self._running and self.source_type == "webcam":
                self._attach_webcam_locked()
        logger.info("Captura de vídeo retomada (WTS_SESSION_UNLOCK).")

    def get_latest_frame(self):
        with self._lock:
            return self._latest_frame

    def get_diagnostic_message(self) -> str:
        with self._lock:
            if self.source_type == "webcam":
                return CAMERA_REGISTRY.get_diagnostic_message(self.camera_index)
            return ""

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            if self.source_type == "webcam":
                self._attach_webcam_locked()
            else:
                self._ensure_screen_thread_locked()

    def stop(self) -> None:
        with self._lock:
            self._running = False
            self._detach_webcam_locked()

    def _ensure_screen_thread_locked(self) -> None:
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
                    cb = self.on_frame

                if not running or src_type == "webcam":
                    break

                if paused:
                    time.sleep(0.25)
                    continue

                frame = None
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
                    frame = cv2.cvtColor(shot, cv2.COLOR_BGRA2RGB)
                    frame = np.ascontiguousarray(
                        cv2.resize(frame, (self.width, self.height), interpolation=cv2.INTER_LINEAR)
                    )
                except Exception as exc:
                    logger.debug("Erro na captura mss (%s): %s", src_type, exc)
                    frame = make_placeholder_frame(self.width, self.height, "CAPTURA DE TELA INDISPONIVEL")

                if frame is not None:
                    with self._lock:
                        self._latest_frame = frame
                    if cb:
                        try:
                            cb(frame)
                        except Exception as exc:
                            logger.debug("Erro no callback de captura de tela: %s", exc)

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
