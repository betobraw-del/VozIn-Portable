"""
vozin.win32_native — Integração Nativa e Segura com a API do Windows (ctypes).

Recursos implementados SEM falsos positivos de antivírus:
1. Atalho Global de Microfone via ``user32.RegisterHotKey`` (WM_HOTKEY = 0x0312).
   ZERO uso de hooks de teclado globais (WH_KEYBOARD_LL), pynput ou biblioteca keyboard.
2. Monitoramento de bloqueio / troca de conta via ``wtsapi32.WTSRegisterSessionNotification``
   (WM_WTSSESSION_CHANGE = 0x02B1 -> WTS_SESSION_LOCK / WTS_SESSION_UNLOCK) para liberar
   dispositivos USB de webcam com segurança.
3. Enumeração de janelas abertas (``EnumWindows``) para captura de janela específica no PlenárioTV Cliente.
"""

from __future__ import annotations

import ctypes
import logging
import sys
from typing import Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("vozin.win32_native")

# Constantes Win32 de Mensagens
WM_HOTKEY = 0x0312
WM_WTSSESSION_CHANGE = 0x02B1

# Modificadores RegisterHotKey
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000  # Impede disparos repetidos ao segurar a tecla

# Eventos WTS Session Change
NOTIFY_FOR_THIS_SESSION = 0
WTS_CONSOLE_CONNECT = 0x1
WTS_CONSOLE_DISCONNECT = 0x2
WTS_REMOTE_CONNECT = 0x3
WTS_REMOTE_DISCONNECT = 0x4
WTS_SESSION_LOGON = 0x5
WTS_SESSION_LOGOFF = 0x6
WTS_SESSION_LOCK = 0x7
WTS_SESSION_UNLOCK = 0x8

# Tabela de Virtual-Key Codes (VK_*) mais comuns para configuração em JSON
VK_MAP: Dict[str, int] = {
    "page_down": 0x22,
    "pagedown": 0x22,
    "pgdn": 0x22,
    "vk_next": 0x22,
    "next": 0x22,
    "page_up": 0x21,
    "pageup": 0x21,
    "pgup": 0x21,
    "vk_prior": 0x21,
    "pause": 0x13,
    "vk_pause": 0x13,
    "scroll_lock": 0x91,
    "scrolllock": 0x91,
    "vk_scroll": 0x91,
    "insert": 0x2D,
    "home": 0x24,
    "end": 0x23,
    "space": 0x20,
    "f1": 0x70,
    "f2": 0x71,
    "f3": 0x72,
    "f4": 0x73,
    "f5": 0x74,
    "f6": 0x75,
    "f7": 0x76,
    "f8": 0x77,
    "f9": 0x78,
    "f10": 0x79,
    "f11": 0x7A,
    "f12": 0x7B,
    "numpad0": 0x60,
    "numpad1": 0x61,
    "numpad2": 0x62,
    "numpad3": 0x63,
    "numpad4": 0x64,
    "numpad5": 0x65,
    "numpad6": 0x66,
    "numpad7": 0x67,
    "numpad8": 0x68,
    "numpad9": 0x69,
}

MOD_MAP: Dict[str, int] = {
    "ctrl": MOD_CONTROL,
    "control": MOD_CONTROL,
    "alt": MOD_ALT,
    "shift": MOD_SHIFT,
    "win": MOD_WIN,
    "super": MOD_WIN,
}


