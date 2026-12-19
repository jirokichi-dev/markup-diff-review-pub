"""Win32トレイのAPI境界、資源所有権、およびWindows上の実ABIを検証する。"""

from collections import deque
import ctypes
from pathlib import Path
import shutil
import sys
import threading
from typing import Any

import pytest

from markup_diff_review import win32_tray as native
from markup_diff_review.localization import use_language


class FakeAPI:
    """API境界の戻り値・イベントを制御し、所有資源とUnicode値を記録する。"""

    def __init__(self, *, failure: str = "", events: tuple = ()) -> None:
        """障害箇所と処理するWin32メッセージを保持する。

        Args:
            failure: 0または-1を返すAPI名。
            events: message、wparam、lparamの列。
        """
        self.failure = failure
        self.events = deque(events)
        self.calls: list[tuple[str, tuple]] = []
        self.notifications: list[tuple[int, int, str, int]] = []
        self.commands = deque([0, 1, 2, 3])
        self.callback: Any = None
        self.current = (0, 0, 0)
        self.hwnd = 0x1234567800
        self.icon = 0x2345678900

    def __getattr__(self, name: str) -> Any:
        """nameのWin32 APIを記録用関数として返す。

        Args:
            name: 呼び出すAPI名。
        """

        def call(*args: Any) -> Any:
            """argsを記録し、APIの状態遷移を再現する。

            Args:
                args: Win32 APIへ渡された引数。
            """
            self.calls.append((name, args))
            if name == "Shell_NotifyIconW":
                data = args[1]._obj
                self.notifications.append(
                    (args[0], data.hWnd, data.szTip, data.uVersion)
                )
                return 0 if self.failure == f"notify-{args[0]}" else 1
            if name == self.failure:
                return -1 if name == "GetMessageW" else 0
            if name == "RegisterClassExW":
                self.callback = args[0]._obj.lpfnWndProc
            if name == "CreateWindowExW":
                return self.hwnd
            if name == "RegisterWindowMessageW":
                return 0xC001
            if name == "LoadImageW":
                self.icon += 1
                return self.icon
            if name == "GetSystemMetrics":
                return 24
            if name == "GetCursorPos":
                args[0]._obj.x, args[0]._obj.y = -100, 200
            if name == "GetMessageW":
                if not self.events:
                    return 0
                self.current = self.events.popleft()
                return 1
            if name == "DispatchMessageW":
                return self.callback(self.hwnd, *self.current)
            if name == "DestroyWindow":
                self.callback(self.hwnd, native.WM_DESTROY, 0, 0)
            if name == "TrackPopupMenu":
                return self.commands.popleft()
            return 1

        return call


def _tray(
    monkeypatch: pytest.MonkeyPatch, api: FakeAPI, actions: list[str]
) -> native.Win32Tray:
    """apiとactionsへ接続した本物のbackendを作る。

    Args:
        monkeypatch: DLL読込関数の差し替えfixture。
        api: Win32 API境界の記録用オブジェクト。
        actions: アプリcallbackの実行記録。
    """
    monkeypatch.setattr(native, "_load_win32_api", lambda: api)
    return native.Win32Tray(
        title="Antora 差分",
        open_web_ui=lambda: actions.append("web"),
        open_log=lambda: actions.append("log"),
        request_exit=lambda: actions.append("exit"),
    )


