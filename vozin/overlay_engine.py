"""
vozin.overlay_engine — Motor de Composição Broadcast em Camadas (CG Studio & Overlay Engine).

Gerencia e renderiza em tempo real as 5 camadas gráficas sobre o vídeo de Programa (16:9,
coordenadas virtuais normalizadas em 1920x1080):
1. ``cg1``       — CG 1 (Identificação do Julgador / Orador)
2. ``cg2``       — CG 2 (Pauta Geral / Processo SGS TCE-PE)
3. ``selo``      — Selo / Logo Institucional PNG (estático ou sequência animada)
4. ``relogio``   — Relógio (Hora Certa, atualizado em 1 Hz)
5. ``cronometro``— Cronômetro de Sessão/Fala (HH:MM:SS, oculto por padrão, aparece ao iniciar,
                   desaparece ao zerar, fica VERMELHO e continua contando ao ultrapassar limite)

Inclui máquina de estados de animações de entrada/saída (Corte Seco, Fade, Slide L->R,
Slide B->C, Wipe), atraso de texto (``text_delay_ms``), margens internas de segurança
(``margin_top/bottom/left/right``) e tipografia rica com formatação mista via ``QTextDocument``.
"""

from __future__ import annotations

import copy
import logging
import os
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from vozin.portable import get_asset_path

logger = logging.getLogger("vozin.overlay_engine")

VIRTUAL_W = 1920
VIRTUAL_H = 1080

LAYER_ORDER = ["cg2", "cg1", "selo", "relogio", "cronometro"]

LAYER_DISPLAY_NAMES = {
    "cg1": "CG 1 (Julgador)",
    "cg2": "CG 2 (Pauta Geral)",
    "selo": "Selo / Logo PNG",
    "relogio": "Relógio (Hora Certa)",
    "cronometro": "Cronômetro",
}

ANIM_TYPES = [
    ("none", "Nenhuma / Corte Seco"),
    ("fade", "Fade In/Out"),
    ("slide_left", "Slide Esquerda → Direita"),
    ("slide_up", "Slide Baixo → Cima"),
    ("wipe", "Wipe"),
]


@dataclass
class OverlayLayerConfig:
    """Configuração completa e serializável de uma camada gráfica no CG Studio."""

    key: str
    visible: bool = False
    mode: str = "AUTO"              # "AUTO" | "MANUAL"
    auto_duration_sec: int = 8      # Auto-ocultação em segundos quando em modo AUTO
    pinned: bool = False            # Fixar na tela (ignora auto-ocultação)

    # Posicionamento & Limites (Bounding Box em coordenadas virtuais 1920x1080)
    x: int = 80
    y: int = 820
    width: int = 860
    height: int = 120

    # Margens internas do texto (para nunca vazar de artes PNG importadas)
    margin_top: int = 14
    margin_bottom: int = 14
    margin_left: int = 28           # Início
    margin_right: int = 24          # Fim

    # Animações de Entrada e Saída
    anim_type: str = "slide_left"   # none | fade | slide_left | slide_up | wipe
    anim_duration_ms: int = 420
    text_delay_ms: int = 140

    # Tipografia Rica
    font_family: str = "Segoe UI"
    font_size: int = 34
    font_color: str = "#FFFFFF"
    bold: bool = False
    italic: bool = False
    strikethrough: bool = False
    align_h: str = "left"           # left | center | right
    align_v: str = "middle"         # top | middle | bottom

    # Fundo e Mídia
    bg_mode: str = "image"          # solid | none | image
    bg_color: str = "#0F172A"
    bg_opacity: int = 220           # 0..255
    image_path: str = ""            # PNG único, GIF/APNG ou pasta de sequência PNG
    sequence_fps: int = 25

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, key: str, data: Dict[str, Any]) -> "OverlayLayerConfig":
        base = cls(key=key)
        valid_fields = set(asdict(base).keys())
        filtered = {k: v for k, v in data.items() if k in valid_fields}
        filtered["key"] = key
        return cls(**filtered)


