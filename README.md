# PlenárioTV — Suíte Portable Broadcast (TCE-PE)

Suíte **100% Portable** (sem instalação e sem escrita no Registro do Windows) composta pelo **PlenárioTV Core** (Servidor Central / Mesa de Corte & CG Studio) e pelo **PlenárioTV Cliente** (Terminal de Bancada / Moeda Flutuante & Retorno de Vídeo), com automação de áudio (Behringer XR16 via OSC), captura nativa de câmeras via **PySide6.QtMultimedia** (`QCamera` + `QVideoSink`), corte automático em baixíssima latência (`< 100ms` via *Warm Stream*) e integração nativa à API Pública do SGS (TCE-PE).

## Principais Recursos

- **Captura Nativa via `PySide6.QtMultimedia`:** Enumeração por nome real (`QMediaDevices.videoInputs()` / `device.description()`) e captura por `QCamera` + `QMediaCaptureSession` + `QVideoSink` (`QImage.Format_RGB888`), eliminando telas pretas de DirectShow/MSMF em webcams USB como **Logitech BRIO** e **HP HD Camera**.
- **2 Slots Independentes de Imagem PNG com Canal Alfa:** Sobreposição de QR Codes, avisos ou selos informativos com seleção de arquivo `.png`, controle liga/desliga individual na tela, posição `(X, Y)`, escala (`%`), opacidade e arraste direto no Monitor de Programa.
- **GC Seletor de Órgão Colegiado (`1ª Câmara`, `2ª Câmara` e `Pleno`):** Seletor rápido com botão liga/desliga no vídeo e personalização independente por opção (texto, fonte, tamanho, cor, fundo sólido/faixa PNG/opacidade e posição `X, Y`), salvos no `core_config.json`.
- **Atalho Global Seguro (`RegisterHotKey`):** Controle de microfone via API nativa do Windows sem `pynput`, `keyboard` ou hooks `WH_KEYBOARD_LL` (zero falsos positivos de antivírus).

## Estrutura Portable

```text
PlenarioTV_Portable/
├── VozInCore.py            # PlenárioTV Core — Servidor Central / Mesa de Corte & CG Studio
├── VozInPonto.py           # PlenárioTV Cliente — Terminal de Bancada / Moeda Flutuante & Retorno
├── sgs_api_client.py       # Cliente Assíncrono (QThread) da API Pública SGS (TCE-PE)
├── build_portable.bat      # Build automatizado -> PlenarioTV_Core.exe & PlenarioTV_Cliente.exe
├── requirements.txt        # Dependências Python (PySide6, OpenCV para resize/JPEG, etc.)
├── config/
│   ├── core_config.json    # Configurações de Cenas, CGs, Colegiado, PNGs, Canais, XR16, PTZ e Saídas
│   └── ponto_config.json   # Configurações do Cliente (Canal, Câmera QtMultimedia, Atalho RegisterHotKey)
├── assets/
│   ├── mic_on.png          # Ícone da Moeda Flutuante (Microfone Ligado)
│   ├── mic_off.png         # Ícone da Moeda Flutuante (Microfone Mudo)
│   ├── selo_tcepe.png      # Selo institucional padrão
│   ├── cg1_bar.png         # Arte PNG de fundo do CG 1 (Julgador)
│   └── cg2_bar.png         # Arte PNG de fundo do CG 2 (Pauta Geral)
└── vozin/                  # Pacote interno Python (mantido para compatibilidade de imports)
    ├── portable.py         # Resolução de caminhos portables e psutil.HIGH_PRIORITY_CLASS
    ├── theme.py            # Tema Broadcast Dark UI (PySide6 / Qt6)
    ├── win32_native.py     # RegisterHotKey (zero falsos positivos AV) + WM_WTSSESSION_CHANGE
    ├── osc_xr16.py         # Cliente OSC 1.0 nativo para Behringer XR16 (UDP 10024)
    ├── channel_model.py    # Ordenação dinâmica do plenário, Fila de Palavra e Auto-Switch
    ├── network.py          # Discovery (5000), Controle (5001), Failover (5002), Vídeo (5003/5004), Áudio (5005)
    ├── overlay_engine.py   # Compositor CG 8 camadas (CG1, CG2, Colegiado, Selo, PNG 1/2, Relógio, Cronômetro)
    └── video_pipeline.py   # Captura nativa QtMultimedia, PTZ/Cor, Loopback WASAPI, VirtualCam, MJPEG/RTSP/NDI
```

## Mapa de Portas de Rede (LAN)

| Porta | Protocolo | Função |
| --- | --- | --- |
| `10024` | UDP (OSC) | Comunicação com Mesa Behringer XR16 (`/xinfo`, `/xremote`, `/ch/01..11/mix/on`, `/meters/1`) |
| `5000` | UDP Broadcast | Auto-Discovery contínuo do **PlenárioTV Cliente** (`ONDE_ESTA_O_SERVIDOR`) |
| `5001` | UDP (JSON) | Comandos e sincronização de estado (`MIC_TOGGLE`, `FLOOR_TOGGLE`, `STATE_UPDATE`) |
| `5002` | UDP Broadcast | Heartbeat & Failover `Principal` ↔ `Colab` (takeover automático > 2s) |
| `5003` | UDP Fragmentado | Ingestão de vídeo (*Warm Stream* / *Live Stream*) **PlenárioTV Cliente** → **PlenárioTV Core** |
| `5004` | UDP Fragmentado | Retorno de vídeo do Programa **PlenárioTV Core** → **PlenárioTV Cliente** |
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

A pasta final pronta para copiar para pen-drive ou rede é gerada em `dist_portable\PlenarioTV_Portable\` contendo **`PlenarioTV_Core.exe`** e **`PlenarioTV_Cliente.exe`**.