def parse_hotkey_spec(spec: str) -> Tuple[int, int]:
    """
    Converte uma especificação textual de atalho (ex: ``'page_down'``, ``'VK_NEXT'``,
    ``'ctrl+shift+m'``, ``'f9'``) em uma tupla ``(modifiers, vk_code)`` pronta para
    ``ctypes.windll.user32.RegisterHotKey``.

    Sempre aplica ``MOD_NOREPEAT`` para evitar alternâncias repetidas acidentais.
    """
    raw = (spec or "page_down").strip().lower()
    tokens = [t.strip() for t in raw.replace(" ", "").split("+") if t.strip()]
    if not tokens:
        return (MOD_NOREPEAT, VK_MAP["page_down"])

    modifiers = MOD_NOREPEAT
    vk_code = VK_MAP["page_down"]

    for token in tokens:
        if token in MOD_MAP:
            modifiers |= MOD_MAP[token]
        elif token in VK_MAP:
            vk_code = VK_MAP[token]
        elif token.startswith("0x"):
            try:
                vk_code = int(token, 16)
            except ValueError:
                pass
        elif len(token) == 1 and token.isalnum():
            vk_code = ord(token.upper())

    return (modifiers, vk_code)


if sys.platform == "win32":
    from ctypes import wintypes

    class _MSG(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("message", wintypes.UINT),
            ("wParam", wintypes.WPARAM),
            ("lParam", wintypes.LPARAM),
            ("time", wintypes.DWORD),
            ("pt", wintypes.POINT),
        ]
else:
    _MSG = None


class Win32NativeBridge:
    """
    Gerencia registro nativo de HotKey (``RegisterHotKey``) e notificações de sessão
    do Windows (``WTSRegisterSessionNotification``) integrando-se diretamente ao loop de
    eventos do PySide6 via ``QAbstractNativeEventFilter``.
    """

    def __init__(
        self,
        hotkey_id: int = 1001,
        on_hotkey: Optional[Callable[[], None]] = None,
        on_session_lock: Optional[Callable[[], None]] = None,
        on_session_unlock: Optional[Callable[[], None]] = None,
    ) -> None:
        self.hotkey_id = hotkey_id
        self.on_hotkey = on_hotkey
        self.on_session_lock = on_session_lock
        self.on_session_unlock = on_session_unlock

        self._hwnd: Optional[int] = None
        self._hotkey_registered: bool = False
        self._wts_registered: bool = False
        self._qt_filter = None
        self._current_spec: str = ""

    def attach_to_app(self, app, hwnd: int, hotkey_spec: Optional[str] = None, watch_session: bool = True) -> None:
        """Instala filtro de eventos nativos no QApplication e registra HotKey / WTS."""
        if sys.platform != "win32":
            logger.info("Win32NativeBridge: ambiente não-Windows (%s); operando em modo no-op.", sys.platform)
            return

        from PySide6.QtCore import QAbstractNativeEventFilter

        bridge = self

        class _NativeEventFilter(QAbstractNativeEventFilter):
            def nativeEventFilter(self, eventType, message):
                try:
                    if eventType in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
                        msg = _MSG.from_address(int(message))
                        if msg.message == WM_HOTKEY and msg.wParam == bridge.hotkey_id:
                            if bridge.on_hotkey:
                                bridge.on_hotkey()
                            return True, 0
                        if msg.message == WM_WTSSESSION_CHANGE:
                            event_code = int(msg.wParam)
                            if event_code in (WTS_SESSION_LOCK, WTS_CONSOLE_DISCONNECT, WTS_SESSION_LOGOFF):
                                logger.info("Sessão Windows bloqueada/desconectada (0x%X).", event_code)
                                if bridge.on_session_lock:
                                    bridge.on_session_lock()
                            elif event_code in (WTS_SESSION_UNLOCK, WTS_CONSOLE_CONNECT, WTS_SESSION_LOGON):
                                logger.info("Sessão Windows desbloqueada/conectada (0x%X).", event_code)
                                if bridge.on_session_unlock:
                                    bridge.on_session_unlock()
                except Exception as exc:
                    logger.debug("Erro no nativeEventFilter: %s", exc)
                return False, 0

        self._hwnd = int(hwnd)
        self._qt_filter = _NativeEventFilter()
        app.installNativeEventFilter(self._qt_filter)

        if hotkey_spec:
            self.register_hotkey(hotkey_spec)
        if watch_session:
            self.register_session_watch()

    def register_hotkey(self, hotkey_spec: str) -> bool:
        """Registra (ou re-registra) o atalho global exclusivamente via ``user32.RegisterHotKey``."""
        if sys.platform != "win32" or self._hwnd is None:
            return False

        self.unregister_hotkey()
        modifiers, vk_code = parse_hotkey_spec(hotkey_spec)
        ok = bool(ctypes.windll.user32.RegisterHotKey(self._hwnd, self.hotkey_id, modifiers, vk_code))
        if ok:
            self._hotkey_registered = True
            self._current_spec = hotkey_spec
            logger.info(
                "Atalho global registrado via RegisterHotKey: '%s' (mod=0x%X, vk=0x%X).",
                hotkey_spec,
                modifiers,
                vk_code,
            )
        else:
            err = ctypes.GetLastError()
            logger.warning(
                "Falha ao registrar RegisterHotKey '%s' (mod=0x%X, vk=0x%X, WinErr=%d).",
                hotkey_spec,
                modifiers,
                vk_code,
                err,
            )
        return ok

    def unregister_hotkey(self) -> None:
        """Remove o registro do atalho global do Windows."""
        if sys.platform == "win32" and self._hotkey_registered and self._hwnd is not None:
            try:
                ctypes.windll.user32.UnregisterHotKey(self._hwnd, self.hotkey_id)
            except Exception:
                pass
            self._hotkey_registered = False

    def register_session_watch(self) -> bool:
        """Registra a janela para receber ``WM_WTSSESSION_CHANGE`` ao bloquear/trocar conta."""
        if sys.platform != "win32" or self._hwnd is None or self._wts_registered:
            return False
        try:
            ok = bool(
                ctypes.windll.wtsapi32.WTSRegisterSessionNotification(
                    self._hwnd, NOTIFY_FOR_THIS_SESSION
                )
            )
            self._wts_registered = ok
            if ok:
                logger.info("Monitoramento WM_WTSSESSION_CHANGE ativado (HWND=%d).", self._hwnd)
            return ok
        except Exception as exc:
            logger.warning("Falha ao ativar WTSRegisterSessionNotification: %s", exc)
            return False

    def cleanup(self, app=None) -> None:
        """Libera HotKey, notificação WTS e remove filtro nativo ao encerrar o aplicativo."""
        self.unregister_hotkey()
        if sys.platform == "win32" and self._wts_registered and self._hwnd is not None:
            try:
                ctypes.windll.wtsapi32.WTSUnRegisterSessionNotification(self._hwnd)
            except Exception:
                pass
            self._wts_registered = False
        if app is not None and self._qt_filter is not None:
            try:
                app.removeNativeEventFilter(self._qt_filter)
            except Exception:
                pass
            self._qt_filter = None


