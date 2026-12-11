"""
vozin.osc_xr16 — Cliente OSC Nativo para Mesa de Som Behringer XR16 (UDP Porta 10024).

Implementa o protocolo OSC 1.0 em Python puro (sem dependências externas frágeis):
- Descoberta automática via broadcast ``/xinfo`` na porta UDP 10024.
- Keep-alive a cada 6 segundos enviando ``/xremote``, assinatura de ``/meters/1`` (VU ao vivo)
  e consulta ``/ch/01/mix/on`` até ``/ch/11/mix/on``.
- Escuta em tempo real em thread dedicada (totalmente isolada da GUI) para mudanças
  de Mute/Unmute e níveis de sinal VU de cada canal.
"""

from __future__ import annotations

import logging
import re
import socket
import struct
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("vozin.osc_xr16")

XR16_DEFAULT_PORT = 10024
CH_MIX_ON_RE = re.compile(r"^/ch/(\d{2})/mix/on$")


# =============================================================================
# Codec OSC 1.0 Binário (RFC / OpenSoundControl 1.0 + Blobs Behringer X-Air)
# =============================================================================

def _pad4(data: bytes) -> bytes:
    rem = len(data) % 4
    return data if rem == 0 else data + b"\x00" * (4 - rem)


def encode_osc_message(address: str, *args: Any) -> bytes:
    """Codifica uma mensagem OSC 1.0 (endereço, type tags e argumentos alinhados em 4 bytes)."""
    out = bytearray(_pad4(address.encode("ascii") + b"\x00"))
    if not args:
        return bytes(out)

    tags = [","]
    payload = bytearray()
    for arg in args:
        if isinstance(arg, bool):
            tags.append("i")
            payload.extend(struct.pack(">i", 1 if arg else 0))
        elif isinstance(arg, int):
            tags.append("i")
            payload.extend(struct.pack(">i", arg))
        elif isinstance(arg, float):
            tags.append("f")
            payload.extend(struct.pack(">f", arg))
        elif isinstance(arg, str):
            tags.append("s")
            payload.extend(_pad4(arg.encode("utf-8") + b"\x00"))
        elif isinstance(arg, (bytes, bytearray)):
            tags.append("b")
            payload.extend(struct.pack(">i", len(arg)))
            payload.extend(_pad4(bytes(arg)))
        else:
            tags.append("s")
            payload.extend(_pad4(str(arg).encode("utf-8") + b"\x00"))

    out.extend(_pad4("".join(tags).encode("ascii") + b"\x00"))
    out.extend(payload)
    return bytes(out)


def decode_osc_message(packet: bytes) -> Optional[Tuple[str, List[Any]]]:
    """Decodifica um pacote OSC 1.0 em ``(address, args)``."""
    if not packet or packet[0:1] != b"/":
        return None
    try:
        null_idx = packet.index(b"\x00")
    except ValueError:
        return None

    address = packet[:null_idx].decode("ascii", errors="ignore")
    pos = (null_idx + 4) & ~3
    if pos >= len(packet):
        return (address, [])

    if packet[pos : pos + 1] != b",":
        return (address, [])

    try:
        tag_end = packet.index(b"\x00", pos)
    except ValueError:
        return (address, [])

    tags = packet[pos + 1 : tag_end].decode("ascii", errors="ignore")
    pos = (tag_end + 4) & ~3
    args: List[Any] = []

    for tag in tags:
        if tag == "i":
            if pos + 4 > len(packet):
                break
            args.append(struct.unpack(">i", packet[pos : pos + 4])[0])
            pos += 4
        elif tag == "f":
            if pos + 4 > len(packet):
                break
            args.append(struct.unpack(">f", packet[pos : pos + 4])[0])
            pos += 4
        elif tag == "s":
            try:
                end = packet.index(b"\x00", pos)
            except ValueError:
                break
            args.append(packet[pos:end].decode("utf-8", errors="ignore"))
            pos = (end + 4) & ~3
        elif tag == "b":
            if pos + 4 > len(packet):
                break
            blen = struct.unpack(">i", packet[pos : pos + 4])[0]
            pos += 4
            if pos + blen > len(packet):
                break
            args.append(packet[pos : pos + blen])
            pos += (blen + 3) & ~3
        elif tag == "T":
            args.append(True)
        elif tag == "F":
            args.append(False)

    return (address, args)


