// Windows標準UI AutomationとOS入力だけで配布物を操作するテスト用driver。
// API契約: https://learn.microsoft.com/dotnet/framework/ui-automation/
// 入力: https://learn.microsoft.com/windows/win32/api/winuser/nf-winuser-sendinput
using System;
using System.Collections.Generic;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Automation;

/// <summary>Shell上の実要素の検索、入力、画素検証と診断画像の取得を担当する。</summary>
public static class WindowsTrayDriver
{
    [StructLayout(LayoutKind.Sequential)]
    private struct MouseInput
    {
        public int X, Y;
        public uint Data, Flags, Time;
        public UIntPtr Extra;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct KeyboardInput
    {
        public ushort Key, Scan;
        public uint Flags, Time;
        public UIntPtr Extra;
    }

    [StructLayout(LayoutKind.Explicit)]
    private struct InputData
    {
        [FieldOffset(0)] public MouseInput Mouse;
        [FieldOffset(0)] public KeyboardInput Keyboard;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct Input
    {
        public uint Type;
        public InputData Data;
    }

    [DllImport("user32.dll", SetLastError = true)]
    private static extern uint SendInput(uint count, Input[] inputs, int size);
    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool SetCursorPos(int x, int y);
    [DllImport("user32.dll")]
    private static extern int GetSystemMetrics(int index);
    [DllImport("user32.dll")]
    private static extern bool SetProcessDpiAwarenessContext(IntPtr context);
    [DllImport("user32.dll")]
    private static extern uint GetDpiForWindow(IntPtr window);
    [DllImport("user32.dll")]
    private static extern bool SetForegroundWindow(IntPtr window);
    [DllImport("user32.dll")]
    private static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")]
    private static extern uint MapVirtualKeyW(uint key, uint mapType);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern int GetWindowTextW(IntPtr window, StringBuilder text, int length);
    [DllImport("user32.dll")]
    private static extern bool IsWindow(IntPtr window);
    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool PostMessageW(IntPtr window, uint message, IntPtr wParam, IntPtr lParam);
    private delegate bool EnumWindowsCallback(IntPtr window, IntPtr parameter);
    [DllImport("user32.dll")]
    private static extern bool EnumWindows(EnumWindowsCallback callback, IntPtr parameter);
    [DllImport("user32.dll")]
    private static extern bool IsWindowVisible(IntPtr window);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern int GetClassNameW(IntPtr window, StringBuilder text, int length);
    [StructLayout(LayoutKind.Sequential)]
    private struct NativeRect { public int Left, Top, Right, Bottom; }
    [DllImport("user32.dll")]
    private static extern bool GetWindowRect(IntPtr window, out NativeRect rect);
    public static string BrowserDiagnostic { get; private set; }

    /// <summary>UIA座標と画面ピクセルを同じDPI座標系にする。</summary>
    public static void Initialize()
    {
        SetProcessDpiAwarenessContext(new IntPtr(-4));
        if (!Environment.UserInteractive || GetSystemMetrics(0) < 640)
            throw new InvalidOperationException("An interactive Windows desktop is required.");
    }

    /// <summary>Shellのトレイとoverflowだけを検索対象とする。</summary>
    private static IEnumerable<AutomationElement> ShellRoots()
    {
        var children = AutomationElement.RootElement.FindAll(TreeScope.Children, Condition.TrueCondition);
        foreach (AutomationElement element in children)
        {
            string name = element.Current.ClassName;
            if (name == "Shell_TrayWnd" || name == "Shell_SecondaryTrayWnd" ||
                name == "NotifyIconOverflowWindow" || name == "TopLevelWindowForOverflowXamlIsland")
                yield return element;
        }
    }

    /// <summary>アプリの実トレイ項目を検索する。消去確認では非表示の項目も検出する。</summary>
    /// <param name="visibleOnly">画面上でクリック可能な項目だけを返すか。</param>
    public static AutomationElement FindTray(bool visibleOnly)
    {
        foreach (var root in ShellRoots())
        {
            var items = root.FindAll(TreeScope.Descendants,
                new AndCondition(
                    new PropertyCondition(AutomationElement.NameProperty, "Markup Diff Review"),
                    new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Button)));
            foreach (AutomationElement item in items)
            {
                var info = item.Current;
                if (!visibleOnly || (!info.IsOffscreen && info.BoundingRectangle.Width > 0))
                    return item;
            }
        }
        return null;
    }

