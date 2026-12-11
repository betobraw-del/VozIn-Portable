"""
vozin.network — Protocolo de Rede UDP de Baixíssima Latência, Auto-Discovery e Failover.

Portas UDP padronizadas da Suíte PlenárioTV:
- ``5000``: Auto-Discovery contínuo (``ONDE_ESTA_O_SERVIDOR`` <-> ``SERVIDOR_AQUI``)
- ``5001``: Controle & Sincronização de Estado Core <-> Ponto (JSON leve)
- ``5002``: Failover Heartbeat & Sync Principal <-> Colab (timeout > 2.0s ativa failover)
- ``5003``: Ingestão de Vídeo Fragmentado UDP (PlenárioTV Cliente Warm/Live Stream -> PlenárioTV Core)
- ``5004``: Retorno de Vídeo de Programa UDP (PlenárioTV Core -> PlenárioTV Cliente)
- ``5005``: Áudio Loopback WASAPI do PC (PlenárioTV Cliente -> PlenárioTV Core, somente com mic LIGADO)
"""

from __future__ import annotations

import json
import logging
import socket
import struct
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("vozin.network")

PORT_DISCOVERY = 5000
PORT_CONTROL = 5001
PORT_FAILOVER = 5002
PORT_VIDEO_INGEST = 5003
PORT_VIDEO_RETURN = 5004
PORT_AUDIO_LOOPBACK = 5005

DISCOVERY_QUERY = "ONDE_ESTA_O_SERVIDOR"
DISCOVERY_REPLY = "SERVIDOR_AQUI"

# Cabeçalho binário de vídeo UDP (10 bytes):
# magic(2s="VZ") | channel(B) | frame_id(H) | chunk_idx(B) | total_chunks(B) | flags(B) | reserved(H)
VIDEO_HDR_FMT = "!2sBHBBBH"
VIDEO_HDR_SIZE = struct.calcsize(VIDEO_HDR_FMT)
VIDEO_MAGIC = b"VZ"
MAX_UDP_CHUNK = 1350  # Seguro abaixo do MTU 1500 em redes corporativas/VLANs


