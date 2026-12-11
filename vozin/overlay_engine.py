"""
vozin.overlay_engine — Motor de Composição Broadcast em Camadas (CG Studio & Overlay Engine).

Gerencia e renderiza em tempo real as 8 camadas gráficas sobre o vídeo de Programa (16:9,
coordenadas virtuais normalizadas em 1920x1080):
1. ``cg1``        — CG 1 (Identificação do Julgador / Orador)
2. ``cg2``        — CG 2 (Pauta Geral / Processo SGS TCE-PE)
3. ``colegiado``  — GC de Órgão Colegiado (perfis independentes: 1ª Câmara, 2ª Câmara, Pleno)
4. ``selo``       — Selo / Logo Institucional PNG (estático ou sequência animada)
5. ``png_slot_1`` — Camada PNG Sobreposta 1 (canal alfa, QR Code / aviso / selo, X/Y + Escala %)
6. ``png_slot_2`` — Camada PNG Sobreposta 2 (canal alfa, QR Code / aviso / selo, X/Y + Escala %)
7. ``relogio``    — Relógio (Hora Certa, atualizado em 1 Hz)
8. ``cronometro`` — Cronômetro de Sessão/Fala (HH:MM:SS, oculto por padrão, aparece ao iniciar,
                    desaparece ao zerar, fica VERMELHO e continua contando ao ultrapassar limite)
"""

from __future__ import annotations

import copy
import logging
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional

from vozin.portable import get_asset_path

logger = logging.getLogger("vozin.overlay_engine")

VIRTUAL_W = 1920
VIRTUAL_H = 1080

LAYER_ORDER = [
    "cg2",
    "cg1",
    "colegiado",
    "selo",
    "png_slot_1",
    "png_slot_2",
    "relogio",
    "cronometro",
]

IMAGE_ONLY_LAYERS = {"selo", "png_slot_1", "png_slot_2"}
PNG_SLOT_KEYS = ("png_slot_1", "png_slot_2")
COLEGIADO_OPTIONS = ("1ª Câmara", "2ª Câmara", "Pleno")