    /// <summary>実入力を行わず、通知領域のUIA要素が見えるかを調べる。</summary>
    public static bool NotificationAreaReady()
    {
        foreach (var root in ShellRoots())
        {
            if (root.Current.ClassName != "Shell_TrayWnd") continue;
            var items = root.FindAll(TreeScope.Descendants,
                new OrCondition(
                    new PropertyCondition(AutomationElement.ClassNameProperty, "TrayNotifyWnd"),
                    new PropertyCondition(AutomationElement.AutomationIdProperty, "SystemTrayIcon")));
            foreach (AutomationElement item in items)
            {
                var info = item.Current;
                if (!info.IsOffscreen && info.BoundingRectangle.Width > 0)
                    return true;
            }
        }
        return false;
    }

    /// <summary>英語・日本語のShellで非表示アイコンの開閉ボタンを識別する。</summary>
    /// <param name="automationId">ShellのUIA AutomationId。</param>
    /// <param name="name">ShellのUIAアクセシブル名。</param>
    private static bool IsOverflowButton(string automationId, string name)
    {
        string id = automationId.ToLowerInvariant();
        string label = name.ToLowerInvariant();
        return id.Contains("chevron") || id.Contains("overflow") ||
            label.Contains("show hidden icons") || label.Contains("notification chevron") ||
            name.Contains("非表示のアイコンを表示") || name.Contains("隠れているインジケーター");
    }

    /// <summary>実Shellのoverflowウィンドウの表示状態を確認する。</summary>
    private static bool IsOverflowVisible()
    {
        foreach (var root in ShellRoots())
        {
            var info = root.Current;
            if ((info.ClassName == "NotifyIconOverflowWindow" ||
                 info.ClassName == "TopLevelWindowForOverflowXamlIsland") &&
                !info.IsOffscreen && info.BoundingRectangle.Width > 0 &&
                info.BoundingRectangle.Height > 0)
                return true;
        }
        return false;
    }

    /// <summary>開閉操作後の実ウィンドウの表示切替を有限時間待つ。</summary>
    /// <param name="visible">期待する表示状態。</param>
    private static bool WaitForOverflow(bool visible)
    {
        for (int attempt = 0; attempt < 12; attempt++)
        {
            if (IsOverflowVisible() == visible) return true;
            Thread.Sleep(100);
        }
        return false;
    }

    /// <summary>OSのoverflowボタンを実際にクリックする。</summary>
    public static bool OpenOverflow()
    {
        foreach (var root in ShellRoots())
        {
            if (root.Current.ClassName != "Shell_TrayWnd") continue;
            var buttons = root.FindAll(TreeScope.Descendants,
                new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Button));
            foreach (AutomationElement button in buttons)
            {
                var info = button.Current;
                if (!info.IsOffscreen && IsOverflowButton(info.AutomationId, info.Name))
                {
                    if (IsOverflowVisible()) return true;
                    Click(button, false);
                    return true;
                }
            }
        }
        return false;
    }

    /// <summary>日本語メニューを含む実popupを取得する。</summary>
    public static AutomationElement FindMenu()
    {
        var windows = AutomationElement.RootElement.FindAll(TreeScope.Children, Condition.TrueCondition);
        foreach (AutomationElement window in windows)
        {
            if (window.Current.ClassName != "#32768") continue;
            if (FindItem(window, "Web UIを開く") != null) return window;
        }
        return null;
    }

