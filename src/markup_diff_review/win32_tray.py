"""MicrosoftのWin32仕様に基づき、Unicode通知領域と所有資源を管理する。

pystrayの実装を流用せず、OS提供APIと同梱ICOだけを使用する。
構造体とAPI宣言の根拠はdocs/design/decisions/0001-windows-tray.adocに記録する。
"""

from __future__ import annotations

from collections.abc import Callable
import ctypes
import os
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
from typing import Any

from markup_diff_review.localization import N_, translate
from markup_diff_review.logging_config import get_logger

LOGGER = get_logger(__name__)
TRAY_ICON = Path(__file__).parent / "static" / "tray.ico"
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_CONTEXTMENU = 0x007B
WM_TIMER = 0x0113
WM_TRAY = 0x8001
WM_STOP = 0x8002
NIN_SELECT = 0x0400
NIN_KEYSELECT = 0x0401
NIM_ADD = 0
NIM_DELETE = 2
NIM_SETFOCUS = 3
NIM_SETVERSION = 4

MENU_ITEMS = ((1, N_("Web UIを開く")), (2, N_("ログを開く")), (3, N_("終了")))

# WindowsはLLP64である。Unix上のc_longをWindowsのLONG/DWORDとして使わない。
UINT = ctypes.c_uint32
INT = ctypes.c_int32
HANDLE = ctypes.c_void_p
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t
# CFUNCTYPEのfallbackは非WindowsのAPI境界テスト用。DLL読込はWindowsに限定する。
WNDPROC = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)(
    LPARAM, HANDLE, UINT, WPARAM, LPARAM
)


class Point(ctypes.Structure):
    """Win32 POINTの符号付き32bit座標を保持する。"""

    _fields_ = [("x", INT), ("y", INT)]


class Message(ctypes.Structure):
    """Win32 MSGのpointer幅と末尾のlPrivateを保持する。"""

    _fields_ = [
        ("hwnd", HANDLE),
        ("message", UINT),
        ("wParam", WPARAM),
        ("lParam", LPARAM),
        ("time", UINT),
        ("pt", Point),
        ("lPrivate", UINT),
    ]