def list_visible_windows() -> List[Tuple[int, str]]:
    """
    Lista janelas visíveis no Windows (HWND, Título) para o seletor de captura de janela
    específica no PlenárioTV Cliente. Em não-Windows retorna lista vazia.
    """
    if sys.platform != "win32":
        return []

    results: List[Tuple[int, str]] = []
    user32 = ctypes.windll.user32

    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def _callback(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd):
            length = user32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                title = buf.value.strip()
                if title and title not in ("Program Manager", "Default IME", "MSCTFIME UI"):
                    results.append((int(hwnd), title))
        return True

    try:
        user32.EnumWindows(WNDENUMPROC(_callback), 0)
    except Exception as exc:
        logger.debug("Erro ao enumerar janelas: %s", exc)
    return results


def get_window_rect(hwnd: int) -> Optional[Tuple[int, int, int, int]]:
    """Retorna retângulo ``(left, top, width, height)`` de uma janela Windows pelo HWND."""
    if sys.platform != "win32" or not hwnd:
        return None
    try:
        rect = ctypes.wintypes.RECT()
        if ctypes.windll.user32.GetWindowRect(int(hwnd), ctypes.byref(rect)):
            w = max(1, rect.right - rect.left)
            h = max(1, rect.bottom - rect.top)
            return (int(rect.left), int(rect.top), w, h)
    except Exception:
        pass
    return None
