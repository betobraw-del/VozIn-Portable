"""
sgs_api_client.py — Cliente Assíncrono da API Pública do SGS (TCE-PE) para Pauta do CG 2.

Endpoint oficial:
    GET {baseUrl}/api/public/sgs/consulta/processo-atual-pauta
        ?tipoColegiado={colegiado}&dataSessao={data}

Características:
- Execução 100% assíncrona via ``QThread`` (nunca bloqueia a thread da interface gráfica).
- Suporte automático a ``httpx``, ``requests`` ou fallback nativo ``urllib.request``.
- Tratamento rigoroso de respostas:
  * HTTP 200 com JSON válido -> extrai ``numeroProcesso``, ``modalidade``, ``tipoProcesso``,
    ``unidadeJurisdicionada``, ``exercicio`` e ``relator``, formatando texto rico para o CG 2.
  * HTTP 200 com corpo vazio -> mantém estado limpo sem erro (sem processo/sessão no momento).
  * HTTP 400 / 500 ou timeout -> emite sinal de alerta discreto para a barra de status.
- Mapeamento automático de Cena do PlenárioTV Core -> ``tipoColegiado`` (``1ª Câmara``, ``2ª Câmara``, ``Pleno``).
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date
from typing import Any, Dict, Optional

logger = logging.getLogger("vozin.sgs_api")

DEFAULT_SGS_BASE_URL = "https://sistemasdesenv.tce.pe/meutceservice"
SGS_ENDPOINT_PATH = "/api/public/sgs/consulta/processo-atual-pauta"

# Mapeamento canônico das Cenas do PlenárioTV Core para o parâmetro tipoColegiado da API SGS
SCENE_TO_COLEGIADO: Dict[str, str] = {
    "1ª Câmara": "1ª Câmara",
    "1a Câmara": "1ª Câmara",
    "Primeira Câmara": "1ª Câmara",
    "2ª Câmara": "2ª Câmara",
    "2a Câmara": "2ª Câmara",
    "Segunda Câmara": "2ª Câmara",
    "Pleno": "Pleno",
    "Tribunal Pleno": "Pleno",
}


def map_scene_to_colegiado(scene_name: str) -> str:
    """Mapeia o nome da Cena selecionada no PlenárioTV Core para ``tipoColegiado`` aceito pelo SGS."""
    cleaned = (scene_name or "").strip()
    if cleaned in SCENE_TO_COLEGIADO:
        return SCENE_TO_COLEGIADO[cleaned]
    low = cleaned.lower()
    if "1" in low or "primeira" in low:
        return "1ª Câmara"
    if "2" in low or "segunda" in low:
        return "2ª Câmara"
    if "pleno" in low:
        return "Pleno"
    return cleaned or "Pleno"


@dataclass
class ProcessoPauta:
    """Modelo estruturado do processo atualmente em julgamento retornado pelo SGS."""

    numero_processo: str = ""
    modalidade: str = ""
    tipo_processo: str = ""
    unidade_jurisdicionada: str = ""
    exercicio: str = ""
    relator: str = ""
    raw: Optional[Dict[str, Any]] = None

    @classmethod
    def from_json(cls, data: Dict[str, Any]) -> "ProcessoPauta":
        def _clean(key: str) -> str:
            val = data.get(key)
            if val is None:
                return ""
            return str(val).strip()

        return cls(
            numero_processo=_clean("numeroProcesso"),
            modalidade=_clean("modalidade"),
            tipo_processo=_clean("tipoProcesso"),
            unidade_jurisdicionada=_clean("unidadeJurisdicionada"),
            exercicio=_clean("exercicio"),
            relator=_clean("relator"),
            raw=data,
        )

    def format_for_cg2(self, max_chars_per_line: int = 85) -> str:
        """
        Formata os campos do processo em duas/três linhas limpas para exibição no CG 2
        (com suporte a formatação mista via tags ``<b>``).
        """
        header_parts = []
        if self.numero_processo:
            header_parts.append(f"<b>PROC. {self.numero_processo}</b>")
        if self.tipo_processo:
            header_parts.append(self.tipo_processo)
        if self.modalidade:
            header_parts.append(f"({self.modalidade})")
        line1 = " — ".join(header_parts) if header_parts else ""

        detail_parts = []
        if self.unidade_jurisdicionada:
            detail_parts.append(self.unidade_jurisdicionada)
        if self.exercicio:
            detail_parts.append(f"Exercício: {self.exercicio}")
        if self.relator:
            detail_parts.append(f"<b>Relator:</b> {self.relator}")
        line2 = " | ".join(detail_parts)

        lines = [ln for ln in (line1, line2) if ln]
        if max_chars_per_line > 0:
            wrapped = []
            for ln in lines:
                wrapped.extend(wrap_preserving_tags(ln, max_chars_per_line))
            return "\n".join(wrapped)
        return "\n".join(lines)

    def format_plain_text(self) -> str:
        """Versão texto simples (sem tags HTML) para preenchimento fácil na caixa de edição."""
        header_parts = []
        if self.numero_processo:
            header_parts.append(f"PROC. {self.numero_processo}")
        if self.tipo_processo:
            header_parts.append(self.tipo_processo)
        if self.modalidade:
            header_parts.append(f"({self.modalidade})")
        line1 = " — ".join(header_parts)

        detail_parts = []
        if self.unidade_jurisdicionada:
            detail_parts.append(self.unidade_jurisdicionada)
        if self.exercicio:
            detail_parts.append(f"Exercício: {self.exercicio}")
        if self.relator:
            detail_parts.append(f"Relator: {self.relator}")
        line2 = " | ".join(detail_parts)

        return "\n".join([ln for ln in (line1, line2) if ln])


def wrap_preserving_tags(text: str, max_len: int) -> list[str]:
    """Quebra linhas respeitando limite visual aproximado de caracteres sem cortar palavras."""
    if max_len <= 0 or len(text) <= max_len:
        return [text]
    words = text.split(" ")
    lines: list[str] = []
    current = ""
    for w in words:
        candidate = f"{current} {w}".strip() if current else w
        # Estima comprimento visível ignorando tags simples <b>, </b>, <i>, </i>, <s>, </s>
        visible_len = (
            len(candidate)
            - candidate.count("<b>") * 3
            - candidate.count("</b>") * 4
            - candidate.count("<i>") * 3
            - candidate.count("</i>") * 4
            - candidate.count("<s>") * 3
            - candidate.count("</s>") * 4
        )
        if visible_len <= max_len or not current:
            current = candidate
        else:
            lines.append(current)
            current = w
    if current:
        lines.append(current)
    return lines


@dataclass
class SgsQueryResult:
    """Resultado normalizado de uma consulta síncrona ou assíncrona ao SGS."""

    status: str  # "ok" | "empty" | "error"
    http_status: int = 0
    processo: Optional[ProcessoPauta] = None
    message: str = ""


def build_sgs_url(base_url: str, tipo_colegiado: str, data_sessao: Optional[str] = None) -> str:
    """Monta a URL completa do endpoint SGS com query parameters devidamente codificados."""
    base = (base_url or DEFAULT_SGS_BASE_URL).strip().rstrip("/")
    colegiado = map_scene_to_colegiado(tipo_colegiado)
    sessao = (data_sessao or date.today().isoformat()).strip()
    query = urllib.parse.urlencode(
        {"tipoColegiado": colegiado, "dataSessao": sessao},
        quote_via=urllib.parse.quote,
    )
    return f"{base}{SGS_ENDPOINT_PATH}?{query}"


def fetch_processo_atual_sync(
    base_url: str = DEFAULT_SGS_BASE_URL,
    tipo_colegiado: str = "Pleno",
    data_sessao: Optional[str] = None,
    timeout_sec: float = 6.0,
) -> SgsQueryResult:
    """
    Executa a requisição HTTP GET ao SGS utilizando ``httpx`` (preferencial),
    ``requests`` ou fallback padrão ``urllib.request``.
    """
    url = build_sgs_url(base_url, tipo_colegiado, data_sessao)
    headers = {
        "Accept": "application/json, text/plain, */*",
        "User-Agent": "PlenarioTV-Core-TCE-PE/2.1",
    }

    status_code = 0
    body_text = ""

    # 1) Tenta httpx (moderno, suporte HTTP/2 e timeouts granulares)
    try:
        import httpx  # type: ignore

        with httpx.Client(timeout=timeout_sec, follow_redirects=True) as client:
            resp = client.get(url, headers=headers)
            status_code = resp.status_code
            body_text = resp.text or ""
    except ImportError:
        # 2) Tenta requests
        try:
            import requests  # type: ignore

            resp = requests.get(url, headers=headers, timeout=timeout_sec)
            status_code = resp.status_code
            body_text = resp.text or ""
        except ImportError:
            # 3) Fallback stdlib urllib.request (zero dependência externa)
            req = urllib.request.Request(url, headers=headers, method="GET")
            try:
                with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                    status_code = int(getattr(resp, "status", 200))
                    raw_bytes = resp.read()
                    body_text = raw_bytes.decode("utf-8", errors="replace")
            except urllib.error.HTTPError as http_err:
                status_code = int(http_err.code)
                try:
                    body_text = http_err.read().decode("utf-8", errors="replace")
                except Exception:
                    body_text = ""
            except urllib.error.URLError as url_err:
                return SgsQueryResult(
                    status="error",
                    http_status=0,
                    message=f"SGS indisponível/timeout: {url_err.reason}",
                )
            except TimeoutError:
                return SgsQueryResult(
                    status="error",
                    http_status=0,
                    message="Timeout ao consultar API SGS.",
                )
        except Exception as exc:
            return SgsQueryResult(
                status="error",
                http_status=0,
                message=f"Erro de conexão com API SGS: {exc}",
            )
    except Exception as exc:
        return SgsQueryResult(
            status="error",
            http_status=0,
            message=f"Erro de conexão com API SGS: {exc}",
        )

    # Interpretação dos códigos HTTP conforme especificação TCE-PE
    if status_code == 200:
        trimmed = body_text.strip()
        if not trimmed or trimmed.lower() == "null":
            return SgsQueryResult(
                status="empty",
                http_status=200,
                processo=None,
                message="Nenhum processo em pauta no momento (HTTP 200 vazio).",
            )
        try:
            payload = json.loads(trimmed)
        except json.JSONDecodeError as exc:
            return SgsQueryResult(
                status="error",
                http_status=200,
                message=f"Resposta JSON inválida do SGS: {exc}",
            )

        if not payload or not isinstance(payload, dict):
            return SgsQueryResult(
                status="empty",
                http_status=200,
                processo=None,
                message="Nenhum processo em pauta no momento.",
            )

        proc = ProcessoPauta.from_json(payload)
        return SgsQueryResult(
            status="ok",
            http_status=200,
            processo=proc,
            message=f"Processo {proc.numero_processo or 'atual'} sincronizado via SGS.",
        )

    if 400 <= status_code < 500:
        return SgsQueryResult(
            status="error",
            http_status=status_code,
            message=f"SGS retornou HTTP {status_code} (verifique Colegiado/Data).",
        )

    if status_code >= 500:
        return SgsQueryResult(
            status="error",
            http_status=status_code,
            message=f"Erro interno no servidor SGS (HTTP {status_code}).",
        )

    return SgsQueryResult(
        status="error",
        http_status=status_code,
        message=f"Resposta inesperada do SGS (HTTP {status_code}).",
    )


# =============================================================================
# Worker Assíncrono PySide6 (QThread) — Não bloqueia a Interface Gráfica
# =============================================================================

try:
    from PySide6.QtCore import QObject, QThread, Signal

    class SgsFetchWorker(QThread):
        """
        Thread Qt dedicada para consultar a API Pública do SGS sem bloquear a UI.

        Sinais:
        - ``processo_recebido(object)``: emite instância ``ProcessoPauta`` quando HTTP 200 + JSON.
        - ``sem_processo(str)``: emite mensagem limpa quando HTTP 200 com corpo vazio.
        - ``erro_requisicao(str)``: emite alerta discreto em caso de HTTP 400/500 ou timeout.
        """

        processo_recebido = Signal(object)
        sem_processo = Signal(str)
        erro_requisicao = Signal(str)

        def __init__(
            self,
            base_url: str,
            tipo_colegiado: str,
            data_sessao: str,
            timeout_sec: float = 6.0,
            parent: Optional[QObject] = None,
        ) -> None:
            super().__init__(parent)
            self.base_url = base_url
            self.tipo_colegiado = tipo_colegiado
            self.data_sessao = data_sessao
            self.timeout_sec = timeout_sec

        def run(self) -> None:
            result = fetch_processo_atual_sync(
                base_url=self.base_url,
                tipo_colegiado=self.tipo_colegiado,
                data_sessao=self.data_sessao,
                timeout_sec=self.timeout_sec,
            )
            if result.status == "ok" and result.processo is not None:
                self.processo_recebido.emit(result.processo)
            elif result.status == "empty":
                self.sem_processo.emit(result.message)
            else:
                self.erro_requisicao.emit(result.message)

except ImportError:
    # Permite importar e testar toda a lógica HTTP do módulo sem PySide6 instalado
    SgsFetchWorker = None  # type: ignore