class Guid(ctypes.Structure):
    """NOTIFYICONDATAWに含まれる16byte GUIDを定義する。"""

    _fields_ = [
        ("Data1", UINT),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class NotifyIconData(ctypes.Structure):
    """Windowsの完全なNOTIFYICONDATAWレイアウトを保持する。"""

    _fields_ = [
        ("cbSize", UINT),
        ("hWnd", HANDLE),
        ("uID", UINT),
        ("uFlags", UINT),
        ("uCallbackMessage", UINT),
        ("hIcon", HANDLE),
        ("szTip", ctypes.c_wchar * 128),
        ("dwState", UINT),
        ("dwStateMask", UINT),
        ("szInfo", ctypes.c_wchar * 256),
        # uTimeout/uVersionのunionは同じUINT幅。通知version側だけを使用する。
        ("uVersion", UINT),
        ("szInfoTitle", ctypes.c_wchar * 64),
        ("dwInfoFlags", UINT),
        ("guidItem", Guid),
        ("hBalloonIcon", HANDLE),
    ]


class WindowClass(ctypes.Structure):
    """Win32 WNDCLASSEXWとcallbackの正しい呼出規約を定義する。"""

    _fields_ = [
        ("cbSize", UINT),
        ("style", UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", INT),
        ("cbWndExtra", INT),
        ("hInstance", HANDLE),
        ("hIcon", HANDLE),
        ("hCursor", HANDLE),
        ("hbrBackground", HANDLE),
        ("lpszMenuName", ctypes.c_wchar_p),
        ("lpszClassName", ctypes.c_wchar_p),
        ("hIconSm", HANDLE),
    ]


def _load_win32_api() -> Any:
    """System32のDLLだけを読み込み、全使用APIのABIを宣言する。

    Returns:
        引数・戻り値を宣言済みのWin32関数群。
    """
    if sys.platform != "win32":
        raise RuntimeError("Win32タスクトレイはWindowsだけで利用できる。")
    loader = getattr(ctypes, "WinDLL")
    libraries = {
        name: loader(name + ".dll", use_last_error=True, winmode=0x00000800)
        for name in ("user32", "shell32", "kernel32")
    }
    pointer = ctypes.POINTER
    wide = ctypes.c_wchar_p
    declarations = (
        ("kernel32", "GetModuleHandleW", [wide], HANDLE),
        ("user32", "RegisterWindowMessageW", [wide], UINT),
        ("user32", "RegisterClassExW", [pointer(WindowClass)], ctypes.c_uint16),
        ("user32", "UnregisterClassW", [wide, HANDLE], INT),
        (
            "user32",
            "CreateWindowExW",
            [
                UINT,
                wide,
                wide,
                UINT,
                INT,
                INT,
                INT,
                INT,
                HANDLE,
                HANDLE,
                HANDLE,
                HANDLE,
            ],
            HANDLE,
        ),
        ("user32", "DefWindowProcW", [HANDLE, UINT, WPARAM, LPARAM], LPARAM),
        ("user32", "DestroyWindow", [HANDLE], INT),
        ("user32", "GetMessageW", [pointer(Message), HANDLE, UINT, UINT], INT),
        ("user32", "TranslateMessage", [pointer(Message)], INT),
        ("user32", "DispatchMessageW", [pointer(Message)], LPARAM),
        ("user32", "PostMessageW", [HANDLE, UINT, WPARAM, LPARAM], INT),
        ("user32", "PostQuitMessage", [INT], None),
        ("user32", "SetTimer", [HANDLE, WPARAM, UINT, HANDLE], WPARAM),
        ("user32", "KillTimer", [HANDLE, WPARAM], INT),
        ("user32", "LoadImageW", [HANDLE, wide, UINT, INT, INT, UINT], HANDLE),
        ("user32", "DestroyIcon", [HANDLE], INT),
        ("user32", "GetSystemMetrics", [INT], INT),
        ("user32", "CreatePopupMenu", [], HANDLE),
        ("user32", "AppendMenuW", [HANDLE, UINT, WPARAM, wide], INT),
        ("user32", "SetMenuDefaultItem", [HANDLE, UINT, UINT], INT),
        ("user32", "DestroyMenu", [HANDLE], INT),
        ("user32", "SetForegroundWindow", [HANDLE], INT),
        ("user32", "GetCursorPos", [pointer(Point)], INT),
        (
            "user32",
            "TrackPopupMenu",
            [HANDLE, UINT, INT, INT, INT, HANDLE, HANDLE],
            UINT,
        ),
        ("shell32", "Shell_NotifyIconW", [UINT, pointer(NotifyIconData)], INT),
    )
    functions: dict[str, Any] = {}
    for library, name, arguments, result in declarations:
        function = getattr(libraries[library], name)
        function.argtypes = arguments
        function.restype = result
        functions[name] = function
    return SimpleNamespace(**functions)


def _api_error(operation: str) -> OSError:
    """operationに失敗した際のWindowsエラーを例外へ変換する。

    Args:
        operation: 失敗したAPI名。
    """
    return OSError(getattr(ctypes, "get_last_error", lambda: 0)(), operation)


def _load_icon(api: Any, icon_path: Path) -> int:
    """icon_pathのICOをUnicodeで読み込み、呼出側が所有するHICONを返す。

    Args:
        api: ABI宣言済みWin32関数群。
        icon_path: 同梱の静的ICO。非ASCIIパスもそのまま渡す。
    """
    if not icon_path.is_file():
        raise FileNotFoundError(icon_path)
    icon = api.LoadImageW(
        None,
        str(icon_path),
        1,
        api.GetSystemMetrics(49),
        api.GetSystemMetrics(50),
        0x0010,
    )
    if not icon:
        raise _api_error("LoadImageW")
    return icon


def verify_native_tray() -> None:
    """常駐せずWin32 APIと静的ICOの読込・解放を自己診断する。"""
    api = _load_win32_api()
    icon = _load_icon(api, TRAY_ICON)
    if not api.DestroyIcon(icon):
        raise _api_error("DestroyIcon")
    LOGGER.info("Windows native tray API and icon check passed")


class Win32Tray:
    """メインスレッドでトレイ資源を所有し、他スレッドの停止要求を受ける。"""

    def __init__(
        self,
        *,
        title: str,
        open_web_ui: Callable[[], None],
        open_log: Callable[[], None],
        request_exit: Callable[[], None],
    ) -> None:
        """表示内容とアプリ操作を保持し、Windows APIを解決する。

        Args:
            title: トレイのツールチップ。
            open_web_ui: 既定動作とWeb UIメニューの処理。
            open_log: ログメニューの処理。
            request_exit: サーバーの正常終了要求。
        """
        self._api = _load_win32_api()
        self._title = title
        self._menu_items = tuple(
            (command, translate(text)) for command, text in MENU_ITEMS
        )
        self._actions = {1: open_web_ui, 2: open_log, 3: request_exit}
        self._class_name = f"MarkupDiffReviewTray-{os.getpid()}-{id(self)}"
        self._hwnd: int | None = None
        self._instance: int | None = None
        self._icon: int | None = None
        self._menu: int | None = None
        self._registered = False
        self._icon_added = False
        self._timer = False
        self._closing = False
        self._window_destroyed = False
        self._quit_posted = False
        self._used = False
        self._taskbar_message = 0
        self._callback_error: BaseException | None = None
        self._stopping = threading.Event()
        self._handle_lock = threading.Lock()
        # callbackの強参照をclassの登録解除まで保持する。
        self._window_proc = WNDPROC(self._handle_message)

    def run(self, *, setup: Callable[[], None]) -> None:
        """資源の作成後にsetupを呼び、停止までメインスレッドで処理する。

        Args:
            setup: トレイ初期化成功後にサーバーを開始するcallback。
        """
        if self._used:
            raise RuntimeError("Win32トレイのイベントループは再利用できない。")
        self._used = True
        try:
            self._initialize()
            if not self._stopping.is_set():
                setup()
            if self._stopping.is_set():
                self._post_quit()
            message = Message()
            # WM_QUITを必ず取り出し、同じスレッドの次のイベントループへ残さない。
            while True:
                status = self._api.GetMessageW(ctypes.byref(message), None, 0, 0)
                if status == -1:
                    raise _api_error("GetMessageW")
                if status == 0:
                    break
                self._api.TranslateMessage(ctypes.byref(message))
                self._api.DispatchMessageW(ctypes.byref(message))
        finally:
            self._cleanup()
        if self._callback_error is not None:
            error = self._callback_error
            if isinstance(error, Exception):
                raise error
            raise RuntimeError("Windowsトレイのcallbackが異常終了した。") from error

    def stop(self) -> None:
        """停止を記録し、所有スレッドへ通知する。作成・破棄との競合を防ぐ。"""
        self._stopping.set()
        with self._handle_lock:
            if self._hwnd and not self._api.PostMessageW(self._hwnd, WM_STOP, 0, 0):
                # キューが満杯でも、所有スレッドのtimerから停止を検知する。
                LOGGER.error("PostMessageW failed; tray timer will stop the loop")

    def _initialize(self) -> None:
        """Unicodeウィンドウ・メニュー・アイコン・停止監視timerを作成する。"""
        api = self._api
        self._instance = api.GetModuleHandleW(None)
        if not self._instance:
            raise _api_error("GetModuleHandleW")
        self._taskbar_message = api.RegisterWindowMessageW("TaskbarCreated")
        if not self._taskbar_message:
            raise _api_error("RegisterWindowMessageW")
        window_class = WindowClass()
        window_class.cbSize = ctypes.sizeof(WindowClass)
        window_class.lpfnWndProc = self._window_proc
        window_class.hInstance = self._instance
        window_class.lpszClassName = self._class_name
        if not api.RegisterClassExW(ctypes.byref(window_class)):
            raise _api_error("RegisterClassExW")
        self._registered = True
        # parent=Noneの非表示top-level windowでExplorerのbroadcastを受ける。
        hwnd = api.CreateWindowExW(
            0,
            self._class_name,
            self._title,
            0,
            0,
            0,
            0,
            0,
            None,
            None,
            self._instance,
            None,
        )
        if not hwnd:
            raise _api_error("CreateWindowExW")
        with self._handle_lock:
            self._hwnd = hwnd
        self._icon = _load_icon(api, TRAY_ICON)
        self._menu = api.CreatePopupMenu()
        if not self._menu:
            raise _api_error("CreatePopupMenu")
        for command, text in self._menu_items:
            if command == 3 and not api.AppendMenuW(self._menu, 0x0800, 0, None):
                raise _api_error("AppendMenuW separator")
            if not api.AppendMenuW(self._menu, 0, command, text):
                raise _api_error("AppendMenuW")
        if not api.SetMenuDefaultItem(self._menu, 1, 0):
            raise _api_error("SetMenuDefaultItem")
        self._add_icon()
        if not api.SetTimer(hwnd, 1, 50, None):
            raise _api_error("SetTimer")
        self._timer = True

    def _notification(self, hwnd: int | None) -> NotifyIconData:
        """hwndと現在のアイコンから通知APIの構造体を作る。

        Args:
            hwnd: 通知の所有ウィンドウ。
        """
        data = NotifyIconData()
        data.cbSize = ctypes.sizeof(NotifyIconData)
        data.hWnd = hwnd
        data.uID = 1
        data.uFlags = 0x0087  # MESSAGE | ICON | TIP | SHOWTIP
        data.uCallbackMessage = WM_TRAY
        data.hIcon = self._icon
        data.szTip = self._title[:127]
        data.uVersion = 4
        return data

    def _add_icon(self) -> None:
        """アイコンを追加し、追加のたびにversion 4の通知形式を指定する。"""
        data = self._notification(self._hwnd)
        if not self._api.Shell_NotifyIconW(NIM_ADD, ctypes.byref(data)):
            raise RuntimeError("Shell_NotifyIconW NIM_ADDに失敗した。")
        self._icon_added = True
        if not self._api.Shell_NotifyIconW(NIM_SETVERSION, ctypes.byref(data)):
            raise RuntimeError("Shell_NotifyIconW NIM_SETVERSIONに失敗した。")

    def _handle_message(self, hwnd: int, message: int, wparam: int, lparam: int) -> int:
        """Win32 callbackの例外を捕捉し、Python側へ安全に持ち帰る。

        Args:
            hwnd: メッセージを受けたウィンドウ。
            message: Win32メッセージ番号。
            wparam: pointer幅の符号なし引数。
            lparam: pointer幅の符号付き引数。
        """
        try:
            if message == WM_STOP or (message == WM_TIMER and self._stopping.is_set()):
                self._post_quit()
                return 0
            if message == WM_DESTROY:
                self._window_destroyed = True
                if not self._closing:
                    self._post_quit()
                return 0
            if message == WM_CLOSE:
                self._actions[3]()
                return 0
            if (
                message == self._taskbar_message
                and self._icon
                and not self._stopping.is_set()
            ):
                self._icon_added = False
                replacement = _load_icon(self._api, TRAY_ICON)
                if not self._api.DestroyIcon(self._icon):
                    self._api.DestroyIcon(replacement)
                    raise _api_error("DestroyIcon during taskbar recovery")
                self._icon = replacement
                self._add_icon()
                return 0
            if message == WM_TRAY and not self._stopping.is_set():
                event = lparam & 0xFFFF
                # version 4の選択通知だけで既定動作を実行し、mouse-upとの重複を防ぐ。
                if event in (NIN_SELECT, NIN_KEYSELECT):
                    self._actions[1]()
                elif event == WM_CONTEXTMENU:
                    self._show_menu()
                return 0
            return self._api.DefWindowProcW(hwnd, message, wparam, lparam)
        except BaseException as exc:
            LOGGER.exception("Windows tray callback failed")
            self._callback_error = exc
            self._post_quit()
            return 0

    def _post_quit(self) -> None:
        """所有スレッドだけからWM_QUITを一度だけ発行する。"""
        if not self._quit_posted:
            self._quit_posted = True
            self._api.PostQuitMessage(0)

    def _show_menu(self) -> None:
        """現在位置でメニューを開き、キャンセルと再表示を処理する。"""
        # NOTIFYICON_VERSION_4でもWM_CONTEXTMENUのwParamは座標を保証しない。
        point = Point()
        if not self._api.GetCursorPos(ctypes.byref(point)):
            raise _api_error("GetCursorPos")
        self._api.SetForegroundWindow(self._hwnd)
        try:
            command = self._api.TrackPopupMenu(
                self._menu, 0x0102, point.x, point.y, 0, self._hwnd, None
            )  # TPM_RETURNCMD | TPM_RIGHTBUTTON。0はキャンセルも表す。
        finally:
            self._api.PostMessageW(self._hwnd, 0, 0, 0)
            data = self._notification(self._hwnd)
            self._api.Shell_NotifyIconW(NIM_SETFOCUS, ctypes.byref(data))
        if action := self._actions.get(command):
            action()

    def _cleanup(self) -> None:
        """初期化途中も含めて所有資源を解放し、callbackの再入を収束する。"""
        self._closing = True
        with self._handle_lock:
            hwnd, self._hwnd = self._hwnd, None
        operations: list[tuple[str, tuple[Any, ...]]] = []
        if self._timer:
            operations.append(("KillTimer", (hwnd, 1)))
        if self._icon_added:
            operations.append(
                (
                    "Shell_NotifyIconW",
                    (
                        NIM_DELETE,
                        ctypes.byref(self._notification(hwnd)),
                    ),
                )
            )
        if self._menu:
            operations.append(("DestroyMenu", (self._menu,)))
        if self._icon:
            operations.append(("DestroyIcon", (self._icon,)))
        if hwnd and not self._window_destroyed:
            operations.append(("DestroyWindow", (hwnd,)))
        if self._registered:
            operations.append(("UnregisterClassW", (self._class_name, self._instance)))
        for name, arguments in operations:
            try:
                if not getattr(self._api, name)(*arguments):
                    LOGGER.error("Windows tray cleanup failed operation=%s", name)
            except Exception:
                LOGGER.exception("Windows tray cleanup failed operation=%s", name)
        self._icon_added = self._timer = self._registered = False
        self._menu = self._icon = None