@pytest.mark.parametrize(
    ("locale", "menu_labels"),
    (
        ("ja", ["Web UIを開く", "ログを開く", None, "終了"]),
        ("en", ["Open Web UI", "Open log", None, "Exit"]),
    ),
)
@pytest.mark.scenario("ADR-SC-024")
def test_adr_sc_024_native_menu_unicode_and_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    locale: str,
    menu_labels: list[str | None],
) -> None:
    """ADR-SC-024: Unicode、既定動作、menu cancel・座標とExplorer復元を確認する。"""
    icon = tmp_path / "日本語 空白 𠮷.ico"
    shutil.copyfile(native.TRAY_ICON, icon)
    monkeypatch.setattr(native, "TRAY_ICON", icon)
    context = (native.WM_TRAY, ((-40 & 0xFFFF) | (100 << 16)), native.WM_CONTEXTMENU)
    api = FakeAPI(
        events=(
            (native.WM_TRAY, 0, native.NIN_SELECT),
            (native.WM_TRAY, 0, native.NIN_KEYSELECT),
            context,
            context,
            context,
            context,
            (0xC001, 0, 0),
            (native.WM_STOP, 0, 0),
        )
    )
    actions: list[str] = []
    with use_language(locale):
        tray = _tray(monkeypatch, api, actions)
    tray.run(setup=lambda: actions.append("setup"))
    assert actions == ["setup", "web", "web", "web", "log", "exit"]
    assert [args[3] for name, args in api.calls if name == "AppendMenuW"] == menu_labels
    assert all(args[1] == str(icon) for name, args in api.calls if name == "LoadImageW")
    create = next(args for name, args in api.calls if name == "CreateWindowExW")
    assert create[8] is None  # message-only windowを使わない。
    assert [
        record[0] for record in api.notifications if record[0] != native.NIM_SETFOCUS
    ] == [
        native.NIM_ADD,
        native.NIM_SETVERSION,
        native.NIM_ADD,
        native.NIM_SETVERSION,
        native.NIM_DELETE,
    ]
    assert all(record[1] == api.hwnd for record in api.notifications)
    assert all(record[2] == "Antora 差分" for record in api.notifications)
    menus = [args for name, args in api.calls if name == "TrackPopupMenu"]
    assert [(args[2], args[3]) for args in menus] == [(-100, 200)] * 4
    names = [name for name, _ in api.calls]
    for index, name in enumerate(names):
        if name == "TrackPopupMenu":
            assert names[index - 1] == "SetForegroundWindow"
            assert names[index + 1 : index + 3] == ["PostMessageW", "Shell_NotifyIconW"]
    assert names[-4:] == [
        "DestroyMenu",
        "DestroyIcon",
        "DestroyWindow",
        "UnregisterClassW",
    ]
    assert names.count("PostQuitMessage") == 1