def default_scene_layers() -> Dict[str, Dict[str, Any]]:
    """Retorna o layout padrão de 5 camadas broadcast em 1920x1080."""
    return {
        "cg1": OverlayLayerConfig(
            key="cg1",
            visible=False,
            mode="AUTO",
            auto_duration_sec=8,
            pinned=False,
            x=80,
            y=770,
            width=920,
            height=128,
            margin_top=16,
            margin_bottom=14,
            margin_left=32,
            margin_right=24,
            anim_type="slide_left",
            anim_duration_ms=420,
            text_delay_ms=140,
            font_family="Segoe UI",
            font_size=34,
            font_color="#FFFFFF",
            align_h="left",
            align_v="middle",
            bg_mode="image",
            bg_color="#0F172A",
            bg_opacity=230,
            image_path="assets/cg1_bar.png",
        ).to_dict(),
        "cg2": OverlayLayerConfig(
            key="cg2",
            visible=False,
            mode="MANUAL",
            auto_duration_sec=15,
            pinned=False,
            x=120,
            y=924,
            width=1680,
            height=116,
            margin_top=14,
            margin_bottom=14,
            margin_left=32,
            margin_right=24,
            anim_type="slide_up",
            anim_duration_ms=450,
            text_delay_ms=150,
            font_family="Segoe UI",
            font_size=28,
            font_color="#F8FAFC",
            align_h="left",
            align_v="middle",
            bg_mode="image",
            bg_color="#111827",
            bg_opacity=230,
            image_path="assets/cg2_bar.png",
        ).to_dict(),
        "selo": OverlayLayerConfig(
            key="selo",
            visible=True,
            mode="MANUAL",
            auto_duration_sec=0,
            pinned=True,
            x=44,
            y=36,
            width=320,
            height=100,
            margin_top=0,
            margin_bottom=0,
            margin_left=0,
            margin_right=0,
            anim_type="fade",
            anim_duration_ms=350,
            text_delay_ms=0,
            bg_mode="image",
            bg_color="#000000",
            bg_opacity=0,
            image_path="assets/selo_tcepe.png",
        ).to_dict(),
        "relogio": OverlayLayerConfig(
            key="relogio",
            visible=True,
            mode="MANUAL",
            auto_duration_sec=0,
            pinned=True,
            x=1660,
            y=38,
            width=216,
            height=64,
            margin_top=8,
            margin_bottom=8,
            margin_left=12,
            margin_right=12,
            anim_type="fade",
            anim_duration_ms=300,
            text_delay_ms=0,
            font_family="Consolas",
            font_size=34,
            font_color="#F8FAFC",
            bold=True,
            align_h="center",
            align_v="middle",
            bg_mode="solid",
            bg_color="#0D1321",
            bg_opacity=210,
            image_path="",
        ).to_dict(),
        "cronometro": OverlayLayerConfig(
            key="cronometro",
            visible=False,  # Oculto por padrão -> aparece ao iniciar -> desaparece ao zerar
            mode="MANUAL",
            auto_duration_sec=0,
            pinned=False,
            x=1620,
            y=114,
            width=256,
            height=72,
            margin_top=8,
            margin_bottom=8,
            margin_left=12,
            margin_right=12,
            anim_type="fade",
            anim_duration_ms=280,
            text_delay_ms=0,
            font_family="Consolas",
            font_size=38,
            font_color="#FFFFFF",
            bold=True,
            align_h="center",
            align_v="middle",
            bg_mode="solid",
            bg_color="#111827",
            bg_opacity=225,
            image_path="",
        ).to_dict(),
    }