def decode_xr16_meters_blob(blob: bytes, max_channels: int = 16) -> Dict[int, float]:
    """
    Decodifica o blob binário retornado pela Behringer XR16 em ``/meters/1``.

    Formato X-Air ``/meters/1``:
    - 4 bytes little-endian ``uint32``: número de amostras (int16)
    - N x 2 bytes little-endian ``int16``: níveis em 1/256 dBFS (ex: 0 = 0 dBFS, -15360 = -60 dBFS)
    - Fallback caso venha em float32 (0.0..1.0) em firmwares/simuladores compatíveis.

    Retorna dicionário ``{canal_1_based: nivel_normalizado_0_a_1}``.
    """
    levels: Dict[int, float] = {}
    if not blob or len(blob) < 6:
        return levels

    count = struct.unpack_from("<I", blob, 0)[0]
    remaining = len(blob) - 4

    # Formato oficial X-Air (int16 em 1/256 dBFS)
    if count > 0 and remaining >= count * 2 and remaining < count * 4:
        n = min(count, max_channels)
        for i in range(n):
            raw_val = struct.unpack_from("<h", blob, 4 + i * 2)[0]
            db = raw_val / 256.0  # -90..0 dBFS típico
            # Normaliza faixa útil de voz (-60 dBFS .. 0 dBFS) para 0.0 .. 1.0
            norm = max(0.0, min(1.0, (db + 60.0) / 60.0))
            levels[i + 1] = norm
        return levels

    # Formato float32 (X32 / simuladores)
    if count > 0 and remaining >= count * 4:
        n = min(count, max_channels)
        for i in range(n):
            val = struct.unpack_from("<f", blob, 4 + i * 4)[0]
            levels[i + 1] = max(0.0, min(1.0, float(val)))
    return levels


# =============================================================================
# Cliente de Rede XR16 (Thread de Escuta + Keep-Alive 6s + Auto-Discovery)
# =============================================================================