def get_local_ip() -> str:
    """Descobre o IP LAN principal da máquina sem gerar tráfego externo real."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
    except Exception:
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return "127.0.0.1"


# =============================================================================
# Fragmentação & Remontagem de Quadros JPEG sobre UDP (< 15ms LAN)
# =============================================================================

def pack_video_frame(channel: int, frame_id: int, jpeg_bytes: bytes, flags: int = 0) -> List[bytes]:
    """Divide um quadro JPEG em datagramas UDP compactos (<= 1360 bytes)."""
    if not jpeg_bytes:
        return []
    total = (len(jpeg_bytes) + MAX_UDP_CHUNK - 1) // MAX_UDP_CHUNK
    if total > 250:
        # Quadro grande demais para UDP de baixa latência (ignora para evitar perda)
        return []
    packets: List[bytes] = []
    fid = frame_id & 0xFFFF
    ch = channel & 0xFF
    for idx in range(total):
        start = idx * MAX_UDP_CHUNK
        chunk = jpeg_bytes[start : start + MAX_UDP_CHUNK]
        hdr = struct.pack(VIDEO_HDR_FMT, VIDEO_MAGIC, ch, fid, idx, total, flags & 0xFF, 0)
        packets.append(hdr + chunk)
    return packets


class FrameReassembler:
    """
    Remonta quadros JPEG fragmentados por canal sem fila acumulada (drop-oldest),
    garantindo latência mínima constante e zero travamento por perda de pacote.
    """

    def __init__(self, max_age_sec: float = 0.25) -> None:
        self._max_age = max_age_sec
        # channel -> {frame_id: (ts, total_chunks, {idx: bytes})}
        self._buffers: Dict[int, Dict[int, Tuple[float, int, Dict[int, bytes]]]] = {}

    def feed(self, datagram: bytes) -> Optional[Tuple[int, int, bytes]]:
        """Alimenta um datagrama UDP. Retorna ``(channel, flags, jpeg_bytes)`` ao completar um quadro."""
        if len(datagram) <= VIDEO_HDR_SIZE:
            return None
        magic, ch, fid, idx, total, flags, _ = struct.unpack_from(VIDEO_HDR_FMT, datagram, 0)
        if magic != VIDEO_MAGIC or total == 0 or idx >= total:
            return None

        now = time.monotonic()
        ch_buf = self._buffers.setdefault(ch, {})

        # Limpa quadros incompletos expirados
        stale = [k for k, v in ch_buf.items() if (now - v[0]) > self._max_age]
        for k in stale:
            del ch_buf[k]

        entry = ch_buf.get(fid)
        if entry is None:
            # Mantém no máximo 2 quadros em voo por canal
            if len(ch_buf) >= 2:
                oldest_key = min(ch_buf.keys(), key=lambda k: ch_buf[k][0])
                del ch_buf[oldest_key]
            entry = (now, total, {})
            ch_buf[fid] = entry

        entry[2][idx] = datagram[VIDEO_HDR_SIZE:]
        if len(entry[2]) == total:
            chunks = entry[2]
            del ch_buf[fid]
            full_frame = b"".join(chunks[i] for i in range(total))
            return (ch, flags, full_frame)
        return None


# =============================================================================
# Failover Principal / Colab (UDP Porta 5002)
# =============================================================================

class CoreFailoverManager:
    """
    Gerencia redundância ativa Principal <-> Colab via Heartbeat UDP (porta 5002).

    - **Principal**: envia heartbeat + snapshot de estado a cada 500ms. Opera sempre ativo.
    - **Colab**: escuta o Principal na porta 5002 e aplica o estado sincronizado. Se o
      Principal parar de responder por mais de ``timeout_sec`` (padrão ``2.0s``), o Colab
      assume automaticamente a autoridade (comunicação XR16, discovery de clientes e saída
      de vídeo). Se o Principal voltar a enviar heartbeats, o Colab retorna a Standby.
    """

    def __init__(
        self,
        role: str = "Principal",
        port: int = PORT_FAILOVER,
        peer_ip: str = "255.255.255.255",
        heartbeat_interval: float = 0.5,
        timeout_sec: float = 2.0,
        get_state_cb: Optional[Callable[[], Dict[str, Any]]] = None,
        on_state_sync: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_authority_changed: Optional[Callable[[bool, str], None]] = None,
    ) -> None:
        self.role = "Colab" if role.lower().startswith("colab") else "Principal"
        self.port = int(port)
        self.peer_ip = peer_ip or "255.255.255.255"
        self.heartbeat_interval = float(heartbeat_interval)
        self.timeout_sec = float(timeout_sec)

        self.get_state_cb = get_state_cb
        self.on_state_sync = on_state_sync
        self.on_authority_changed = on_authority_changed

        self._running = False
        self._sock: Optional[socket.socket] = None
        self._instance_id = f"{socket.gethostname()}-{time.time_ns() & 0xFFFF:04x}"
        self._last_primary_hb: float = time.monotonic()
        self._is_active_authority: bool = (self.role == "Principal")
        self._lock = threading.Lock()

    @property
    def is_active_authority(self) -> bool:
        with self._lock:
            return self._is_active_authority

    def set_role(self, role: str) -> None:
        new_role = "Colab" if role.lower().startswith("colab") else "Principal"
        with self._lock:
            self.role = new_role
            self._last_primary_hb = time.monotonic()
            new_auth = (new_role == "Principal")
            changed = (new_auth != self._is_active_authority)
            self._is_active_authority = new_auth
        if changed and self.on_authority_changed:
            label = "Principal (Ativo)" if new_auth else "Colab (Standby)"
            self.on_authority_changed(new_auth, label)

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            try:
                self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self._sock.settimeout(0.4)
        try:
            self._sock.bind(("", self.port))
        except OSError as exc:
            logger.warning("Failover bind UDP %d falhou (%s). Usando porta efêmera.", self.port, exc)
            self._sock.bind(("", 0))

        self._last_primary_hb = time.monotonic()
        threading.Thread(target=self._tx_watchdog_loop, name="Core-Failover-TX", daemon=True).start()
        threading.Thread(target=self._rx_loop, name="Core-Failover-RX", daemon=True).start()
        logger.info("CoreFailoverManager iniciado como %s (UDP %d).", self.role, self.port)

    def stop(self) -> None:
        self._running = False
        if self._sock:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None

    def _set_authority(self, active: bool, reason: str) -> None:
        with self._lock:
            if self._is_active_authority == active:
                return
            self._is_active_authority = active
        logger.warning("Mudança de autoridade Failover: active=%s (%s)", active, reason)
        if self.on_authority_changed:
            try:
                self.on_authority_changed(active, reason)
            except Exception:
                pass

    def _tx_watchdog_loop(self) -> None:
        while self._running:
            now = time.monotonic()
            with self._lock:
                role = self.role
                last_hb = self._last_primary_hb
                active = self._is_active_authority

            if role == "Principal":
                if not active:
                    self._set_authority(True, "Principal (Ativo)")
                state = self.get_state_cb() if self.get_state_cb else {}
                pkt = json.dumps(
                    {
                        "cmd": "CORE_HEARTBEAT",
                        "role": "Principal",
                        "instance_id": self._instance_id,
                        "ts": time.time(),
                        "state": state,
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                if self._sock:
                    try:
                        self._sock.sendto(pkt, (self.peer_ip, self.port))
                    except OSError:
                        pass
            else:
                # Modo Colab: verifica se Principal caiu por mais de timeout_sec (> 2.0s)
                if (now - last_hb) > self.timeout_sec:
                    if not active:
                        self._set_authority(True, "Colab (ASSUMIU — Principal Offline)")
                    # Emite heartbeat como Colab ativo para telemetria
                    state = self.get_state_cb() if self.get_state_cb else {}
                    pkt = json.dumps(
                        {
                            "cmd": "CORE_HEARTBEAT",
                            "role": "Colab_Active",
                            "instance_id": self._instance_id,
                            "ts": time.time(),
                            "state": state,
                        },
                        ensure_ascii=False,
                    ).encode("utf-8")
                    if self._sock:
                        try:
                            self._sock.sendto(pkt, (self.peer_ip, self.port))
                        except OSError:
                            pass

            time.sleep(self.heartbeat_interval)

    def _rx_loop(self) -> None:
        while self._running and self._sock is not None:
            try:
                data, _addr = self._sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break

            try:
                msg = json.loads(data.decode("utf-8"))
            except Exception:
                continue

            if msg.get("instance_id") == self._instance_id:
                continue
            if msg.get("cmd") != "CORE_HEARTBEAT":
                continue

            sender_role = str(msg.get("role", ""))
            with self._lock:
                my_role = self.role

            if my_role == "Colab" and sender_role == "Principal":
                with self._lock:
                    self._last_primary_hb = time.monotonic()
                if self.is_active_authority:
                    self._set_authority(False, "Colab (Standby — Principal Recuperado)")
                state = msg.get("state")
                if isinstance(state, dict) and self.on_state_sync:
                    try:
                        self.on_state_sync(state)
                    except Exception:
                        pass


# =============================================================================
# Servidor de Rede do PlenárioTV Core (Discovery 5000 + Control 5001 + Video 5003/5004 + Audio 5005)
# =============================================================================

class CoreNetworkServer:
    """
    Gerencia todas as sockets UDP do PlenárioTV Core em threads isoladas:
    - Responde ``ONDE_ESTA_O_SERVIDOR`` na porta 5000 (apenas quando for autoridade ativa).
    - Recebe comandos ``MIC_TOGGLE``, ``FLOOR_TOGGLE`` e ``HEARTBEAT`` na porta 5001.
    - Recebe Warm/Live streams de vídeo das estações PlenárioTV Cliente na porta 5003.
    - Envia stream de retorno do Programa para todas as estações conectadas na porta 5004.
    - Recebe áudio loopback WASAPI na porta 5005 (opcional para mix/monitoração local).
    """

    def __init__(
        self,
        discovery_port: int = PORT_DISCOVERY,
        control_port: int = PORT_CONTROL,
        ingest_port: int = PORT_VIDEO_INGEST,
        return_port: int = PORT_VIDEO_RETURN,
        audio_port: int = PORT_AUDIO_LOOPBACK,
        on_client_command: Optional[Callable[[str, int, str, Dict[str, Any]], None]] = None,
        on_client_video_frame: Optional[Callable[[int, bytes], None]] = None,
        on_client_audio_pcm: Optional[Callable[[int, bytes], None]] = None,
    ) -> None:
        self.discovery_port = discovery_port
        self.control_port = control_port
        self.ingest_port = ingest_port
        self.return_port = return_port
        self.audio_port = audio_port

        self.on_client_command = on_client_command
        self.on_client_video_frame = on_client_video_frame
        self.on_client_audio_pcm = on_client_audio_pcm

        self._running = False
        self._active_authority = True
        self._role_label = "Principal"
        self._lock = threading.Lock()

        # channel -> (ip, control_port, return_port, last_seen)
        self._clients: Dict[int, Tuple[str, int, int, float]] = {}
        self._frame_seq = 0
        self._reassembler = FrameReassembler()

        self._disc_sock: Optional[socket.socket] = None
        self._ctrl_sock: Optional[socket.socket] = None
        self._vid_in_sock: Optional[socket.socket] = None
        self._vid_out_sock: Optional[socket.socket] = None
        self._aud_sock: Optional[socket.socket] = None

    def set_authority(self, active: bool, role_label: str = "") -> None:
        self._active_authority = active
        if role_label:
            self._role_label = role_label

    def start(self) -> None:
        if self._running:
            return
        self._running = True

        self._disc_sock = self._make_udp_server(self.discovery_port, broadcast=True)
        self._ctrl_sock = self._make_udp_server(self.control_port)
        self._vid_in_sock = self._make_udp_server(self.ingest_port, recv_buf=2 * 1024 * 1024)
        self._aud_sock = self._make_udp_server(self.audio_port, recv_buf=512 * 1024)

        self._vid_out_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._vid_out_sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 2 * 1024 * 1024)

        threading.Thread(target=self._discovery_loop, name="Core-Discovery", daemon=True).start()
        threading.Thread(target=self._control_loop, name="Core-Control", daemon=True).start()
        threading.Thread(target=self._video_ingest_loop, name="Core-VideoIn", daemon=True).start()
        threading.Thread(target=self._audio_loop, name="Core-AudioIn", daemon=True).start()
        logger.info(
            "CoreNetworkServer ativo (disc=%d, ctrl=%d, vid_in=%d, vid_ret=%d, aud=%d).",
            self.discovery_port,
            self.control_port,
            self.ingest_port,
            self.return_port,
            self.audio_port,
        )

    def stop(self) -> None:
        self._running = False
        for sock in (self._disc_sock, self._ctrl_sock, self._vid_in_sock, self._vid_out_sock, self._aud_sock):
            if sock:
                try:
                    sock.close()
                except Exception:
                    pass

    @staticmethod
    def _make_udp_server(port: int, broadcast: bool = False, recv_buf: int = 262144) -> socket.socket:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if broadcast:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, recv_buf)
        except OSError:
            pass
        s.settimeout(0.5)
        s.bind(("", port))
        return s

    def _discovery_loop(self) -> None:
        while self._running and self._disc_sock:
            try:
                data, addr = self._disc_sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break

            if not self._active_authority:
                continue

            text = data.decode("utf-8", errors="ignore").strip()
            is_query = False
            if text == DISCOVERY_QUERY:
                is_query = True
            else:
                try:
                    obj = json.loads(text)
                    if obj.get("cmd") == DISCOVERY_QUERY:
                        is_query = True
                except Exception:
                    pass

            if is_query:
                reply = json.dumps(
                    {
                        "cmd": DISCOVERY_REPLY,
                        "server_ip": get_local_ip(),
                        "control_port": self.control_port,
                        "ingest_port": self.ingest_port,
                        "return_port": self.return_port,
                        "audio_port": self.audio_port,
                        "role": self._role_label,
                    }
                ).encode("utf-8")
                try:
                    self._disc_sock.sendto(reply, addr)
                except OSError:
                    pass

    def _control_loop(self) -> None:
        while self._running and self._ctrl_sock:
            try:
                data, addr = self._ctrl_sock.recvfrom(8192)
            except socket.timeout:
                continue
            except OSError:
                break

            if not self._active_authority:
                continue

            try:
                msg = json.loads(data.decode("utf-8"))
            except Exception:
                continue

            cmd = str(msg.get("cmd", ""))
            ch = int(msg.get("channel", 0))
            ret_port = int(msg.get("return_port", self.return_port))

            if ch >= 1:
                with self._lock:
                    self._clients[ch] = (addr[0], addr[1], ret_port, time.monotonic())

            if self.on_client_command:
                try:
                    self.on_client_command(cmd, ch, addr[0], msg)
                except Exception as exc:
                    logger.debug("Erro ao processar comando cliente %s: %s", cmd, exc)

    def send_state_to_client(self, channel: int, payload: Dict[str, Any]) -> None:
        """Envia atualização de estado (mic_on, fila, modo warm/live) a um PlenárioTV Cliente."""
        if not self._active_authority or not self._ctrl_sock:
            return
        with self._lock:
            info = self._clients.get(channel)
        if not info:
            return
        ip, ctrl_port, _, last_seen = info
        if (time.monotonic() - last_seen) > 10.0:
            return
        try:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._ctrl_sock.sendto(raw, (ip, ctrl_port))
        except OSError:
            pass

    def broadcast_program_frame(self, jpeg_bytes: bytes) -> None:
        """Distribui quadro do Programa para todos os terminais PlenárioTV Cliente conectados."""
        if not self._active_authority or not self._vid_out_sock or not jpeg_bytes:
            return
        now = time.monotonic()
        with self._lock:
            targets = [
                (ip, ret_port)
                for ip, _, ret_port, last_seen in self._clients.values()
                if (now - last_seen) <= 8.0
            ]
        if not targets:
            return

        self._frame_seq = (self._frame_seq + 1) & 0xFFFF
        packets = pack_video_frame(0, self._frame_seq, jpeg_bytes)
        for pkt in packets:
            for ip, ret_port in targets:
                try:
                    self._vid_out_sock.sendto(pkt, (ip, ret_port))
                except OSError:
                    pass

    def _video_ingest_loop(self) -> None:
        while self._running and self._vid_in_sock:
            try:
                data, _addr = self._vid_in_sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break

            res = self._reassembler.feed(data)
            if res and self.on_client_video_frame:
                ch, _flags, jpeg_bytes = res
                try:
                    self.on_client_video_frame(ch, jpeg_bytes)
                except Exception:
                    pass

    def _audio_loop(self) -> None:
        while self._running and self._aud_sock:
            try:
                data, _addr = self._aud_sock.recvfrom(16384)
            except socket.timeout:
                continue
            except OSError:
                break
            if len(data) < 4:
                continue
            ch = data[0]
            pcm = data[4:]
            if self.on_client_audio_pcm:
                try:
                    self.on_client_audio_pcm(ch, pcm)
                except Exception:
                    pass


# =============================================================================
# Cliente de Rede do PlenárioTV Cliente (Auto-Discovery 5000 + Reconexão Automática)
# =============================================================================

class PontoNetworkClient:
    """
    Cliente UDP resiliente do PlenárioTV Cliente:
    - Envia broadcast ``ONDE_ESTA_O_SERVIDOR`` continuamente na porta 5000 enquanto
      desconectado (pode abrir antes ou depois do PlenárioTV Core e sobrevive a failover!).
    - Envia heartbeats periódicos na porta 5001 e detecta queda do Core (> 3.5s) para
      reiniciar a descoberta automaticamente.
    - Envia Warm/Live stream de vídeo para a porta 5003 do Core descoberto.
    - Recebe stream de retorno do Programa do Core em porta local UDP.
    - Envia pacotes de áudio loopback WASAPI para a porta 5005 (somente se mic LIGADO).
    """

    def __init__(
        self,
        channel: int = 1,
        station_name: str = "Bancada",
        discovery_port: int = PORT_DISCOVERY,
        fixed_server_ip: str = "",
        on_connection_changed: Optional[Callable[[bool, str, str], None]] = None,
        on_state_update: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_return_video_frame: Optional[Callable[[bytes], None]] = None,
    ) -> None:
        self.channel = int(channel)
        self.station_name = station_name
        self.discovery_port = int(discovery_port)
        self.fixed_server_ip = fixed_server_ip.strip()

        self.on_connection_changed = on_connection_changed
        self.on_state_update = on_state_update
        self.on_return_video_frame = on_return_video_frame

        self._running = False
        self._connected = False
        self._server_ip = self.fixed_server_ip
        self._server_role = ""
        self._control_port = PORT_CONTROL
        self._ingest_port = PORT_VIDEO_INGEST
        self._audio_port = PORT_AUDIO_LOOPBACK
        self._last_server_rx = 0.0
        self._frame_seq = 0

        self._ctrl_sock: Optional[socket.socket] = None
        self._disc_sock: Optional[socket.socket] = None
        self._ret_sock: Optional[socket.socket] = None
        self._ret_local_port: int = PORT_VIDEO_RETURN
        self._tx_sock: Optional[socket.socket] = None
        self._reassembler = FrameReassembler()

    @property
    def connected(self) -> bool:
        return self._connected

    def start(self) -> None:
        if self._running:
            return
        self._running = True

        self._disc_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._disc_sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self._disc_sock.settimeout(0.5)
        self._disc_sock.bind(("", 0))

        self._ctrl_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._ctrl_sock.settimeout(0.5)
        self._ctrl_sock.bind(("", 0))

        self._ret_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._ret_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self._ret_sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2 * 1024 * 1024)
        except OSError:
            pass
        self._ret_sock.settimeout(0.5)
        # Usa porta efêmera para permitir múltiplas instâncias PlenárioTV Cliente no mesmo host em testes
        self._ret_sock.bind(("", 0))
        self._ret_local_port = self._ret_sock.getsockname()[1]

        self._tx_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

        threading.Thread(target=self._discovery_and_hb_loop, name="Ponto-DiscHB", daemon=True).start()
        threading.Thread(target=self._control_rx_loop, name="Ponto-CtrlRX", daemon=True).start()
        threading.Thread(target=self._return_video_loop, name="Ponto-RetVid", daemon=True).start()
        logger.info("PontoNetworkClient iniciado (canal=%d, ret_port=%d).", self.channel, self._ret_local_port)

    def stop(self) -> None:
        self._running = False
        for s in (self._disc_sock, self._ctrl_sock, self._ret_sock, self._tx_sock):
            if s:
                try:
                    s.close()
                except Exception:
                    pass

    def _set_connected(self, state: bool, ip: str = "", role: str = "") -> None:
        changed = (state != self._connected) or (ip != self._server_ip) or (role != self._server_role)
        self._connected = state
        if ip:
            self._server_ip = ip
        self._server_role = role
        if changed and self.on_connection_changed:
            try:
                self.on_connection_changed(state, self._server_ip, role)
            except Exception:
                pass

    def _send_control(self, cmd: str, extra: Optional[Dict[str, Any]] = None) -> None:
        if not self._ctrl_sock or not self._server_ip:
            return
        payload: Dict[str, Any] = {
            "cmd": cmd,
            "channel": self.channel,
            "name": self.station_name,
            "return_port": self._ret_local_port,
        }
        if extra:
            payload.update(extra)
        try:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._ctrl_sock.sendto(raw, (self._server_ip, self._control_port))
        except OSError:
            pass

    def send_mic_toggle(self) -> None:
        self._send_control("MIC_TOGGLE")

    def send_floor_toggle(self) -> None:
        self._send_control("FLOOR_TOGGLE")

    def send_video_frame(self, jpeg_bytes: bytes, is_live: bool = False) -> None:
        """Envia quadro de vídeo (Warm Stream ou Live Stream) para o PlenárioTV Core via UDP."""
        if not self._connected or not self._tx_sock or not self._server_ip or not jpeg_bytes:
            return
        self._frame_seq = (self._frame_seq + 1) & 0xFFFF
        packets = pack_video_frame(self.channel, self._frame_seq, jpeg_bytes, flags=(1 if is_live else 0))
        target = (self._server_ip, self._ingest_port)
        for pkt in packets:
            try:
                self._tx_sock.sendto(pkt, target)
            except OSError:
                break

    def send_loopback_audio(self, pcm_bytes: bytes) -> None:
        """Envia PCM int16 de áudio do PC ao Core (chamar apenas quando mic estiver LIGADO)."""
        if not self._connected or not self._tx_sock or not self._server_ip or not pcm_bytes:
            return
        hdr = struct.pack("!BBH", self.channel & 0xFF, 0, len(pcm_bytes) & 0xFFFF)
        try:
            self._tx_sock.sendto(hdr + pcm_bytes, (self._server_ip, self._audio_port))
        except OSError:
            pass

    def _discovery_and_hb_loop(self) -> None:
        query_pkt = json.dumps(
            {"cmd": DISCOVERY_QUERY, "channel": self.channel, "name": self.station_name}
        ).encode("utf-8")

        while self._running:
            now = time.monotonic()

            if self._connected and (now - self._last_server_rx) > 3.5:
                logger.warning("Conexão perdida com PlenárioTV Core (%s). Reiniciando auto-discovery...", self._server_ip)
                self._set_connected(False, "", "Reconectando...")

            if not self._connected:
                # Auto-discovery contínuo via Broadcast UDP porta 5000
                if self._disc_sock:
                    targets = [("255.255.255.255", self.discovery_port)]
                    if self.fixed_server_ip:
                        targets.insert(0, (self.fixed_server_ip, self.discovery_port))
                    for tgt in targets:
                        try:
                            self._disc_sock.sendto(query_pkt, tgt)
                        except OSError:
                            pass
                    try:
                        data, addr = self._disc_sock.recvfrom(4096)
                        msg = json.loads(data.decode("utf-8"))
                        if msg.get("cmd") == DISCOVERY_REPLY:
                            srv_ip = addr[0] if addr[0] not in ("0.0.0.0", "") else str(msg.get("server_ip", ""))
                            self._control_port = int(msg.get("control_port", PORT_CONTROL))
                            self._ingest_port = int(msg.get("ingest_port", PORT_VIDEO_INGEST))
                            self._audio_port = int(msg.get("audio_port", PORT_AUDIO_LOOPBACK))
                            self._last_server_rx = time.monotonic()
                            self._set_connected(True, srv_ip, str(msg.get("role", "Principal")))
                            self._send_control("HEARTBEAT")
                    except socket.timeout:
                        pass
                    except Exception:
                        pass
                time.sleep(0.6)
            else:
                self._send_control("HEARTBEAT")
                time.sleep(1.0)

    def _control_rx_loop(self) -> None:
        while self._running and self._ctrl_sock:
            try:
                data, _addr = self._ctrl_sock.recvfrom(8192)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                msg = json.loads(data.decode("utf-8"))
            except Exception:
                continue
            self._last_server_rx = time.monotonic()
            if self.on_state_update:
                try:
                    self.on_state_update(msg)
                except Exception:
                    pass

    def _return_video_loop(self) -> None:
        while self._running and self._ret_sock:
            try:
                data, _addr = self._ret_sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            res = self._reassembler.feed(data)
            if res and self.on_return_video_frame:
                _, _, jpeg_bytes = res
                try:
                    self.on_return_video_frame(jpeg_bytes)
                except Exception:
                    pass
