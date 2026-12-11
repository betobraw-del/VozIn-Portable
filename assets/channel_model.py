"""
vozin.channel_model — Modelo de Canais, Ordenação Dinâmica do Plenário e Motor de Corte Automático.

Regras de ordenação em tempo real na coluna da direita do PlenárioTV Core:
1. Quem está **falando** (microfone aberto + nível VU acima do limiar) — ordenado por maior VU.
2. Fila de **"Pedir a Palavra"** (ordem FIFO de chegada com badge ``✋ 1º``, ``✋ 2º``...).
3. Microfones **abertos em silêncio** (microfone aberto, VU abaixo do limiar).
4. **Ordem alfabética** dos demais canais (por nome do Julgador/Usuário).

Regras de chaveamento automático de vídeo (``AUTO``):
- Se houver canal fixado por **PIN**, ele prevalece sempre.
- Em modo ``AUTO`` sem PIN: comuta para o canal com microfone aberto (desempate por maior VU,
  com histerese leve para evitar cortes erráticos entre dois falantes simultâneos; se todos os
  microfones estiverem fechados, exibe a câmera local do servidor — canal ``0``).
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class ChannelState:
    """Estado ao vivo de um canal da mesa XR16 / estação PlenárioTV Cliente."""

    channel: int                     # 1..11 (0 = Câmera Local do Servidor)
    name: str                        # Nome do Julgador / Usuário
    subtitle: str = ""               # Cargo / Função exibida no CG 1
    cg1_custom_text: str = ""        # Texto customizado opcional (suporta HTML/negrito seletivo)
    mic_open: bool = False           # Estado /ch/XX/mix/on na XR16
    vu_level: float = 0.0            # Nível instantâneo normalizado (0.0 .. 1.0)
    vu_peak: float = 0.0             # Pico suavizado para visualizador VU Meter
    speaking: bool = False           # True quando mic_open e VU >= limiar
    last_voice_ts: float = 0.0       # Timestamp do último áudio detectado
    online: bool = False             # True se estação PlenárioTV Cliente conectada
    station_ip: str = ""
    last_seen_ts: float = 0.0

    def formatted_cg1_text(self) -> str:
        """Retorna texto pronto para renderização no CG 1 (com formatação rica)."""
        if self.cg1_custom_text.strip():
            return self.cg1_custom_text.strip()
        if self.subtitle.strip():
            return f"<b>{self.name}</b><br>{self.subtitle}"
        return f"<b>{self.name}</b>"


class PlenaryChannelManager:
    """Gerenciador thread-safe do estado dos canais, fila de palavra e decisão de corte de vídeo."""

    def __init__(
        self,
        channels_config: List[Dict[str, Any]],
        vu_threshold: float = 0.14,
        voice_hold_sec: float = 0.45,
        meet_return_channel: int = 12,
    ) -> None:
        self._lock = threading.RLock()
        self.vu_threshold = float(vu_threshold)
        self.voice_hold_sec = float(voice_hold_sec)
        self.meet_return_channel = int(meet_return_channel)

        self.mode: str = "AUTO"  # "AUTO" | "MANUAL"
        self.pinned_channel: Optional[int] = None
        self.active_video_channel: int = 0  # 0 = Câmera Local do Servidor
        self._last_switch_ts: float = 0.0

        # Fila FIFO de "Pedir a Palavra": lista ordenada de números de canal
        self.floor_queue: List[int] = []

        self.channels: Dict[int, ChannelState] = {}
        for item in channels_config:
            ch_id = int(item["channel"])
            self.channels[ch_id] = ChannelState(
                channel=ch_id,
                name=str(item.get("name", f"Canal {ch_id:02d}")),
                subtitle=str(item.get("subtitle", "")),
                cg1_custom_text=str(item.get("cg1_custom_text", "")),
            )

        # Garante 1..11 sempre inicializados
        for ch_id in range(1, 12):
            if ch_id not in self.channels:
                self.channels[ch_id] = ChannelState(
                    channel=ch_id,
                    name=f"Bancada {ch_id:02d}",
                    subtitle="TCE-PE",
                )

    def get_channel(self, channel: int) -> Optional[ChannelState]:
        with self._lock:
            return self.channels.get(channel)

    def update_user_metadata(
        self,
        channel: int,
        name: str,
        subtitle: str = "",
        cg1_custom_text: str = "",
    ) -> None:
        with self._lock:
            ch = self.channels.get(channel)
            if ch:
                ch.name = name.strip() or ch.name
                ch.subtitle = subtitle.strip()
                ch.cg1_custom_text = cg1_custom_text.strip()

    def export_channels_config(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [
                {
                    "channel": ch.channel,
                    "name": ch.name,
                    "subtitle": ch.subtitle,
                    "cg1_custom_text": ch.cg1_custom_text,
                }
                for ch in sorted(self.channels.values(), key=lambda c: c.channel)
            ]

    def set_mode(self, mode: str) -> None:
        with self._lock:
            self.mode = "AUTO" if mode.upper() == "AUTO" else "MANUAL"
            if self.mode == "AUTO":
                self.recompute_active_video(force=True)

    def set_pinned_channel(self, channel: Optional[int]) -> Optional[int]:
        """Fixa ou libera (passando None ou o mesmo canal) um canal no Programa."""
        with self._lock:
            if channel is None or self.pinned_channel == channel:
                self.pinned_channel = None
            else:
                self.pinned_channel = int(channel)
                self.active_video_channel = int(channel)
            self.recompute_active_video(force=True)
            return self.pinned_channel

    def select_manual_channel(self, channel: int) -> None:
        with self._lock:
            if self.pinned_channel is None:
                self.active_video_channel = int(channel)

    def set_channel_mic_open(self, channel: int, is_open: bool, now: Optional[float] = None) -> int:
        """Atualiza estado de Mute/Unmute de um canal e recalcula o corte automático em <1ms."""
        ts = now if now is not None else time.monotonic()
        with self._lock:
            ch = self.channels.get(channel)
            if not ch:
                return self.active_video_channel
            prev = ch.mic_open
            ch.mic_open = bool(is_open)
            if not ch.mic_open:
                ch.speaking = False
                ch.vu_level = 0.0
            elif not prev:
                # Ao abrir o microfone, remove automaticamente da fila "Pedir a Palavra"
                if channel in self.floor_queue:
                    self.floor_queue.remove(channel)
                ch.last_voice_ts = ts
            return self.recompute_active_video(now=ts, force=(prev != ch.mic_open))

    def update_vu_levels(self, levels: Dict[int, float], now: Optional[float] = None) -> int:
        """Atualiza níveis de VU em lote vindos da XR16 e reavalia falante ativo."""
        ts = now if now is not None else time.monotonic()
        with self._lock:
            for ch_id, ch in self.channels.items():
                lvl = float(levels.get(ch_id, 0.0))
                if not ch.mic_open:
                    ch.vu_level = 0.0
                    ch.vu_peak = max(0.0, ch.vu_peak * 0.72)
                    ch.speaking = False
                    continue

                ch.vu_level = max(0.0, min(1.0, lvl))
                ch.vu_peak = max(ch.vu_level, ch.vu_peak * 0.85)

                if ch.vu_level >= self.vu_threshold:
                    ch.speaking = True
                    ch.last_voice_ts = ts
                elif (ts - ch.last_voice_ts) > self.voice_hold_sec:
                    ch.speaking = False

            return self.recompute_active_video(now=ts, force=False)

    def toggle_floor_request(self, channel: int) -> Optional[int]:
        """
        Insere ou remove o canal na fila "Pedir a Palavra".
        Retorna a posição (1-based) se inserido, ou None se removido.
        """
        with self._lock:
            if channel not in self.channels:
                return None
            if channel in self.floor_queue:
                self.floor_queue.remove(channel)
                return None
            self.floor_queue.append(channel)
            return len(self.floor_queue)

    def clear_floor_queue(self) -> None:
        with self._lock:
            self.floor_queue.clear()

    def get_floor_position(self, channel: int) -> Optional[int]:
        with self._lock:
            try:
                return self.floor_queue.index(channel) + 1
            except ValueError:
                return None

    def mark_station_seen(self, channel: int, ip: str, now: Optional[float] = None) -> None:
        ts = now if now is not None else time.monotonic()
        with self._lock:
            ch = self.channels.get(channel)
            if ch:
                ch.online = True
                ch.station_ip = ip
                ch.last_seen_ts = ts

    def refresh_online_status(self, timeout_sec: float = 5.0, now: Optional[float] = None) -> None:
        ts = now if now is not None else time.monotonic()
        with self._lock:
            for ch in self.channels.values():
                if ch.online and (ts - ch.last_seen_ts) > timeout_sec:
                    ch.online = False

    def recompute_active_video(self, now: Optional[float] = None, force: bool = False) -> int:
        """
        Calcula o canal de vídeo ativo no Programa:
        - PIN ativo -> retorna canal fixado.
        - Modo MANUAL -> mantém canal atual.
        - Modo AUTO:
            * Se nenhum microfone estiver aberto -> retorna 0 (Câmera Local do Servidor).
            * Se um ou mais microfones abertos -> desempate pelo maior VU (com histerese de
              0.08 e hold mínimo de 350ms quando já há falante ativo para evitar ping-pong).
        """
        ts = now if now is not None else time.monotonic()
        with self._lock:
            if self.pinned_channel is not None:
                self.active_video_channel = self.pinned_channel
                return self.active_video_channel

            if self.mode != "AUTO":
                return self.active_video_channel

            # Ignora canal de retorno do Google Meet no corte automático de câmeras
            open_channels = [
                ch for ch in self.channels.values()
                if ch.mic_open and ch.channel != self.meet_return_channel
            ]
            if not open_channels:
                self.active_video_channel = 0
                return 0

            # Ordena por (speaking, vu_level, last_voice_ts) decrescente
            best = max(open_channels, key=lambda c: (1 if c.speaking else 0, c.vu_level, c.last_voice_ts))

            # Se o canal atual fechou ou é a câmera local (0), comuta imediatamente (<100ms!)
            current = self.channels.get(self.active_video_channel)
            if current is None or not current.mic_open or self.active_video_channel == 0:
                self.active_video_channel = best.channel
                self._last_switch_ts = ts
                return self.active_video_channel

            if best.channel == self.active_video_channel:
                return self.active_video_channel

            # Histerese suave entre múltiplos microfones abertos simultaneamente
            if force or (
                best.vu_level > (current.vu_level + 0.08)
                and (ts - self._last_switch_ts) >= 0.35
            ):
                self.active_video_channel = best.channel
                self._last_switch_ts = ts

            return self.active_video_channel

    def get_sorted_channels(self) -> List[ChannelState]:
        """
        Retorna a lista de canais ordenada dinamicamente em tempo real:
        1. Falando agora (mic_open=True e speaking=True) — maior VU primeiro
        2. Fila de "Pedir a Palavra" (ordem FIFO de chegada)
        3. Microfones abertos em silêncio (mic_open=True, speaking=False)
        4. Demais canais em ordem alfabética (case-insensitive)
        """
        with self._lock:
            queue_pos = {ch_id: idx for idx, ch_id in enumerate(self.floor_queue)}

            def sort_key(ch: ChannelState):
                if ch.mic_open and ch.speaking:
                    # Grupo 0: Falando (maior VU primeiro)
                    return (0, -ch.vu_level, ch.name.lower(), ch.channel)
                if ch.channel in queue_pos:
                    # Grupo 1: Fila de "Pedir a Palavra" (ordem de chegada)
                    return (1, queue_pos[ch.channel], ch.name.lower(), ch.channel)
                if ch.mic_open:
                    # Grupo 2: Microfones abertos em silêncio
                    return (2, 0, ch.name.lower(), ch.channel)
                # Grupo 3: Demais canais em ordem alfabética
                return (3, 0, ch.name.lower(), ch.channel)

            return sorted(self.channels.values(), key=sort_key)

    def get_sync_snapshot(self) -> Dict[str, Any]:
        """Exporta estado resumido para sincronização Principal -> Colab via UDP 5002."""
        with self._lock:
            return {
                "mode": self.mode,
                "pinned_channel": self.pinned_channel,
                "active_video_channel": self.active_video_channel,
                "floor_queue": list(self.floor_queue),
                "channels_meta": self.export_channels_config(),
            }

    def apply_sync_snapshot(self, snapshot: Dict[str, Any]) -> None:
        """Aplica estado recebido do servidor Principal no nó Colab."""
        with self._lock:
            if "mode" in snapshot:
                self.mode = str(snapshot["mode"])
            if "pinned_channel" in snapshot:
                self.pinned_channel = snapshot["pinned_channel"]
            if "active_video_channel" in snapshot:
                self.active_video_channel = int(snapshot["active_video_channel"])
            if "floor_queue" in snapshot and isinstance(snapshot["floor_queue"], list):
                self.floor_queue = [int(c) for c in snapshot["floor_queue"]]
            for meta in snapshot.get("channels_meta", []):
                ch_id = int(meta["channel"])
                if ch_id in self.channels:
                    self.channels[ch_id].name = str(meta.get("name", self.channels[ch_id].name))
                    self.channels[ch_id].subtitle = str(meta.get("subtitle", ""))
                    self.channels[ch_id].cg1_custom_text = str(meta.get("cg1_custom_text", ""))