class XR16Client:
    """
    Gerencia comunicação UDP/OSC assíncrona com a Behringer XR16 (porta 10024).

    Callbacks (invocados a partir da thread de rede — conectar via Qt Signals na GUI):
    - ``on_connection_changed(connected: bool, ip: str, info: str)``
    - ``on_channel_mute_changed(channel: int, is_open: bool)``
    - ``on_vu_levels(levels: Dict[int, float])``
    """

    def __init__(
        self,
        host: str = "",
        port: int = XR16_DEFAULT_PORT,
        num_channels: int = 11,
        keepalive_sec: float = 6.0,
        on_connection_changed: Optional[Callable[[bool, str, str], None]] = None,
        on_channel_mute_changed: Optional[Callable[[int, bool], None]] = None,
        on_vu_levels: Optional[Callable[[Dict[int, float]], None]] = None,
    ) -> None:
        self.configured_host = host.strip()
        self.active_host: str = self.configured_host
        self.port = int(port)
        self.num_channels = int(num_channels)
        self.keepalive_sec = float(keepalive_sec)

        self.on_connection_changed = on_connection_changed
        self.on_channel_mute_changed = on_channel_mute_changed
        self.on_vu_levels = on_vu_levels

        self._sock: Optional[socket.socket] = None
        self._running = False
        self._active_authority = True  # False quando instância Colab está em Standby
        self._connected = False
        self._mixer_info = ""
        self._last_rx_ts = 0.0
        self._lock = threading.Lock()
        self._rx_thread: Optional[threading.Thread] = None
        self._ka_thread: Optional[threading.Thread] = None

    @property
    def connected(self) -> bool:
        return self._connected

    def set_authority(self, active: bool) -> None:
        """Habilita ou suspende a comunicação com a XR16 (usado no Failover Principal/Colab)."""
        self._active_authority = active
        if not active and self._connected:
            self._set_connected(False, "", "Standby (Colab)")

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self._sock.settimeout(0.5)
        self._sock.bind(("", 0))

        self._rx_thread = threading.Thread(target=self._recv_loop, name="XR16-RX", daemon=True)
        self._ka_thread = threading.Thread(target=self._keepalive_loop, name="XR16-KA", daemon=True)
        self._rx_thread.start()
        self._ka_thread.start()
        logger.info("Cliente OSC XR16 iniciado (porta alvo=%d, canais=1..%d).", self.port, self.num_channels)

    def stop(self) -> None:
        self._running = False
        sock = self._sock
        self._sock = None
        if sock:
            try:
                sock.close()
            except Exception:
                pass
        self._set_connected(False, "", "Parado")

    def _send_raw(self, payload: bytes, target_ip: Optional[str] = None) -> None:
        if not self._active_authority or self._sock is None:
            return
        ip = target_ip or self.active_host
        if not ip:
            return
        try:
            self._sock.sendto(payload, (ip, self.port))
        except OSError as exc:
            logger.debug("Erro ao enviar OSC para %s:%d -> %s", ip, self.port, exc)

    def send_discover(self) -> None:
        """Envia ``/xinfo`` em broadcast (e para o IP configurado, se houver) para descoberta automática."""
        pkt = encode_osc_message("/xinfo")
        if self.configured_host:
            self._send_raw(pkt, self.configured_host)
        self._send_raw(pkt, "255.255.255.255")

    def poll_all_channels(self) -> None:
        """Envia ``/xremote``, assinatura de meters e consulta ``/ch/01/mix/on`` até ``/ch/11/mix/on``."""
        if not self.active_host or not self._active_authority:
            return
        self._send_raw(encode_osc_message("/xremote"))
        # Solicita VU contínuo de todos os canais de entrada (/meters/1, time factor = 1 -> ~50ms)
        self._send_raw(encode_osc_message("/meters", "/meters/1", 0, 0, 1))
        for ch in range(1, self.num_channels + 1):
            addr = f"/ch/{ch:02d}/mix/on"
            self._send_raw(encode_osc_message(addr))

    def set_channel_open(self, channel: int, is_open: bool) -> None:
        """Define o estado de Unmute (1) / Mute (0) de um canal (1..16) na mesa XR16."""
        if channel < 1 or channel > 16:
            return
        addr = f"/ch/{channel:02d}/mix/on"
        self._send_raw(encode_osc_message(addr, 1 if is_open else 0))

    def _set_connected(self, state: bool, ip: str, info: str) -> None:
        changed = (state != self._connected) or (ip != self.active_host) or (info != self._mixer_info)
        self._connected = state
        if ip:
            self.active_host = ip
        self._mixer_info = info
        if changed and self.on_connection_changed:
            try:
                self.on_connection_changed(state, ip, info)
            except Exception as exc:
                logger.debug("Erro no callback on_connection_changed: %s", exc)

    def _keepalive_loop(self) -> None:
        next_poll = 0.0
        while self._running:
            now = time.monotonic()
            if not self._active_authority:
                time.sleep(0.5)
                continue

            # Timeout de conexão se ficar > 15s sem qualquer pacote da XR16
            if self._connected and (now - self._last_rx_ts) > max(15.0, self.keepalive_sec * 2.5):
                logger.warning("Timeout de resposta da mesa XR16 (%s). Buscando novamente...", self.active_host)
                self._set_connected(False, self.active_host, "Reconectando...")

            if now >= next_poll:
                if not self._connected:
                    self.send_discover()
                    next_poll = now + 2.5
                else:
                    self.poll_all_channels()
                    next_poll = now + self.keepalive_sec
            time.sleep(0.25)

    def _recv_loop(self) -> None:
        while self._running and self._sock is not None:
            try:
                data, addr = self._sock.recvfrom(8192)
            except socket.timeout:
                continue
            except OSError:
                break

            if not self._active_authority:
                continue

            decoded = decode_osc_message(data)
            if not decoded:
                continue

            osc_addr, args = decoded
            self._last_rx_ts = time.monotonic()

            if osc_addr == "/xinfo":
                # Resposta padrão XR16: [ip, name, model, firmware]
                ip = str(args[0]) if len(args) > 0 and args[0] else addr[0]
                model = str(args[2]) if len(args) > 2 else "Behringer XR16"
                fw = str(args[3]) if len(args) > 3 else ""
                info = f"{model} ({fw})".strip()
                self._set_connected(True, ip, info)
                # Consulta imediatamente o estado dos canais ao descobrir
                self.poll_all_channels()
                continue

            # Qualquer resposta válida da mesa confirma conexão ativa
            if not self._connected:
                self._set_connected(True, addr[0], "Behringer XR16")

            m = CH_MIX_ON_RE.match(osc_addr)
            if m and args:
                ch_num = int(m.group(1))
                is_open = bool(int(args[0]) != 0)
                if self.on_channel_mute_changed:
                    try:
                        self.on_channel_mute_changed(ch_num, is_open)
                    except Exception as exc:
                        logger.debug("Erro no callback on_channel_mute_changed: %s", exc)
                continue

            if osc_addr == "/meters/1" and args and isinstance(args[0], (bytes, bytearray)):
                levels = decode_xr16_meters_blob(bytes(args[0]), max_channels=max(16, self.num_channels))
                if levels and self.on_vu_levels:
                    try:
                        self.on_vu_levels(levels)
                    except Exception as exc:
                        logger.debug("Erro no callback on_vu_levels: %s", exc)