@pytest.mark.scenario("ADR-SC-024")
@pytest.mark.parametrize(
    "failure",
    [
        "GetModuleHandleW",
        "RegisterWindowMessageW",
        "RegisterClassExW",
        "CreateWindowExW",
        "LoadImageW",
        "CreatePopupMenu",
        "AppendMenuW",
        "SetMenuDefaultItem",
        "notify-0",
        "notify-4",
        "SetTimer",
        "GetMessageW",
    ],
)
def test_adr_sc_024_native_cleanup_on_failure(
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    """ADR-SC-024: 初期化各段階とGetMessageのfailureで所有資源だけを解放する。"""
    api = FakeAPI(failure=failure)
    actions: list[str] = []
    tray = _tray(monkeypatch, api, actions)
    with pytest.raises((OSError, RuntimeError)):
        tray.run(setup=lambda: actions.append("setup"))
    assert actions == (["setup"] if failure == "GetMessageW" else [])
    names = [name for name, _ in api.calls]
    assert names.count("DestroyIcon") == int(
        tray._icon is None and "CreatePopupMenu" in names
    )
    assert names.count("DestroyMenu") == int("AppendMenuW" in names)
    assert names.count("DestroyWindow") == int("LoadImageW" in names)
    assert names.count("UnregisterClassW") == int("CreateWindowExW" in names)
    assert sum(record[0] == native.NIM_DELETE for record in api.notifications) == int(
        failure in {"notify-4", "SetTimer", "GetMessageW"}
    )


@pytest.mark.scenario("ADR-SC-024")
@pytest.mark.parametrize("mode", ["callback", "early", "post_failure"])
def test_adr_sc_024_native_callback_failure_and_early_stop(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """ADR-SC-024: callback例外、開始前の停止、PostMessage失敗時のtimer停止を確認する。"""
    api = FakeAPI(events=((native.WM_TRAY, 0, native.NIN_SELECT),))
    actions: list[str] = []
    tray = _tray(monkeypatch, api, actions)
    if mode == "callback":

        def fail() -> None:
            """C境界を越えて伝播してはいけない例外を発生させる。"""
            raise SystemExit("callback error")

        tray._actions[1] = fail
        with pytest.raises(RuntimeError, match="callback"):
            tray.run(setup=lambda: None)
    elif mode == "early":
        tray.stop()
        tray.run(setup=lambda: actions.append("unexpected"))
        assert actions == []
    else:
        api.failure = "PostMessageW"
        api.events = deque([(native.WM_TIMER, 1, 0)])
        tray.run(setup=tray.stop)
        assert any(name == "PostMessageW" for name, _ in api.calls)
    assert sum(name == "DestroyWindow" for name, _ in api.calls) == 1
    assert sum(name == "PostQuitMessage" for name, _ in api.calls) == 1
    with pytest.raises(RuntimeError, match="再利用"):
        tray.run(setup=lambda: None)


@pytest.mark.scenario("ADR-SC-024")
def test_adr_sc_024_native_runtime_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """ADR-SC-024: 自己診断はICOを読み解放し、ウィンドウ・常駐アイコンを作らない。"""
    api = FakeAPI()
    monkeypatch.setattr(native, "_load_win32_api", lambda: api)
    native.verify_native_tray()
    names = [name for name, _ in api.calls]
    assert names == [
        "GetSystemMetrics",
        "GetSystemMetrics",
        "LoadImageW",
        "DestroyIcon",
    ]
    api.failure = "LoadImageW"
    with pytest.raises(OSError, match="LoadImageW"):
        native.verify_native_tray()


@pytest.mark.scenario("ADR-SC-024")
@pytest.mark.skipif(
    sys.platform != "win32", reason="Windowsの実Win32 APIとABIを使用する"
)
def test_adr_sc_024_windows_real_api_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-SC-024: Windowsの実ABI、Unicode ICO、通知再登録とループの再実行を確認する。"""
    assert ctypes.sizeof(ctypes.c_void_p) == 8
    assert ctypes.sizeof(native.Message) == 48
    assert ctypes.sizeof(native.WindowClass) == 80
    assert ctypes.sizeof(native.NotifyIconData) == 976
    icon = tmp_path / "日本語 空白 𠮷.ico"
    shutil.copyfile(native.TRAY_ICON, icon)
    monkeypatch.setattr(native, "TRAY_ICON", icon)
    native.verify_native_tray()
    for _ in range(2):
        actions: list[str] = []

        def activate() -> None:
            """実callbackから既定動作を記録し、同一スレッドで停止要求する。"""
            actions.append("web")
            tray.stop()

        tray = native.Win32Tray(
            title="Antora 差分",
            open_web_ui=activate,
            open_log=lambda: None,
            request_exit=lambda: None,
        )

        def setup() -> None:
            """Shell上の消失を再現し、復元通知と既定操作を実キューへ送る。"""
            data = tray._notification(tray._hwnd)
            assert tray._api.Shell_NotifyIconW(native.NIM_DELETE, ctypes.byref(data))
            assert tray._api.PostMessageW(tray._hwnd, tray._taskbar_message, 0, 0)
            assert tray._api.PostMessageW(
                tray._hwnd, native.WM_TRAY, 0, native.NIN_SELECT
            )

        watchdog = threading.Timer(5, tray.stop)
        watchdog.start()
        try:
            tray.run(setup=setup)
        finally:
            watchdog.cancel()
            watchdog.join()
        assert actions == ["web"]
        assert tray._hwnd is None and tray._icon is None