def ease_out_cubic(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return 1.0 - (1.0 - t) ** 3


@dataclass
class LayerAnimRuntime:
    """Estado runtime de animação e temporização de auto-ocultação de uma camada."""

    phase: str = "HIDDEN"       # HIDDEN | ENTERING | VISIBLE | EXITING
    phase_start_ts: float = 0.0
    shown_at_ts: float = 0.0
    bg_progress: float = 0.0    # 0.0 .. 1.0
    text_progress: float = 0.0  # 0.0 .. 1.0


class SessionTimerController:
    """
    Cronômetro de Sessão/Fala (``HH:MM:SS``).

    Regras obrigatórias:
    - Oculto por padrão.
    - Aparece automaticamente ao clicar em Iniciar.
    - Desaparece automaticamente ao clicar em Zerar.
    - Ao ultrapassar o tempo limite, muda a cor para vermelho (``overtime=True``) e continua contando.
    """

    def __init__(self, limit_seconds: int = 300) -> None:
        self.limit_seconds: int = max(0, int(limit_seconds))
        self.running: bool = False
        self.visible: bool = False
        self._accumulated: float = 0.0
        self._start_ts: float = 0.0

    def set_limit(self, minutes: int, seconds: int) -> None:
        self.limit_seconds = max(0, int(minutes) * 60 + int(seconds))

    def start(self, now: Optional[float] = None) -> None:
        ts = now if now is not None else time.monotonic()
        if not self.running:
            self._start_ts = ts
            self.running = True
        self.visible = True

    def pause(self, now: Optional[float] = None) -> None:
        ts = now if now is not None else time.monotonic()
        if self.running:
            self._accumulated += max(0.0, ts - self._start_ts)
            self.running = False

    def reset(self) -> None:
        self.running = False
        self._accumulated = 0.0
        self._start_ts = 0.0
        self.visible = False

    def elapsed_seconds(self, now: Optional[float] = None) -> float:
        ts = now if now is not None else time.monotonic()
        if self.running:
            return self._accumulated + max(0.0, ts - self._start_ts)
        return self._accumulated

    def is_overtime(self, now: Optional[float] = None) -> bool:
        return self.limit_seconds > 0 and self.elapsed_seconds(now) > self.limit_seconds

    def formatted_text(self, now: Optional[float] = None) -> str:
        total = int(self.elapsed_seconds(now))
        h = total // 3600
        m = (total % 3600) // 60
        s = total % 60
        return f"{h:02d}:{m:02d}:{s:02d}"

    def export_state(self) -> Dict[str, Any]:
        return {
            "limit_seconds": self.limit_seconds,
            "running": self.running,
            "visible": self.visible,
            "elapsed": self.elapsed_seconds(),
        }

    def apply_state(self, state: Dict[str, Any]) -> None:
        self.limit_seconds = int(state.get("limit_seconds", self.limit_seconds))
        self.visible = bool(state.get("visible", False))
        self._accumulated = float(state.get("elapsed", 0.0))
        self.running = bool(state.get("running", False))
        self._start_ts = time.monotonic()


class OverlayStateEngine:
    """
    Controlador lógico puro (independente de Qt) do CG Studio:
    gerencia cenas, textos dinâmicos, animações, auto-ocultação, relógio 1Hz e cronômetro.
    """

    def __init__(self, initial_layers: Optional[Dict[str, Dict[str, Any]]] = None) -> None:
        src = initial_layers or default_scene_layers()
        self.layers: Dict[str, OverlayLayerConfig] = {}
        self.runtime: Dict[str, LayerAnimRuntime] = {}
        for key in LAYER_ORDER:
            cfg = OverlayLayerConfig.from_dict(key, src.get(key, default_scene_layers()[key]))
            self.layers[key] = cfg
            rt = LayerAnimRuntime()
            if cfg.visible:
                rt.phase = "VISIBLE"
                rt.bg_progress = 1.0
                rt.text_progress = 1.0
                rt.shown_at_ts = time.monotonic()
            self.runtime[key] = rt

        self.cg1_text: str = ""
        self.cg2_text: str = ""
        self.clock_text: str = datetime.now().strftime("%H:%M:%S")
        self._last_clock_sec: int = -1
        self.timer = SessionTimerController(limit_seconds=300)

    def load_scene_layers(self, layers_dict: Dict[str, Dict[str, Any]]) -> None:
        defaults = default_scene_layers()
        for key in LAYER_ORDER:
            cfg = OverlayLayerConfig.from_dict(key, layers_dict.get(key, defaults[key]))
            self.layers[key] = cfg
            if key == "cronometro":
                cfg.visible = self.timer.visible
            self.set_layer_visible(key, cfg.visible, immediate=True)

    def export_scene_layers(self) -> Dict[str, Dict[str, Any]]:
        return {k: copy.deepcopy(self.layers[k].to_dict()) for k in LAYER_ORDER}

    def set_layer_visible(self, key: str, visible: bool, immediate: bool = False, now: Optional[float] = None) -> None:
        ts = now if now is not None else time.monotonic()
        cfg = self.layers.get(key)
        rt = self.runtime.get(key)
        if not cfg or not rt:
            return
        cfg.visible = bool(visible)

        if immediate or cfg.anim_type == "none" or cfg.anim_duration_ms <= 0:
            if visible:
                rt.phase = "VISIBLE"
                rt.bg_progress = 1.0
                rt.text_progress = 1.0
                rt.shown_at_ts = ts
            else:
                rt.phase = "HIDDEN"
                rt.bg_progress = 0.0
                rt.text_progress = 0.0
            return

        if visible:
            if rt.phase in ("HIDDEN", "EXITING"):
                rt.phase = "ENTERING"
                rt.phase_start_ts = ts
                rt.shown_at_ts = ts
            else:
                rt.shown_at_ts = ts
        else:
            if rt.phase in ("VISIBLE", "ENTERING"):
                rt.phase = "EXITING"
                rt.phase_start_ts = ts

    def trigger_cg1_for_speaker(self, text: str, now: Optional[float] = None) -> None:
        """Atualiza o texto do CG 1 e aciona entrada automática se estiver em modo AUTO."""
        ts = now if now is not None else time.monotonic()
        self.cg1_text = text
        cfg = self.layers["cg1"]
        if cfg.mode == "AUTO":
            if text.strip():
                self.set_layer_visible("cg1", True, now=ts)
            elif not cfg.pinned:
                self.set_layer_visible("cg1", False, now=ts)

    def publish_cg2_text(self, text: str, now: Optional[float] = None) -> None:
        """Publica texto ao vivo no CG 2 (apenas quando clicado [Enviar Texto] ou via SGS)."""
        ts = now if now is not None else time.monotonic()
        self.cg2_text = text
        cfg = self.layers["cg2"]
        if cfg.mode == "AUTO" and text.strip():
            self.set_layer_visible("cg2", True, now=ts)

    def get_layer_text(self, key: str, now: Optional[float] = None) -> str:
        if key == "cg1":
            return self.cg1_text
        if key == "cg2":
            return self.cg2_text
        if key == "relogio":
            return self.clock_text
        if key == "cronometro":
            return self.timer.formatted_text(now)
        return ""

    def step(self, now: Optional[float] = None) -> None:
        """Avança relógio (1 Hz), sincronização de cronômetro, animações e auto-ocultação."""
        ts = now if now is not None else time.monotonic()

        # Atualização do Relógio em 1 Hz
        sec_int = int(time.time())
        if sec_int != self._last_clock_sec:
            self._last_clock_sec = sec_int
            self.clock_text = datetime.now().strftime("%H:%M:%S")

        # Sincroniza visibilidade do Cronômetro com seu controlador
        cron_cfg = self.layers["cronometro"]
        if cron_cfg.visible != self.timer.visible:
            self.set_layer_visible("cronometro", self.timer.visible, now=ts)

        for key in LAYER_ORDER:
            cfg = self.layers[key]
            rt = self.runtime[key]
            dur_s = max(0.001, cfg.anim_duration_ms / 1000.0)
            delay_s = max(0.0, cfg.text_delay_ms / 1000.0)

            if rt.phase == "ENTERING":
                elapsed = max(0.0, ts - rt.phase_start_ts)
                rt.bg_progress = ease_out_cubic(elapsed / dur_s)
                text_elapsed = max(0.0, elapsed - delay_s)
                rt.text_progress = ease_out_cubic(text_elapsed / dur_s)
                if elapsed >= (dur_s + delay_s):
                    rt.phase = "VISIBLE"
                    rt.bg_progress = 1.0
                    rt.text_progress = 1.0

            elif rt.phase == "VISIBLE":
                rt.bg_progress = 1.0
                rt.text_progress = 1.0
                # Auto-ocultação no modo AUTO quando não fixado na tela
                if (
                    cfg.mode == "AUTO"
                    and not cfg.pinned
                    and cfg.auto_duration_sec > 0
                    and (ts - rt.shown_at_ts) >= cfg.auto_duration_sec
                ):
                    self.set_layer_visible(key, False, now=ts)

            elif rt.phase == "EXITING":
                elapsed = max(0.0, ts - rt.phase_start_ts)
                p = 1.0 - ease_out_cubic(elapsed / dur_s)
                rt.bg_progress = p
                rt.text_progress = p
                if elapsed >= dur_s:
                    rt.phase = "HIDDEN"
                    rt.bg_progress = 0.0
                    rt.text_progress = 0.0
            else:
                rt.bg_progress = 0.0
                rt.text_progress = 0.0

    def hit_test(self, vx: float, vy: float) -> Optional[str]:
        """Retorna a chave da camada mais ao topo contendo o ponto virtual ``(vx, vy)``."""
        for key in reversed(LAYER_ORDER):
            cfg = self.layers[key]
            rt = self.runtime[key]
            # Permite selecionar camadas visíveis (ou em animação)
            if rt.phase == "HIDDEN" and not cfg.visible:
                continue
            if cfg.x <= vx <= (cfg.x + cfg.width) and cfg.y <= vy <= (cfg.y + cfg.height):
                return key
        return None


# =============================================================================
# Compositor Gráfico Qt6 (QPainter + QTextDocument + Sequência PNG Animada)
# =============================================================================

class _MediaAssetCache:
    """Cache inteligente de imagens PNG únicas e sequências PNG/GIF animadas."""

    def __init__(self) -> None:
        self._single_cache: Dict[str, Any] = {}
        self._seq_cache: Dict[str, List[Any]] = {}

    def invalidate(self) -> None:
        self._single_cache.clear()
        self._seq_cache.clear()

    def get_frame(self, path_str: str, fps: int = 25, now: Optional[float] = None):
        from PySide6.QtGui import QImage, QImageReader

        if not path_str:
            return None

        resolved = get_asset_path(path_str)
        key = str(resolved)
        ts = now if now is not None else time.monotonic()

        # Caso 1: Diretório contendo sequência de PNGs animados
        if resolved.is_dir():
            frames = self._seq_cache.get(key)
            if frames is None:
                frames = []
                for p in sorted(resolved.iterdir()):
                    if p.suffix.lower() in (".png", ".webp"):
                        img = QImage(str(p))
                        if not img.isNull():
                            frames.append(img)
                self._seq_cache[key] = frames
            if not frames:
                return None
            idx = int(ts * max(1, fps)) % len(frames)
            return frames[idx]

        # Caso 2: Arquivo de imagem (PNG estático ou GIF/APNG/WebP animado)
        if not resolved.exists():
            return None

        if key in self._seq_cache:
            frames = self._seq_cache[key]
            if not frames:
                return None
            idx = int(ts * max(1, fps)) % len(frames)
            return frames[idx]

        if key in self._single_cache:
            return self._single_cache[key]

        reader = QImageReader(key)
        if reader.supportsAnimation() and reader.imageCount() > 1:
            frames = []
            while True:
                img = reader.read()
                if img.isNull():
                    break
                frames.append(img)
                if len(frames) >= 300:
                    break
            self._seq_cache[key] = frames
            return frames[0] if frames else None

        img = QImage(key)
        if img.isNull():
            return None
        self._single_cache[key] = img
        return img


class QtOverlayCompositor:
    """Renderiza todas as camadas da ``OverlayStateEngine`` em um ``QPainter`` com antialiasing broadcast."""

    def __init__(self, engine: OverlayStateEngine) -> None:
        self.engine = engine
        self.media_cache = _MediaAssetCache()

    def render_on_painter(
        self,
        painter,
        target_rect,
        selected_layer: Optional[str] = None,
        draw_guides: bool = False,
        now: Optional[float] = None,
    ) -> None:
        """
        Desenha todas as camadas ativas mapeando coordenadas virtuais 1920x1080 para ``target_rect``.
        Se ``draw_guides=True`` (no Monitor do Editor), desenha moldura de seleção e margens internas.
        """
        from PySide6.QtCore import QRectF, Qt
        from PySide6.QtGui import QColor, QFont, QPainter, QPen, QTextDocument, QTextOption

        ts = now if now is not None else time.monotonic()
        self.engine.step(ts)

        sx = target_rect.width() / float(VIRTUAL_W)
        sy = target_rect.height() / float(VIRTUAL_H)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        painter.translate(target_rect.x(), target_rect.y())
        painter.scale(sx, sy)

        for key in LAYER_ORDER:
            cfg = self.engine.layers[key]
            rt = self.engine.runtime[key]
            if rt.phase == "HIDDEN" and rt.bg_progress <= 0.001:
                if draw_guides and selected_layer == key:
                    self._draw_selection_box(painter, cfg, inactive=True)
                continue

            painter.save()
            base_rect = QRectF(cfg.x, cfg.y, max(10, cfg.width), max(10, cfg.height))

            # Aplica transformação da animação escolhida
            anim = cfg.anim_type
            p_bg = rt.bg_progress
            p_txt = rt.text_progress

            if anim == "fade":
                painter.setOpacity(p_bg)
            elif anim == "slide_left":
                dx = -(cfg.x + cfg.width) * (1.0 - p_bg)
                painter.translate(dx, 0.0)
                painter.setOpacity(min(1.0, p_bg * 1.4))
            elif anim == "slide_up":
                dy = (VIRTUAL_H - cfg.y + 40) * (1.0 - p_bg)
                painter.translate(0.0, dy)
                painter.setOpacity(min(1.0, p_bg * 1.4))
            elif anim == "wipe":
                clip_w = base_rect.width() * p_bg
                painter.setClipRect(QRectF(base_rect.x(), base_rect.y(), clip_w, base_rect.height()))

            # 1) Desenho de Fundo / Mídia PNG / Sequência Animada
            if cfg.bg_mode == "solid":
                c = QColor(cfg.bg_color)
                c.setAlpha(max(0, min(255, int(cfg.bg_opacity))))
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(c)
                painter.drawRoundedRect(base_rect, 12.0, 12.0)
            elif cfg.bg_mode == "image" and cfg.image_path:
                img = self.media_cache.get_frame(cfg.image_path, cfg.sequence_fps, now=ts)
                if img is not None:
                    painter.drawImage(base_rect, img)
                elif key != "selo":
                    # Fallback elegante caso PNG customizado ainda não exista
                    c = QColor(cfg.bg_color)
                    c.setAlpha(max(0, min(255, int(cfg.bg_opacity))))
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(c)
                    painter.drawRoundedRect(base_rect, 12.0, 12.0)

            # 2) Desenho de Texto Rico com Clipping Estrito nas Margens Internas
            text_val = self.engine.get_layer_text(key, now=ts)
            if key != "selo" and text_val and p_txt > 0.01:
                inner_x = cfg.x + max(0, cfg.margin_left)
                inner_y = cfg.y + max(0, cfg.margin_top)
                inner_w = max(10, cfg.width - max(0, cfg.margin_left) - max(0, cfg.margin_right))
                inner_h = max(10, cfg.height - max(0, cfg.margin_top) - max(0, cfg.margin_bottom))
                inner_rect = QRectF(inner_x, inner_y, inner_w, inner_h)

                painter.save()
                # Se anim != none, aplica opacidade/atraso independente do texto
                if anim != "none":
                    painter.setOpacity(painter.opacity() * p_txt)
                painter.setClipRect(inner_rect)

                # Cor da fonte (Cronômetro muda automaticamente para VERMELHO ao exceder limite!)
                font_color = cfg.font_color
                if key == "cronometro" and self.engine.timer.is_overtime(ts):
                    font_color = "#FF3B30"

                doc = QTextDocument()
                doc.setDocumentMargin(0)
                doc.setTextWidth(inner_w)

                font = QFont(cfg.font_family)
                font.setPixelSize(max(10, int(cfg.font_size)))
                font.setBold(cfg.bold)
                font.setItalic(cfg.italic)
                font.setStrikeOut(cfg.strikethrough)
                doc.setDefaultFont(font)

                opt = QTextOption()
                if cfg.align_h == "center":
                    opt.setAlignment(Qt.AlignmentFlag.AlignHCenter)
                elif cfg.align_h == "right":
                    opt.setAlignment(Qt.AlignmentFlag.AlignRight)
                else:
                    opt.setAlignment(Qt.AlignmentFlag.AlignLeft)
                opt.setWrapMode(QTextOption.WrapMode.WordWrap)
                doc.setDefaultTextOption(opt)

                # Preserva quebras de linha e permite formatação rica mista (<b>, <i>, <s>, <span>)
                html_body = text_val.replace("\n", "<br>")
                doc.setHtml(
                    f"<div style='color:{font_color}; line-height:115%;'>{html_body}</div>"
                )

                doc_h = doc.size().height()
                if cfg.align_v == "top":
                    ty = inner_y
                elif cfg.align_v == "bottom":
                    ty = inner_y + max(0.0, inner_h - doc_h)
                else:
                    ty = inner_y + max(0.0, (inner_h - doc_h) / 2.0)

                painter.translate(inner_x, ty)
                doc.drawContents(painter, QRectF(0, 0, inner_w, inner_h + 20))
                painter.restore()

            painter.restore()

            # Moldura interativa no Editor Visual de CG (apenas na prévia do Core, nunca na saída)
            if draw_guides and selected_layer == key:
                self._draw_selection_box(painter, cfg, inactive=False)

        painter.restore()

    @staticmethod
    def _draw_selection_box(painter, cfg: OverlayLayerConfig, inactive: bool = False) -> None:
        from PySide6.QtCore import QRectF, Qt
        from PySide6.QtGui import QColor, QFont, QPen

        painter.save()
        rect = QRectF(cfg.x, cfg.y, max(10, cfg.width), max(10, cfg.height))
        pen_color = QColor("#F4A261") if inactive else QColor("#00D4FF")
        pen = QPen(pen_color, 3, Qt.PenStyle.DashLine)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(rect)

        # Caixa de margem interna do texto (guia verde pontilhada)
        if cfg.key != "selo":
            inner = QRectF(
                cfg.x + cfg.margin_left,
                cfg.y + cfg.margin_top,
                max(4, cfg.width - cfg.margin_left - cfg.margin_right),
                max(4, cfg.height - cfg.margin_top - cfg.margin_bottom),
            )
            painter.setPen(QPen(QColor(46, 204, 113, 180), 2, Qt.PenStyle.DotLine))
            painter.drawRect(inner)

        # Etiqueta de coordenadas (X, Y)
        tag = f"{LAYER_DISPLAY_NAMES.get(cfg.key, cfg.key)} ({cfg.x}, {cfg.y})"
        font = QFont("Segoe UI", 18, QFont.Weight.Bold)
        painter.setFont(font)
        label_rect = QRectF(cfg.x, max(4, cfg.y - 34), 460, 30)
        painter.fillRect(label_rect, QColor(12, 18, 30, 210))
        painter.setPen(pen_color)
        painter.drawText(label_rect.adjusted(8, 0, -4, 0), Qt.AlignmentFlag.AlignVCenter, tag)
        painter.restore()
