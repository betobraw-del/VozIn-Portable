# VozIn (VozInVídeo) — Suíte Portable Broadcast (TCE-PE)

Suíte **100% Portable** de automação de áudio (Behringer XR16 via OSC), corte automático de vídeo em baixíssima latência (`< 100ms` via *Warm Stream*) e Gerador de Caracteres (CG Studio) com integração nativa à API Pública do SGS (TCE-PE).

## Estrutura Portable

```text
VozIn_Portable/
├── VozInCore.py            # Servidor Central / Mesa de Corte & CG Studio
├── VozInPonto.py           # Terminal de Bancada / Moeda Flutuante & Retorno
├── sgs_api_client.py       # Cliente Assíncrono (QThread) da API Pública SGS (TCE-PE)
├── build_portable.bat      # Build automatizado (PyInstaller --onedir ou Nuitka --standalone)
├── requirements.txt        # Dependências Python
├── config/
│   ├── core_config.json    # Configurações de Cenas, CGs, Canais, XR16, PTZ e Saídas
│   └── ponto_config.json   # Configurações do Ponto (Canal, Atalho RegisterHotKey, Moeda)
├── assets/
│   ├── mic_on.png          # Ícone da Moeda Flutuante (Microfone Ligado)
│   ├── mic_off.png         # Ícone da Moeda Flutuante (Microfone Mudo)
│   ├── selo_tcepe.png      # Selo institucional padrão
│   ├── cg1_bar.png         # Arte PNG de fundo do CG 1 (Julgador)
│   └── cg2_bar.png         # Arte PNG de fundo do CG 2 (Pauta Geral)
└── vozin/
    ├── portable.py         # Resolução de caminhos portables e psutil.HIGH_PRIORITY_CLASS
    ├── theme.py            # Tema Broadcast Dark UI (PySide6 / Qt6)
    ├── win32_native.py     # RegisterHotKey (zero falsos positivos AV) + WM_WTSSESSION_CHANGE
    ├── osc_xr16.py         # Cliente OSC 1.0 nativo para Behringer XR16 (UDP 10024)
    ├── channel_model.py    # Ordenação dinâmica do plenário, Fila de Palavra e Auto-Switch
    ├── network.py          # Discovery (5000), Controle (5001), Failover (5002), Vídeo (5003/5004), Áudio (5005)
    ├── overlay_engine.py   # Compositor CG 5 camadas, animações, margens, tipografia rica, relógio & cronômetro
    └── video_pipeline.py   # Captura resiliente, PTZ/Cor, Loopback WASAPI, VirtualCam, MJPEG/RTSP/NDI
```

## Mapa de Portas de Rede (LAN)

| Porta | Protocolo | Função |
| --- | --- | --- |
| `10024` | UDP (OSC) | Comunicação com Mesa Behringer XR16 (`/xinfo`, `/xremote`, `/ch/01..11/mix/on`, `/meters/1`) |
| `5000` | UDP Broadcast | Auto-Discovery contínuo do `VozInPonto` (`ONDE_ESTA_O_SERVIDOR`) |
| `5001` | UDP (JSON) | Comandos e sincronização de estado (`MIC_TOGGLE`, `FLOOR_TOGGLE`, `STATE_UPDATE`) |
| `5002` | UDP Broadcast | Heartbeat & Failover `Principal` ↔ `Colab` (takeover automático > 2s) |
| `5003` | UDP Fragmentado | Ingestão de vídeo (*Warm Stream* / *Live Stream*) `VozInPonto` → `VozInCore` |
| `5004` | UDP Fragmentado | Retorno de vídeo do Programa `VozInCore` → `VozInPonto` |
| `5005` | UDP (PCM) | Retorno de áudio Loopback WASAPI do PC (enviado apenas com microfone LIGADO) |
| `8080` | TCP (HTTP) | Saída de streaming MJPEG (`http://<IP_LOCAL>:8080/stream.mjpg`) para OBS Studio e VLC |

## Execução em Desenvolvimento

```bash
pip install -r requirements.txt
python VozInCore.py
python VozInPonto.py
```

## Geração da Pasta Portable (Windows)

```bat
REM Usando PyInstaller --onedir (rápido, sem --onefile):
build_portable.bat pyinstaller

REM Ou compilação nativa com Nuitka --standalone:
build_portable.bat nuitka
```

A pasta final pronta para copiar para pen-drive ou rede é gerada em `dist_portable\VozIn_Portable\`.
