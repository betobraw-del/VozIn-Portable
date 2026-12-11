"""
vozin.portable — Resolução 100% Portable de Caminhos, Configurações JSON e Prioridade de Processo.

Garante que nenhuma configuração seja gravada no Registro do Windows ou em %APPDATA%,
mantendo todos os arquivos relativos ao diretório do executável (Nuitka / PyInstaller --onedir)
ou ao diretório de trabalho atual em modo de desenvolvimento.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any, Dict

logger = logging.getLogger("vozin.portable")


def is_frozen() -> bool:
    """Retorna True quando executado como binário empacotado (PyInstaller ou Nuitka)."""
    return bool(getattr(sys, "frozen", False) or "__compiled__" in globals())


def get_base_dir() -> Path:
    """
    Resolve o diretório raiz portable da suíte PlenárioTV.

    - Quando congelado (Nuitka / PyInstaller --onedir): ``os.path.dirname(sys.executable)``
      (se a pasta ``./config`` existir no diretório pai — útil quando Core e Cliente compartilham
      uma mesma pasta raiz portable — adota o pai automaticamente).
    - Em modo de desenvolvimento: ``os.path.abspath(".")``.
    """
    if is_frozen():
        exe_dir = Path(os.path.dirname(os.path.abspath(sys.executable)))
        # Suporte a layout unificado (dist/PlenarioTV_Core/PlenarioTV_Core.exe + dist/config/)
        if not (exe_dir / "config").exists() and (exe_dir.parent / "config").exists():
            return exe_dir.parent
        return exe_dir
    dev_cwd = Path(os.path.abspath("."))
    if (dev_cwd / "config").exists() or (dev_cwd / "assets").exists():
        return dev_cwd
    # Fallback seguro se invocado de fora da pasta PlenarioTV_Portable em desenvolvimento
    pkg_root = Path(__file__).resolve().parent.parent
    if (pkg_root / "config").exists():
        return pkg_root
    return dev_cwd


def get_config_dir() -> Path:
    """Retorna e garante a existência da subpasta relativa ``./config``."""
    cfg_dir = get_base_dir() / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    return cfg_dir


def get_assets_dir() -> Path:
    """Retorna e garante a existência da subpasta relativa ``./assets``."""
    assets_dir = get_base_dir() / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    return assets_dir


def get_config_path(filename: str) -> Path:
    """Retorna caminho absoluto para um arquivo dentro de ``./config/``."""
    return get_config_dir() / filename


def get_asset_path(relative_or_abs: str) -> Path:
    """
    Resolve caminhos de mídia de forma portable.
    Se o caminho salvo for relativo (ex: ``assets/mic_on.png`` ou ``mic_on.png``),
    resolve em relação ao diretório base portable.
    """
    if not relative_or_abs:
        return get_assets_dir()
    p = Path(relative_or_abs)
    if p.is_absolute():
        return p
    candidate_base = get_base_dir() / p
    if candidate_base.exists():
        return candidate_base
    return get_assets_dir() / p


def make_portable_path(path_str: str) -> str:
    """Converte um caminho absoluto dentro do diretório portable em caminho relativo POSIX."""
    if not path_str:
        return ""
    try:
        rel = Path(path_str).resolve().relative_to(get_base_dir().resolve())
        return rel.as_posix()
    except ValueError:
        return path_str


def deep_merge(defaults: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """Mescla recursivamente dicionários de configuração preservando novas chaves padrão."""
    result = copy.deepcopy(defaults)
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def load_json_config(filename: str, defaults: Dict[str, Any]) -> Dict[str, Any]:
    """
    Carrega um arquivo JSON de ``./config/`` mesclando com os padrões.
    Se não existir, cria o arquivo padrão automaticamente.
    """
    path = get_config_path(filename)
    if not path.exists():
        save_json_config(filename, defaults)
        return copy.deepcopy(defaults)
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError("JSON raiz não é um objeto.")
        return deep_merge(defaults, data)
    except Exception as exc:
        logger.warning("Falha ao ler %s (%s). Aplicando padrões.", path, exc)
        return copy.deepcopy(defaults)


def save_json_config(filename: str, data: Dict[str, Any]) -> Path:
    """Salva configuração JSON de forma atômica (arquivo temporário + replace) em ``./config/``."""
    path = get_config_path(filename)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)
    return path


def elevate_process_priority() -> bool:
    """
    Eleva a prioridade do processo para ``psutil.HIGH_PRIORITY_CLASS`` no Windows.
    Seguro e sem falhas caso ``psutil`` não esteja instalado ou em ambiente não-Windows.
    """
    try:
        import psutil  # type: ignore

        proc = psutil.Process(os.getpid())
        if sys.platform == "win32":
            proc.nice(psutil.HIGH_PRIORITY_CLASS)
            logger.info("Prioridade do processo elevada para HIGH_PRIORITY_CLASS (PID=%d).", os.getpid())
            return True
        else:
            # Em sistemas POSIX, evita erro de permissão se não for root
            try:
                proc.nice(-5)
                return True
            except Exception:
                return False
    except Exception as exc:
        logger.debug("Não foi possível elevar prioridade do processo: %s", exc)
        return False


def configure_logging(app_name: str, level: int = logging.INFO) -> logging.Logger:
    """Configura logging estruturado gravando opcionalmente em ``./config/logs/`` (100% portable)."""
    log_dir = get_base_dir() / "config" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / f"{app_name}.log"

    root_logger = logging.getLogger()
    if not root_logger.handlers:
        fmt = logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%H:%M:%S",
        )
        stream_handler = logging.StreamHandler(sys.stdout)
        stream_handler.setFormatter(fmt)
        root_logger.addHandler(stream_handler)

        try:
            file_handler = logging.FileHandler(log_file, encoding="utf-8")
            file_handler.setFormatter(fmt)
            root_logger.addHandler(file_handler)
        except Exception:
            pass

    root_logger.setLevel(level)
    return logging.getLogger(app_name)