    /// <summary>指定したpopup内のメニュー項目を名前で検索する。</summary>
    /// <param name="menu">実際のpopup要素。</param>
    /// <param name="name">日本語の項目名。</param>
    public static AutomationElement FindItem(AutomationElement menu, string name)
    {
        return menu.FindFirst(TreeScope.Descendants, new AndCondition(
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.MenuItem),
            new PropertyCondition(AutomationElement.NameProperty, name)));
    }

    /// <summary>popupの項目順序と操作可能な状態を検証する。</summary>
    /// <param name="menu">実際のpopup要素。</param>
    public static string[] MenuNames(AutomationElement menu)
    {
        var names = new List<string>();
        var items = menu.FindAll(TreeScope.Descendants,
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.MenuItem));
        foreach (AutomationElement item in items)
        {
            var info = item.Current;
            if (!info.IsEnabled || info.IsOffscreen || info.BoundingRectangle.IsEmpty)
                throw new InvalidOperationException("Menu item is not usable: " + info.Name);
            names.Add(info.Name);
        }
        return names.ToArray();
    }

    /// <summary>UIA矩形の中心へOSの実マウス入力を送る。</summary>
    /// <param name="element">クリックする実要素。</param>
    /// <param name="right">右クリックの場合はtrue。</param>
    public static void Click(AutomationElement element, bool right)
    {
        // overflow等の展開アニメーションでUIA矩形が移動した場合は、座標を取り直す。
        bool stable = false;
        for (int attempt = 0; attempt < 12; attempt++)
        {
            var info = element.Current;
            var rect = info.BoundingRectangle;
            if (info.IsOffscreen || rect.IsEmpty || rect.Width <= 0)
                throw new InvalidOperationException("Element is not clickable.");
            if (!SetCursorPos((int)(rect.X + rect.Width / 2), (int)(rect.Y + rect.Height / 2)))
                throw new InvalidOperationException("SetCursorPos failed.");
            Thread.Sleep(200);
            var current = element.Current;
            if (!current.IsOffscreen && current.BoundingRectangle == rect)
            {
                stable = true;
                break;
            }
        }
        if (!stable) throw new InvalidOperationException("Element bounds did not stabilize.");
        uint down = right ? 0x0008u : 0x0002u;
        uint up = right ? 0x0010u : 0x0004u;
        var inputs = new Input[2];
        inputs[0].Data.Mouse.Flags = down;
        inputs[1].Data.Mouse.Flags = up;
        Send(inputs);
    }

    /// <summary>キー押下・解放をOS入力キューへ送る。</summary>
    /// <param name="key">Windows virtual key。</param>
    public static void Key(ushort key)
    {
        Chord(new ushort[] { key });
        Thread.Sleep(150); // popup等が前の入力を処理してから次の操作を行う。
    }

    /// <summary>修飾キーを含むキー列を押下し、逆順で解放する。</summary>
    /// <param name="keys">押下順に並べたvirtual key。</param>
    public static void Chord(ushort[] keys)
    {
        var inputs = new Input[keys.Length * 2];
        for (int i = 0; i < keys.Length; i++)
        {
            // MAPVK_VK_TO_VSC_EXで物理キーを表し、方向キーとkeypadを区別する。
            uint scan = MapVirtualKeyW(keys[i], 4);
            if (scan == 0) throw new InvalidOperationException("No scan code for key: " + keys[i]);
            uint flags = 8u | ((scan & 0xFF00) != 0 ? 1u : 0u);
            inputs[i].Type = 1;
            inputs[i].Data.Keyboard.Key = keys[i];
            inputs[i].Data.Keyboard.Scan = (ushort)(scan & 0xFF);
            inputs[i].Data.Keyboard.Flags = flags;
            int release = inputs.Length - 1 - i;
            inputs[release].Type = 1;
            inputs[release].Data.Keyboard.Key = keys[i];
            inputs[release].Data.Keyboard.Scan = (ushort)(scan & 0xFF);
            inputs[release].Data.Keyboard.Flags = 2 | flags;
        }
        Send(inputs);
    }

    /// <summary>Win+B、overflowの展開、方向キーで実トレイへキーボード移動する。</summary>
    public static void FocusTrayWithKeyboard()
    {
        Key(0x1B);
        Chord(new ushort[] { 0x5B, 0x42 }); // Windows+B。
        Thread.Sleep(300);
        string name = "";
        for (int attempt = 0; attempt < 24; attempt++)
        {
            var focused = AutomationElement.FocusedElement.Current;
            name = focused.Name;
            Console.WriteLine("[windows-tray][FOCUS] " + attempt + " | " + name +
                " | " + focused.ControlType.ProgrammaticName);
            if (name == "Markup Diff Review" && focused.ControlType == ControlType.Button) return;
            bool overflowVisible = IsOverflowVisible();
            bool overflowButton = IsOverflowButton(focused.AutomationId, name);
            if (overflowButton)
            {
                // Win+Bが展開済みの開閉ボタンへ移動した場合も、実ウィンドウを閉じてから開く。
                // アクセシブル名の更新前後に依存せず、開閉の反映を待って次のキーを送る。
                if (overflowVisible)
                {
                    Key(0x0D);
                    if (!WaitForOverflow(false)) continue;
                }
                Key(0x0D);
                if (WaitForOverflow(true))
                {
                    var current = AutomationElement.FocusedElement.Current;
                    if (IsOverflowButton(current.AutomationId, current.Name))
                        Key(0x26); // taskbarの上にあるoverflow内へ移動する。
                    Key(0x24); // Home: overflow内の先頭から順に探す。
                }
            }
            else Key(overflowVisible ? (ushort)0x27 : (ushort)0x25);
            Thread.Sleep(150);
        }
        throw new InvalidOperationException("Win+B did not reach the tray. Last focus: " + name);
    }

    /// <summary>実メニュー内を方向キーで移動し、対象にfocusしたことを確認して選ぶ。</summary>
    /// <param name="name">選択する日本語の項目名。</param>
    public static void ChooseMenuWithKeyboard(string name)
    {
        Key(0x24);
        for (int attempt = 0; attempt < 6; attempt++)
        {
            var focused = AutomationElement.FocusedElement.Current;
            Console.WriteLine("[windows-tray][MENU-FOCUS] " + focused.Name +
                " | " + focused.ControlType.ProgrammaticName);
            if (focused.ControlType == ControlType.MenuItem && focused.Name == name)
            {
                Key(0x0D);
                return;
            }
            Key(0x28);
        }
        throw new InvalidOperationException("Keyboard did not select menu item: " + name);
    }

    /// <summary>入力が全件受理されたことを確認する。</summary>
    /// <param name="inputs">OSへ送る入力配列。</param>
    private static void Send(Input[] inputs)
    {
        if (SendInput((uint)inputs.Length, inputs, Marshal.SizeOf(typeof(Input))) != inputs.Length)
            throw new InvalidOperationException("SendInput failed: " + Marshal.GetLastWin32Error());
    }

    /// <summary>タイトルを含む、実際に表示されたアプリウィンドウを探す。</summary>
    /// <param name="text">タイトル中に必要な文字列。</param>
    public static AutomationElement FindVisibleWindow(string text)
    {
        var windows = AutomationElement.RootElement.FindAll(TreeScope.Children, Condition.TrueCondition);
        foreach (AutomationElement window in windows)
        {
            var info = window.Current;
            // ChromiumのUIA providerが再初期化中でも、実HWNDのcaptionでウィンドウを特定する。
            var caption = new StringBuilder(1024);
            var handle = new IntPtr(info.NativeWindowHandle);
            if (handle != IntPtr.Zero) GetWindowTextW(handle, caption, caption.Capacity);
            if (!info.IsOffscreen && info.BoundingRectangle.Width > 100 && handle != IntPtr.Zero &&
                (info.Name.IndexOf(text, StringComparison.OrdinalIgnoreCase) >= 0 ||
                 caption.ToString().IndexOf(text, StringComparison.OrdinalIgnoreCase) >= 0))
                return window;
        }
        return null;
    }

    /// <summary>実ブラウザのアドレス欄が対象URLを指しているか確認する。</summary>
    /// <param name="window">ブラウザの実ウィンドウ。</param>
    /// <param name="address">必要なhost:port。</param>
    public static bool HasAddress(AutomationElement window, string address)
    {
        try
        {
            var edits = window.FindAll(TreeScope.Descendants,
                new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Edit));
            foreach (AutomationElement edit in edits)
            {
                object pattern;
                if (edit.TryGetCurrentPattern(ValuePattern.Pattern, out pattern) &&
                    ((ValuePattern)pattern).Current.Value.Contains(address)) return true;
            }
        }
        catch (ElementNotAvailableException) { }
        catch (InvalidOperationException) { }
        // ChromiumのUIA providerがURLを公開しない場合も、実アドレス欄をOS入力で読む。
        // 事前clearで以前コピーしたURLの流用を防ぎ、HTTP応答やcallbackログで代用しない。
        try
        {
            System.Windows.Forms.Clipboard.Clear();
            Chord(new UInt16[] { 0x11, 0x4C }); // Ctrl+L。
            Thread.Sleep(250); // Chromiumの非同期focus・URL選択が完了してからコピーする。
            Chord(new UInt16[] { 0x11, 0x41 }); // Ctrl+Aで現在のアドレス全体を選ぶ。
            Thread.Sleep(100);
            Chord(new UInt16[] { 0x11, 0x43 }); // Ctrl+C。
            Thread.Sleep(300);
            string copied = System.Windows.Forms.Clipboard.GetText();
            Key(0x1B);
            BrowserDiagnostic += " clipboard_length=" + copied.Length + " matches=" + copied.Contains(address);
            return copied.Contains(address);
        }
        catch (ExternalException)
        {
            // 使い捨てrunnerのclipboardが一時使用中の場合は、外側の期限内で再取得する。
            return false;
        }
    }

    /// <summary>実ブラウザを前景化してUIAを初期化し、アドレス欄を確認する。</summary>
    /// <param name="address">必要なhost:port。</param>
    public static int FindBrowserWindow(string address)
    {
        // UIAがChromeのNativeWindowHandleを0で返す場合も、OSの実HWNDから検証する。
        var handles = new List<IntPtr>();
        EnumWindows(delegate(IntPtr handle, IntPtr parameter)
        {
            if (!IsWindowVisible(handle)) return true;
            NativeRect rect;
            if (!GetWindowRect(handle, out rect) || rect.Right - rect.Left < 100 || rect.Bottom - rect.Top < 100)
                return true;
            var className = new StringBuilder(256);
            GetClassNameW(handle, className, className.Capacity);
            if (className.ToString() == "Chrome_WidgetWin_1" || className.ToString() == "MozillaWindowClass")
                handles.Add(handle);
            return true;
        }, IntPtr.Zero);
        foreach (var handle in handles)
        {
            BrowserDiagnostic = "hwnd=" + handle;
            try
            {
                ActivateNativeWindow(handle.ToInt32());
                var refreshed = AutomationElement.FromHandle(handle);
                if (HasAddress(refreshed, address)) return handle.ToInt32();
            }
            catch (ElementNotAvailableException) { BrowserDiagnostic += " UIA unavailable"; }
            catch (InvalidOperationException) { BrowserDiagnostic += " foreground or UIA unavailable"; }
        }
        return 0;
    }

    /// <summary>providerのcaptionに依存せず、閉じた実ウィンドウの消去を確認する。</summary>
    /// <param name="handle">操作前に取得した実HWND。</param>
    public static bool WindowExists(int handle)
    {
        return IsWindow(new IntPtr(handle));
    }

    /// <summary>検証済みの関連付けアプリのウィンドウに通常の終了要求を送る。</summary>
    /// <param name="window">ログファイルのタイトルで特定した実ウィンドウ。</param>
    public static void RequestWindowClose(AutomationElement window)
    {
        var handle = new IntPtr(window.Current.NativeWindowHandle);
        if (handle == IntPtr.Zero || !IsWindow(handle))
            throw new InvalidOperationException("Associated application has no valid HWND.");
        // WM_CLOSEは対象ウィンドウだけへの終了要求であり、プロセスの強制停止は行わない。
        if (!PostMessageW(handle, 0x0010, IntPtr.Zero, IntPtr.Zero))
            throw new InvalidOperationException("Associated application close request failed: " + Marshal.GetLastWin32Error());
    }

    /// <summary>UIAのhandle公開状態に依存せず、実HWNDを前景化する。</summary>
    /// <param name="nativeHandle">EnumWindows等で確認した実HWND。</param>
    public static void ActivateNativeWindow(int nativeHandle)
    {
        var handle = new IntPtr(nativeHandle);
        if (handle == IntPtr.Zero) throw new InvalidOperationException("Window has no HWND.");
        SetForegroundWindow(handle);
        Thread.Sleep(200);
        if (GetForegroundWindow() != handle)
            throw new InvalidOperationException("Associated application did not become foreground.");
    }

    /// <summary>観測したShellのDPIを返す。</summary>
    public static uint Dpi()
    {
        foreach (var root in ShellRoots())
            if (root.Current.ClassName == "Shell_TrayWnd")
                return GetDpiForWindow(new IntPtr(root.Current.NativeWindowHandle));
        throw new InvalidOperationException("No taskbar exists.");
    }

    /// <summary>実画面を取得する。blankな非対話デスクトップも画素照合で失敗する。</summary>
    /// <param name="rect">画面の物理ピクセル矩形。</param>
    private static Bitmap Capture(Rectangle rect)
    {
        var image = new Bitmap(rect.Width, rect.Height, PixelFormat.Format32bppArgb);
        using (var graphics = Graphics.FromImage(image))
            graphics.CopyFromScreen(rect.Location, Point.Empty, rect.Size);
        return image;
    }

    /// <summary>ICO内の正本PNGを直接読み、Icon.ToBitmapのalpha変換を避ける。</summary>
    /// <param name="path">正本ICOのパス。</param>
    /// <param name="size">製品が要求したフレーム寸法。</param>
    private static Bitmap ReadFrame(string path, int size)
    {
        using (var file = new BinaryReader(File.OpenRead(path)))
        {
            if (file.ReadUInt16() != 0 || file.ReadUInt16() != 1)
                throw new InvalidDataException("Invalid ICO header.");
            int count = file.ReadUInt16();
            for (int i = 0; i < count; i++)
            {
                int width = file.ReadByte(), height = file.ReadByte();
                file.ReadBytes(6); // palette、reserved、planes、bit depth。
                int length = file.ReadInt32();
                int offset = file.ReadInt32();
                if (width != size || height != size) continue;
                file.BaseStream.Position = offset;
                using (var stream = new MemoryStream(file.ReadBytes(length)))
                using (var png = new Bitmap(stream))
                    return new Bitmap(png);
            }
            throw new InvalidDataException("No ICO frame for observed system metrics: " + size);
        }
    }

    /// <summary>トレイの画面内にICOの不透明画素が描画されているか照合する。</summary>
    /// <param name="tray">画面上のトレイ項目。</param>
    /// <param name="icoPath">同梱元ICO。</param>
    /// <param name="output">実画面cropの保存先。</param>
    public static double MatchIcon(AutomationElement tray, string icoPath, string output)
    {
        var bounds = tray.Current.BoundingRectangle;
        var rect = new Rectangle((int)bounds.X, (int)bounds.Y, (int)bounds.Width, (int)bounds.Height);
        int size = GetSystemMetrics(49); // SM_CXSMICON: 製品と同じ選択寸法。
        using (var expected = ReadFrame(icoPath, size))
        using (var actual = Capture(rect))
        {
            actual.Save(output, ImageFormat.Png);
            double best = 0;
            for (int y = 0; y <= actual.Height - expected.Height; y++)
            for (int x = 0; x <= actual.Width - expected.Width; x++)
            {
                int matched = 0, total = 0;
                for (int iy = 0; iy < expected.Height; iy++)
                for (int ix = 0; ix < expected.Width; ix++)
                {
                    var pixel = expected.GetPixel(ix, iy);
                    if (pixel.A < 250) continue; // 背景・透明縁とhover色は比較しない。
                    var observed = actual.GetPixel(x + ix, y + iy);
                    total++;
                    if (Math.Abs(pixel.R - observed.R) <= 30 &&
                        Math.Abs(pixel.G - observed.G) <= 30 &&
                        Math.Abs(pixel.B - observed.B) <= 30) matched++;
                }
                if (total < 20) throw new InvalidOperationException("ICO has too few opaque pixels.");
                best = Math.Max(best, (double)matched / total);
            }
            return best;
        }
    }

    /// <summary>デスクトップの実画面をPNGで保存する。</summary>
    /// <param name="path">PNG保存先。</param>
    public static void Screenshot(string path)
    {
        using (var image = Capture(new Rectangle(0, 0, GetSystemMetrics(0), GetSystemMetrics(1))))
            image.Save(path, ImageFormat.Png);
    }

    /// <summary>ShellとpopupのUI情報を失敗診断用に保存する。</summary>
    public static string Describe()
    {
        var result = new StringBuilder();
        var windows = AutomationElement.RootElement.FindAll(TreeScope.Children, Condition.TrueCondition);
        foreach (AutomationElement window in windows)
        {
            var info = window.Current;
            result.AppendLine(info.ClassName + " | " + info.Name + " | " + info.BoundingRectangle);
            if (info.ClassName != "Shell_TrayWnd" && info.ClassName != "NotifyIconOverflowWindow" &&
                info.ClassName != "TopLevelWindowForOverflowXamlIsland" && info.ClassName != "#32768") continue;
            foreach (AutomationElement item in window.FindAll(TreeScope.Descendants, Condition.TrueCondition))
            {
                var current = item.Current;
                result.AppendLine("  " + current.ControlType.ProgrammaticName + " | " + current.Name +
                    " | " + current.AutomationId + " | " + current.BoundingRectangle + " | offscreen=" + current.IsOffscreen);
            }
        }
        return result.ToString();
    }
}