LAYER_DISPLAY_NAMES = {
    "cg1": "CG 1 (Julgador)",
    "cg2": "CG 2 (Pauta Geral)",
    "colegiado": "GC Colegiado",
    "selo": "Selo / Logo PNG",
    "png_slot_1": "PNG Sobreposto 1",
    "png_slot_2": "PNG Sobreposto 2",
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
    scale_percent: int = 100        # Escala (%) usada principalmente nos slots PNG 1 e 2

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
    bg_opacity: int = 220           # 0..255 (também controla opacidade geral nos slots PNG)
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


def default_colegiado_profiles() -> Dict[str, Dict[str, Any]]:
    """Perfis padrão personalizáveis do GC Órgão Colegiado (1ª Câmara, 2ª Câmara e Pleno)."""
    return {
        "1ª Câmara": {
            "text": "<b>1ª CÂMARA</b> • SESSÃO ORDINÁRIA",
            "font_family": "Segoe UI",
            "font_size": 30,
            "font_color": "#FFFFFF",
            "bold": True,
            "italic": False,
            "bg_mode": "solid",
            "bg_color": "#0C4A6E",
            "bg_opacity": 230,
            "image_path": "",
            "x": 390,
            "y": 46,
            "width": 560,
            "height": 68,
        },
        "2ª Câmara": {
            "text": "<b>2ª CÂMARA</b> • SESSÃO ORDINÁRIA",
            "font_family": "Segoe UI",
            "font_size": 30,
            "font_color": "#FFFFFF",
            "bold": True,
            "italic": False,
            "bg_mode": "solid",
            "bg_color": "#1E3A5F",
            "bg_opacity": 230,
            "image_path": "",
            "x": 390,
            "y": 46,
            "width": 560,
            "height": 68,
        },
        "Pleno": {
            "text": "<b>TRIBUNAL PLENO</b> • TCE-PE",
            "font_family": "Segoe UI",
            "font_size": 30,
            "font_color": "#F8FAFC",
            "bold": True,
            "italic": False,
            "bg_mode": "solid",
            "bg_color": "#0F172A",
            "bg_opacity": 235,
            "image_path": "",
            "x": 390,
            "y": 46,
            "width": 520,
            "height": 68,
        },
    }


def default_colegiado_config() -> Dict[str, Any]:
    return {
        "visible": True,
        "active_option": "Pleno",
        "profiles": default_colegiado_profiles(),
    }


def default_png_slots_config() -> Dict[str, Dict[str, Any]]:
    return {
        "png_slot_1": {
            "visible": False,
            "image_path": "",
            "x": 1580,
            "y": 640,
            "scale_percent": 100,
            "opacity": 255,
        },
        "png_slot_2": {
            "visible": False,
            "image_path": "",
            "x": 1580,
            "y": 360,
            "scale_percent": 100,
            "opacity": 255,
        },
    }


def default_scene_layers() -> Dict[str, Dict[str, Any]]:
    """Retorna o layout padrão de todas as camadas broadcast em 1920x1080."""
    pleno_prof = default_colegiado_profiles()["Pleno"]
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
        "colegiado": OverlayLayerConfig(
            key="colegiado",
            visible=True,
            mode="MANUAL",
            auto_duration_sec=0,
            pinned=True,
            x=pleno_prof["x"],
            y=pleno_prof["y"],
            width=pleno_prof["width"],
            height=pleno_prof["height"],
            margin_top=10,
            margin_bottom=10,
            margin_left=22,
            margin_right=22,
            anim_type="fade",
            anim_duration_ms=300,
            text_delay_ms=0,
            font_family=pleno_prof["font_family"],
            font_size=pleno_prof["font_size"],
            font_color=pleno_prof["font_color"],
            bold=pleno_prof["bold"],
            italic=pleno_prof["italic"],
            align_h="center",
            align_v="middle",
            bg_mode=pleno_prof["bg_mode"],
            bg_color=pleno_prof["bg_color"],
            bg_opacity=pleno_prof["bg_opacity"],
            image_path=pleno_prof["image_path"],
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
            bg_opacity=255,
            image_path="assets/selo_tcepe.png",
        ).to_dict(),
        "png_slot_1": OverlayLayerConfig(
            key="png_slot_1",
            visible=False,
            mode="MANUAL",
            auto_duration_sec=0,
            pinned=True,
            x=1580,
            y=640,
            width=260,
            height=260,
            scale_percent=100,
            margin_top=0,
            margin_bottom=0,
            margin_left=0,
            margin_right=0,
            anim_type="fade",
            anim_duration_ms=260,
            text_delay_ms=0,
            bg_mode="image",
            bg_color="#000000",
            bg_opacity=255,
            image_path="",
        ).to_dict(),
        "png_slot_2": OverlayLayerConfig(
            key="png_slot_2",
            visible=False,
            mode="MANUAL",
            auto_duration_sec=0,
            pinned=True,
            x=1580,
            y=360,
            width=260,
            height=260,
            scale_percent=100,
            margin_top=0,
            margin_bottom=0,
            margin_left=0,
            margin_right=0,
            anim_type="fade",
            anim_duration_ms=260,
            text_delay_ms=0,
            bg_mode="image",
            bg_color="#000000",
            bg_opacity=255,
            image_path="",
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
    gerencia cenas, textos dinâmicos, animações, GC Colegiado (3 perfis), 2 slots PNG
    com canal alfa, relógio 1Hz e cronômetro.
    """

    def __init__(
        self,
        initial_layers: Optional[Dict[str, Dict[str, Any]]] = None,
        colegiado_cfg: Optional[Dict[str, Any]] = None,
        png_slots_cfg: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> None:
        defaults = default_scene_layers()
        src = initial_layers or defaults
        self.layers: Dict[str, OverlayLayerConfig] = {}
        self.runtime: Dict[str, LayerAnimRuntime] = {}
        for key in LAYER_ORDER:
            cfg = OverlayLayerConfig.from_dict(key, src.get(key, defaults[key]))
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

        # Perfis do GC Órgão Colegiado (1ª Câmara, 2ª Câmara, Pleno)
        self.colegiado_profiles: Dict[str, Dict[str, Any]] = default_colegiado_profiles()
        self.colegiado_active_option: str = "Pleno"
        if colegiado_cfg:
            self.load_colegiado_config(colegiado_cfg)
        else:
            self.select_colegiado_option("Pleno", immediate=True)

        # Slots independentes de PNG sobreposto (PNG 1 e PNG 2)
        if png_slots_cfg:
            self.load_png_slots_config(png_slots_cfg)

    def load_scene_layers(self, layers_dict: Dict[str, Dict[str, Any]]) -> None:
        defaults = default_scene_layers()
        # Preserva estado global dos 2 slots PNG e do GC Colegiado (persistidos à parte)
        keep_keys = set(PNG_SLOT_KEYS) | {"colegiado"}
        for key in LAYER_ORDER:
            if key in keep_keys:
                continue
            cfg = OverlayLayerConfig.from_dict(key, layers_dict.get(key, defaults[key]))
            self.layers[key] = cfg
            if key == "cronometro":
                cfg.visible = self.timer.visible
            self.set_layer_visible(key, cfg.visible, immediate=True)

    def export_scene_layers(self) -> Dict[str, Dict[str, Any]]:
        return {k: copy.deepcopy(self.layers[k].to_dict()) for k in LAYER_ORDER}

    # --- GC Órgão Colegiado (1ª Câmara / 2ª Câmara / Pleno) ---

    def load_colegiado_config(self, cfg: Dict[str, Any]) -> None:
        defaults = default_colegiado_profiles()
        incoming_profiles = cfg.get("profiles", {}) if isinstance(cfg, dict) else {}
        for opt in COLEGIADO_OPTIONS:
            merged = copy.deepcopy(defaults[opt])
            if isinstance(incoming_profiles.get(opt), dict):
                merged.update(incoming_profiles[opt])
            self.colegiado_profiles[opt] = merged

        opt = str(cfg.get("active_option", "Pleno"))
        if opt not in COLEGIADO_OPTIONS:
            opt = "Pleno"
        self.select_colegiado_option(opt, immediate=True)
        visible = bool(cfg.get("visible", True))
        self.set_layer_visible("colegiado", visible, immediate=True)

    def export_colegiado_config(self) -> Dict[str, Any]:
        self.sync_active_colegiado_from_layer()
        return {
            "visible": bool(self.layers["colegiado"].visible),
            "active_option": self.colegiado_active_option,
            "profiles": copy.deepcopy(self.colegiado_profiles),
        }

    def select_colegiado_option(self, option_name: str, immediate: bool = False) -> Dict[str, Any]:
        if option_name not in self.colegiado_profiles:
            option_name = "Pleno"
        self.colegiado_active_option = option_name
        prof = self.colegiado_profiles[option_name]
        layer = self.layers["colegiado"]
        layer.font_family = str(prof.get("font_family", "Segoe UI"))
        layer.font_size = int(prof.get("font_size", 30))
        layer.font_color = str(prof.get("font_color", "#FFFFFF"))
        layer.bold = bool(prof.get("bold", True))
        layer.italic = bool(prof.get("italic", False))
        layer.bg_mode = str(prof.get("bg_mode", "solid"))
        layer.bg_color = str(prof.get("bg_color", "#0F172A"))
        layer.bg_opacity = int(prof.get("bg_opacity", 230))
        layer.image_path = str(prof.get("image_path", ""))
        layer.x = int(prof.get("x", 390))
        layer.y = int(prof.get("y", 46))
        layer.width = int(prof.get("width", 540))
        layer.height = int(prof.get("height", 68))
        if immediate and layer.visible:
            self.set_layer_visible("colegiado", True, immediate=True)
        return prof

    def update_active_colegiado_profile(self, **kwargs: Any) -> None:
        prof = self.colegiado_profiles[self.colegiado_active_option]
        prof.update(kwargs)
        self.select_colegiado_option(self.colegiado_active_option)

    def sync_active_colegiado_from_layer(self) -> None:
        """Sincroniza coordenadas/estilos editados ou arrastados no Monitor para o perfil ativo."""
        layer = self.layers["colegiado"]
        prof = self.colegiado_profiles[self.colegiado_active_option]
        prof["x"] = int(layer.x)
        prof["y"] = int(layer.y)
        prof["width"] = int(layer.width)
        prof["height"] = int(layer.height)
        prof["font_family"] = layer.font_family
        prof["font_size"] = int(layer.font_size)
        prof["font_color"] = layer.font_color
        prof["bold"] = bool(layer.bold)
        prof["italic"] = bool(layer.italic)
        prof["bg_mode"] = layer.bg_mode
        prof["bg_color"] = layer.bg_color
        prof["bg_opacity"] = int(layer.bg_opacity)
        prof["image_path"] = layer.image_path

    # --- 2 Slots Independentes de Imagem PNG Sobreposta ---

    def load_png_slots_config(self, cfg: Dict[str, Dict[str, Any]]) -> None:
        defaults = default_png_slots_config()
        for slot_key in PNG_SLOT_KEYS:
            slot = copy.deepcopy(defaults[slot_key])
            if isinstance(cfg.get(slot_key), dict):
                slot.update(cfg[slot_key])
            layer = self.layers[slot_key]
            layer.image_path = str(slot.get("image_path", ""))
            layer.x = int(slot.get("x", layer.x))
            layer.y = int(slot.get("y", layer.y))
            layer.scale_percent = max(10, min(300, int(slot.get("scale_percent", 100))))
            layer.bg_opacity = max(0, min(255, int(slot.get("opacity", 255))))
            layer.bg_mode = "image"
            self.set_layer_visible(slot_key, bool(slot.get("visible", False)), immediate=True)

    def export_png_slots_config(self) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for slot_key in PNG_SLOT_KEYS:
            layer = self.layers[slot_key]
            out[slot_key] = {
                "visible": bool(layer.visible),
                "image_path": layer.image_path,
                "x": int(layer.x),
                "y": int(layer.y),
                "scale_percent": int(layer.scale_percent),
                "opacity": int(layer.bg_opacity),
            }
        return out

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
        if key == "colegiado":
            return str(self.colegiado_profiles[self.colegiado_active_option].get("text", ""))
        if key == "relogio":
            return self.clock_text
        if key == "cronometro":
            return self.timer.formatted_text(now)
        return ""

    def step(self, now: Optional[float] = None) -> None:
        """Avança relógio (1 Hz), sincronização de cronômetro, animações e auto-ocultação."""
        ts = now if now is not None else time.monotonic()

        sec_int = int(time.time())
        if sec_int != self._last_clock_sec:
            self._last_clock_sec = sec_int
            self.clock_text = datetime.now().strftime("%H:%M:%S")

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
            if rt.phase == "HIDDEN" and not cfg.visible:
                continue
            if cfg.x <= vx <= (cfg.x + cfg.width) and cfg.y <= vy <= (cfg.y + cfg.height):
                return key
        return None


# =============================================================================
# Compositor Gráfico Qt6 (QPainter + QTextDocument + PNG Alfa / Sequência Animada)
# =============================================================================

class _MediaAssetCache:
    """Cache inteligente de imagens PNG (com canal alfa) e sequências PNG/GIF animadas."""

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
        from PySide6.QtGui import QColor, QFont, QPainter, QTextDocument, QTextOption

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

            # Slots PNG independentes: escala proporcional (%) preservando canal alfa
            if key in PNG_SLOT_KEYS:
                img = self.media_cache.get_frame(cfg.image_path, cfg.sequence_fps, now=ts) if cfg.image_path else None
                if img is not None and not img.isNull():
                    scale = max(0.1, min(3.0, cfg.scale_percent / 100.0))
                    cfg.width = max(16, int(round(img.width() * scale)))
                    cfg.height = max(16, int(round(img.height() * scale)))
                    base_rect = QRectF(cfg.x, cfg.y, cfg.width, cfg.height)
                    alpha_factor = max(0.0, min(1.0, cfg.bg_opacity / 255.0))
                    painter.setOpacity(rt.bg_progress * alpha_factor)
                    painter.drawImage(base_rect, img)
                elif draw_guides and selected_layer == key:
                    self._draw_selection_box(painter, cfg, inactive=True)
                painter.restore()
                if draw_guides and selected_layer == key and img is not None:
                    self._draw_selection_box(painter, cfg, inactive=False)
                continue

            base_rect = QRectF(cfg.x, cfg.y, max(10, cfg.width), max(10, cfg.height))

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

            # 1) Fundo / Mídia PNG / Sequência Animada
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
                elif key not in IMAGE_ONLY_LAYERS:
                    c = QColor(cfg.bg_color)
                    c.setAlpha(max(0, min(255, int(cfg.bg_opacity))))
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(c)
                    painter.drawRoundedRect(base_rect, 12.0, 12.0)

            # 2) Texto Rico com Clipping Estrito nas Margens Internas
            text_val = self.engine.get_layer_text(key, now=ts)
            if key not in IMAGE_ONLY_LAYERS and text_val and p_txt > 0.01:
                inner_x = cfg.x + max(0, cfg.margin_left)
                inner_y = cfg.y + max(0, cfg.margin_top)
                inner_w = max(10, cfg.width - max(0, cfg.margin_left) - max(0, cfg.margin_right))
                inner_h = max(10, cfg.height - max(0, cfg.margin_top) - max(0, cfg.margin_bottom))
                inner_rect = QRectF(inner_x, inner_y, inner_w, inner_h)

                painter.save()
                if anim != "none":
                    painter.setOpacity(painter.opacity() * p_txt)
                painter.setClipRect(inner_rect)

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

        if cfg.key not in IMAGE_ONLY_LAYERS:
            inner = QRectF(
                cfg.x + cfg.margin_left,
                cfg.y + cfg.margin_top,
                max(4, cfg.width - cfg.margin_left - cfg.margin_right),
                max(4, cfg.height - cfg.margin_top - cfg.margin_bottom),
            )
            painter.setPen(QPen(QColor(46, 204, 113, 180), 2, Qt.PenStyle.DotLine))
            painter.drawRect(inner)

        tag = f"{LAYER_DISPLAY_NAMES.get(cfg.key, cfg.key)} ({cfg.x}, {cfg.y})"
        font = QFont("Segoe UI", 18, QFont.Weight.Bold)
        painter.setFont(font)
        label_rect = QRectF(cfg.x, max(4, cfg.y - 34), 480, 30)
        painter.fillRect(label_rect, QColor(12, 18, 30, 210))
        painter.setPen(pen_color)
        painter.drawText(label_rect.adjusted(8, 0, -4, 0), Qt.AlignmentFlag.AlignVCenter, tag)
        painter.restore()
