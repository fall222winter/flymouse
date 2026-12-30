// FreefallHUD.cs - Native .NET 4.8 WPF Skydive-aligned HUD (Claude Warm Parchment theme)
// Compiled via Windows built-in 64-bit csc.exe (C# 5 compatible, zero external NuGet dependencies).
// All windows enforce WDA_EXCLUDEFROMCAPTURE (0x11) so model screenshots never see the HUD or cursor overlay.

using System;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Media;
using System.Net.Sockets;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Documents;
using System.Windows.Input;
using System.Windows.Interop;
using System.Windows.Media;
using System.Windows.Media.Animation;
using System.Windows.Media.Effects;
using System.Windows.Media.Imaging;
using System.Windows.Shapes;
using System.Windows.Threading;

namespace FreefallHud
{
    internal static class NativeMethods
    {
        public const int GWL_EXSTYLE = -20;
        public const int WS_EX_TRANSPARENT = 0x00000020;
        public const int WS_EX_TOOLWINDOW = 0x00000080;
        public const int WS_EX_NOACTIVATE = 0x08000000;
        public const uint WDA_EXCLUDEFROMCAPTURE = 0x00000011;
        public const int WM_HOTKEY = 0x0312;
        public const uint MOD_ALT = 0x0001;
        public const uint MOD_SHIFT = 0x0004;
        public const uint MOD_NOREPEAT = 0x4000;
        public const uint VK_SPACE = 0x20;
        public static readonly IntPtr DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = new IntPtr(-4);

        [DllImport("user32.dll", SetLastError = true)]
        public static extern bool SetProcessDpiAwarenessContext(IntPtr dpiContext);

        [DllImport("user32.dll", SetLastError = true)]
        public static extern bool SetProcessDPIAware();

        [DllImport("user32.dll", SetLastError = true)]
        public static extern bool SetWindowDisplayAffinity(IntPtr hWnd, uint dwAffinity);

        [DllImport("user32.dll", SetLastError = true)]
        public static extern bool GetWindowDisplayAffinity(IntPtr hWnd, out uint pdwAffinity);

        [DllImport("user32.dll", EntryPoint = "GetWindowLongPtr", SetLastError = true)]
        private static extern IntPtr GetWindowLongPtr64(IntPtr hWnd, int nIndex);

        [DllImport("user32.dll", EntryPoint = "SetWindowLongPtr", SetLastError = true)]
        private static extern IntPtr SetWindowLongPtr64(IntPtr hWnd, int nIndex, IntPtr dwNewLong);

        public static long GetExStyle(IntPtr hwnd)
        {
            return GetWindowLongPtr64(hwnd, GWL_EXSTYLE).ToInt64();
        }

        public static void AddExStyle(IntPtr hwnd, long flags)
        {
            long cur = GetExStyle(hwnd);
            SetWindowLongPtr64(hwnd, GWL_EXSTYLE, new IntPtr(cur | flags));
        }

        public static void RemoveExStyle(IntPtr hwnd, long flags)
        {
            long cur = GetExStyle(hwnd);
            SetWindowLongPtr64(hwnd, GWL_EXSTYLE, new IntPtr(cur & ~flags));
        }

        [DllImport("user32.dll", SetLastError = true)]
        public static extern bool SetForegroundWindow(IntPtr hWnd);

        [DllImport("user32.dll")]
        public static extern bool IsWindow(IntPtr hWnd);

        [DllImport("user32.dll")]
        public static extern bool IsWindowVisible(IntPtr hWnd);

        [DllImport("user32.dll")]
        public static extern bool IsIconic(IntPtr hWnd);

        [DllImport("user32.dll", CharSet = CharSet.Unicode)]
        public static extern int GetWindowTextLengthW(IntPtr hWnd);

        [DllImport("dwmapi.dll")]
        public static extern int DwmGetWindowAttribute(IntPtr hwnd, int dwAttribute, out int pvAttribute, int cbAttribute);

        [DllImport("user32.dll")]
        public static extern IntPtr GetWindow(IntPtr hWnd, uint uCmd);

        [DllImport("user32.dll")]
        public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);

        [DllImport("kernel32.dll")]
        public static extern uint GetCurrentProcessId();

        public const uint GW_HWNDNEXT = 2;
        public const int WM_ACTIVATE = 0x0006;

        public static bool IsWindowCloaked(IntPtr hwnd)
        {
            try
            {
                int cloaked = 0;
                int hr = DwmGetWindowAttribute(hwnd, 14, out cloaked, Marshal.SizeOf(typeof(int)));
                return hr == 0 && cloaked != 0;
            }
            catch
            {
                return false;
            }
        }

        public static bool IsOwnProcessWindow(IntPtr hwnd)
        {
            if (hwnd == IntPtr.Zero) return false;
            uint pid;
            GetWindowThreadProcessId(hwnd, out pid);
            return pid != 0 && pid == GetCurrentProcessId();
        }

        public static bool IsGoodExternalTarget(IntPtr hwnd)
        {
            if (hwnd == IntPtr.Zero) return false;
            if (!IsWindow(hwnd) || !IsWindowVisible(hwnd) || IsIconic(hwnd)) return false;
            if (IsOwnProcessWindow(hwnd)) return false;
            if (IsWindowCloaked(hwnd)) return false;
            long ex = GetExStyle(hwnd);
            if ((ex & WS_EX_TOOLWINDOW) != 0) return false;
            return GetWindowTextLengthW(hwnd) > 0;
        }

        public static IntPtr FindNextExternalVisibleWindow(IntPtr startHwnd)
        {
            IntPtr cur = startHwnd;
            for (int guard = 0; guard < 160 && cur != IntPtr.Zero; guard++)
            {
                cur = GetWindow(cur, GW_HWNDNEXT);
                if (cur == IntPtr.Zero) break;
                if (IsGoodExternalTarget(cur)) return cur;
            }
            return IntPtr.Zero;
        }

        [DllImport("user32.dll", SetLastError = true)]
        public static extern bool RegisterHotKey(IntPtr hWnd, int id, uint fsModifiers, uint vk);

        [DllImport("user32.dll", SetLastError = true)]
        public static extern bool UnregisterHotKey(IntPtr hWnd, int id);

        [DllImport("user32.dll", SetLastError = true)]
        public static extern bool DestroyIcon(IntPtr hIcon);

        [DllImport("user32.dll")]
        public static extern IntPtr GetForegroundWindow();

        [StructLayout(LayoutKind.Sequential)]
        public struct WIN32_POINT
        {
            public int X;
            public int Y;
        }

        [DllImport("user32.dll")]
        public static extern bool GetCursorPos(out WIN32_POINT lpPoint);

        [DllImport("user32.dll", SetLastError = true)]
        public static extern bool SetWindowPos(IntPtr hWnd, IntPtr hWndInsertAfter, int X, int Y, int cx, int cy, uint uFlags);

        [DllImport("shell32.dll")]
        public static extern int SHQueryUserNotificationState(out int pquns);

        public static readonly IntPtr HWND_TOPMOST = new IntPtr(-1);
        public static readonly IntPtr HWND_NOTOPMOST = new IntPtr(-2);
        public const uint SWP_NOSIZE = 0x0001;
        public const uint SWP_NOMOVE = 0x0002;
        public const uint SWP_NOACTIVATE = 0x0010;
        public const int QUNS_RUNNING_D3D_FULL_SCREEN = 3;

        public static bool IsD3DFullScreenActive()
        {
            try
            {
                int state = 0;
                int hr = SHQueryUserNotificationState(out state);
                return hr == 0 && state == QUNS_RUNNING_D3D_FULL_SCREEN;
            }
            catch
            {
                return false;
            }
        }

        public static bool VerifyAndReassertSecurity(IntPtr hwnd, bool requireTransparent, out uint actualAffinity, out bool transparentOk, out bool repaired)
        {
            actualAffinity = 0;
            transparentOk = true;
            repaired = false;
            if (hwnd == IntPtr.Zero) return false;

            if (!GetWindowDisplayAffinity(hwnd, out actualAffinity) || actualAffinity != WDA_EXCLUDEFROMCAPTURE)
            {
                repaired = true;
                SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE);
                GetWindowDisplayAffinity(hwnd, out actualAffinity);
            }
            if (requireTransparent)
            {
                long ex = GetExStyle(hwnd);
                if ((ex & WS_EX_TRANSPARENT) == 0)
                {
                    repaired = true;
                    AddExStyle(hwnd, WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE);
                    ex = GetExStyle(hwnd);
                }
                transparentOk = (ex & WS_EX_TRANSPARENT) != 0;
            }
            return actualAffinity == WDA_EXCLUDEFROMCAPTURE && transparentOk;
        }

        public static void EnablePerMonitorDpi()
        {
            try
            {
                if (!SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2))
                {
                    SetProcessDPIAware();
                }
            }
            catch
            {
                try { SetProcessDPIAware(); } catch { }
            }
        }

        public static bool ApplyCaptureExclusion(IntPtr hwnd, out uint actualAffinity)
        {
            actualAffinity = 0;
            if (hwnd == IntPtr.Zero) return false;
            SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE);
            if (!GetWindowDisplayAffinity(hwnd, out actualAffinity))
            {
                return false;
            }
            return actualAffinity == WDA_EXCLUDEFROMCAPTURE;
        }
    }

    internal static class Theme
    {
        // Claude Warm Parchment Palette (Scheme B)
        public static readonly Color ParchmentBgColor = Color.FromArgb(244, 246, 242, 233);      // #F4F6F2E9
        public static readonly Color ParchmentCardColor = Color.FromArgb(248, 250, 247, 240);    // #F8FAF7F0
        public static readonly Color ParchmentChipColor = Color.FromArgb(255, 236, 230, 218);    // #ECE6DA
        public static readonly Color RimBorderColor = Color.FromArgb(235, 212, 202, 187);        // #EBD4CABB
        public static readonly Color InnerLightColor = Color.FromArgb(170, 255, 255, 255);       // #AAFFFFFF
        public static readonly Color InkPrimaryColor = Color.FromArgb(255, 36, 32, 27);          // #24201B
        public static readonly Color InkSecondaryColor = Color.FromArgb(255, 110, 102, 92);      // #6E665C
        public static readonly Color InkTertiaryColor = Color.FromArgb(255, 152, 143, 131);      // #988F83
        public static readonly Color TerracottaColor = Color.FromArgb(255, 201, 100, 66);        // #C96442
        public static readonly Color TerracottaSoftColor = Color.FromArgb(40, 201, 100, 66);     // #28C96442
        public static readonly Color AmberColor = Color.FromArgb(255, 185, 119, 46);             // #B9772E
        public static readonly Color SageColor = Color.FromArgb(255, 63, 125, 88);               // #3F7D58
        public static readonly Color CrimsonColor = Color.FromArgb(255, 185, 74, 62);            // #B94A3E
        public static readonly Color StopCircleColor = Color.FromArgb(255, 38, 34, 29);          // #26221D
        public static readonly Color StopCircleHoverColor = Color.FromArgb(255, 64, 57, 49);     // #403931
        public static readonly Color StopGlyphColor = Color.FromArgb(255, 246, 242, 233);        // #F6F2E9

        public static readonly SolidColorBrush ParchmentBg = Freeze(new SolidColorBrush(ParchmentBgColor));
        public static readonly SolidColorBrush ParchmentCard = Freeze(new SolidColorBrush(ParchmentCardColor));
        public static readonly SolidColorBrush ParchmentChip = Freeze(new SolidColorBrush(ParchmentChipColor));
        public static readonly SolidColorBrush RimBorder = Freeze(new SolidColorBrush(RimBorderColor));
        public static readonly SolidColorBrush InnerLight = Freeze(new SolidColorBrush(InnerLightColor));
        public static readonly SolidColorBrush InkPrimary = Freeze(new SolidColorBrush(InkPrimaryColor));
        public static readonly SolidColorBrush InkSecondary = Freeze(new SolidColorBrush(InkSecondaryColor));
        public static readonly SolidColorBrush InkTertiary = Freeze(new SolidColorBrush(InkTertiaryColor));
        public static readonly SolidColorBrush Terracotta = Freeze(new SolidColorBrush(TerracottaColor));
        public static readonly SolidColorBrush TerracottaSoft = Freeze(new SolidColorBrush(TerracottaSoftColor));
        public static readonly SolidColorBrush Amber = Freeze(new SolidColorBrush(AmberColor));
        public static readonly SolidColorBrush Sage = Freeze(new SolidColorBrush(SageColor));
        public static readonly SolidColorBrush Crimson = Freeze(new SolidColorBrush(CrimsonColor));
        public static readonly SolidColorBrush StopCircle = Freeze(new SolidColorBrush(StopCircleColor));
        public static readonly SolidColorBrush StopCircleHover = Freeze(new SolidColorBrush(StopCircleHoverColor));
        public static readonly SolidColorBrush StopGlyph = Freeze(new SolidColorBrush(StopGlyphColor));

        public static readonly FontFamily SerifFont = new FontFamily("Georgia, Noto Serif SC, Source Han Serif SC, Microsoft YaHei UI");
        public static readonly FontFamily BodyFont = new FontFamily("Segoe UI, Microsoft YaHei UI");
        public static readonly FontFamily MonoFont = new FontFamily("Cascadia Code, Consolas, Courier New");

        private static SolidColorBrush Freeze(SolidColorBrush b)
        {
            b.Freeze();
            return b;
        }

        public static DropShadowEffect WarmShadow(double blur, double depth, double opacity)
        {
            DropShadowEffect fx = new DropShadowEffect();
            fx.Color = Color.FromRgb(42, 31, 22);
            fx.BlurRadius = blur;
            fx.ShadowDepth = depth;
            fx.Direction = 270;
            fx.Opacity = opacity;
            fx.Freeze();
            return fx;
        }

        public static Color ParseDrawColor(string raw, Color fallback)
        {
            if (string.IsNullOrWhiteSpace(raw)) return fallback;
            string s = raw.Trim().ToLowerInvariant();
            if (s == "red") return Color.FromRgb(217, 68, 54);
            if (s == "orange") return Color.FromRgb(217, 119, 46);
            if (s == "yellow") return Color.FromRgb(217, 170, 38);
            if (s == "green") return Color.FromRgb(63, 145, 88);
            if (s == "mint") return Color.FromRgb(56, 168, 138);
            if (s == "teal") return Color.FromRgb(42, 138, 152);
            if (s == "cyan") return Color.FromRgb(38, 158, 198);
            if (s == "blue") return Color.FromRgb(48, 114, 212);
            if (s == "indigo") return Color.FromRgb(92, 86, 204);
            if (s == "purple") return Color.FromRgb(142, 76, 196);
            if (s == "pink") return Color.FromRgb(214, 78, 134);
            if (s == "brown") return Color.FromRgb(148, 96, 58);
            if (s == "gray" || s == "grey") return Color.FromRgb(126, 120, 112);
            if (s == "white") return Color.FromRgb(250, 247, 240);
            if (s == "black") return Color.FromRgb(28, 25, 22);
            if (s.StartsWith("#") && (s.Length == 7 || s.Length == 9))
            {
                try
                {
                    byte r = Convert.ToByte(s.Substring(1, 2), 16);
                    byte g = Convert.ToByte(s.Substring(3, 2), 16);
                    byte b = Convert.ToByte(s.Substring(5, 2), 16);
                    byte a = (s.Length == 9) ? Convert.ToByte(s.Substring(7, 2), 16) : (byte)255;
                    return Color.FromArgb(a, r, g, b);
                }
                catch { }
            }
            return fallback;
        }
    }

    internal static class SoftChime
    {
        public static void Play(string kind)
        {
            ThreadPool.QueueUserWorkItem(delegate
            {
                try
                {
                    double[] freqs;
                    int segMs;
                    if (kind == "start") { freqs = new double[] { 523.25, 659.25 }; segMs = 75; }
                    else if (kind == "done") { freqs = new double[] { 587.33, 880.0 }; segMs = 85; }
                    else if (kind == "steer") { freqs = new double[] { 659.25, 783.99 }; segMs = 65; }
                    else { freqs = new double[] { 440.0, 349.23 }; segMs = 70; }

                    byte[] wav = RenderToneWav(freqs, segMs, 0.10);
                    using (MemoryStream ms = new MemoryStream(wav))
                    using (SoundPlayer sp = new SoundPlayer(ms))
                    {
                        sp.PlaySync();
                    }
                }
                catch { }
            });
        }

        private static byte[] RenderToneWav(double[] freqs, int segMs, double gain)
        {
            int sr = 22050;
            int segSamples = (sr * segMs) / 1000;
            int totalSamples = segSamples * freqs.Length;
            int dataBytes = totalSamples * 2;
            using (MemoryStream ms = new MemoryStream(44 + dataBytes))
            using (BinaryWriter bw = new BinaryWriter(ms))
            {
                bw.Write(Encoding.ASCII.GetBytes("RIFF"));
                bw.Write(36 + dataBytes);
                bw.Write(Encoding.ASCII.GetBytes("WAVE"));
                bw.Write(Encoding.ASCII.GetBytes("fmt "));
                bw.Write(16);
                bw.Write((short)1);
                bw.Write((short)1);
                bw.Write(sr);
                bw.Write(sr * 2);
                bw.Write((short)2);
                bw.Write((short)16);
                bw.Write(Encoding.ASCII.GetBytes("data"));
                bw.Write(dataBytes);

                for (int idx = 0; idx < freqs.Length; idx++)
                {
                    double f = freqs[idx];
                    for (int i = 0; i < segSamples; i++)
                    {
                        double t = (double)i / sr;
                        double env = Math.Sin(Math.PI * i / segSamples);
                        env = Math.Pow(env, 0.7);
                        double sample = (0.85 * Math.Sin(2.0 * Math.PI * f * t) + 0.15 * Math.Sin(4.0 * Math.PI * f * t)) * gain * env;
                        short pcm = (short)Math.Max(-32767, Math.Min(32767, (int)(sample * 32767.0)));
                        bw.Write(pcm);
                    }
                }
                return ms.ToArray();
            }
        }
    }

    internal static class SkydiveMotion
    {
        // Calibrated analytical underdamped spring & pointer-ease constants
        // PlatterSpring @ 0x14073cf00 / 0x14073d050 / 0x1406ac4f0 / 0x1406ac660 / 0x1406ac680
        public const double SPRING_C = 13.67516802;       // DAT_140b0fac8 (zeta * omega_n)
        public const double SPRING_OMEGA_D = 12.42974587; // DAT_140c5e698 (omega_n * sqrt(1 - zeta^2))
        public const double SPRING_SETTLE_S = 0.5051312911; // DAT_140c5e690 (exp(-c*t) ~= 0.001)

        // InkPlatterMotion @ 0x140751370 / 0x140751710 / 0x140751e20
        public const double REVEAL_S = 0.80;              // DAT_140a81918
        public const double STAGE_S = 0.45;               // DAT_140b0fad0 (InkLabelQueue)
        public const double ARC_BIAS = 2.7;               // DAT_140a7c090

        // RasterInkLabelWindows @ 0x14069c010 / 0x14069ceb0
        public const double PAD_RATIO = 0.425;            // DAT_140b0fad8 (insetBy(-0.425*lineH))
        public const double GAP_RATIO = 0.12;             // DAT_140a821d8 (anchor gap 0.12*lineH)

        // DesktopPointer @ 0x1407775b0 (Fitts's Law + critically-damped exponential ease, zero S-wave!)
        public const double FITTS_BASE_MS = 600.0;        // DAT_140aa5b30
        public const double FITTS_LN7 = 1.945910149;      // DAT_140b234d0
        public const double FITTS_SCALE_PX = 100.0;       // DAT_140a7d188
        public const double FITTS_INSTANT_DIST = 5200.0;  // DAT_140b234c8
        public const double POINTER_DAMP_K = 7.0;         // DAT_140ad25d0
        public const double POINTER_DAMP_NORM = 0.9927049443; // DAT_140b234d8 (1 - 8*exp(-7))

        private static readonly System.Diagnostics.Stopwatch Clock = System.Diagnostics.Stopwatch.StartNew();

        public static double Now()
        {
            return Clock.Elapsed.TotalSeconds;
        }

        // Exact remap + smoothstep from InkPlatterMotion_4 (0x140751710)
        public static double RemapEase(double tNorm)
        {
            double t = tNorm < 0.0 ? 0.0 : (tNorm > 1.0 ? 1.0 : tNorm);
            double u = (0.35 * t + 0.65) * t;
            return (3.0 - 2.0 * u) * u * u;
        }

        // Exact Skydive DesktopPointer_main (0x1407775b0 lines 517-519) critically-damped step response:
        // p(t) = (1 - (1 + 7*t)*exp(-7*t)) / (1 - 8*exp(-7))  — strictly monotonic, fast start, silky settle
        public static double PointerEase(double tNorm)
        {
            if (tNorm <= 0.0) return 0.0;
            if (tNorm >= 1.0) return 1.0;
            double kt = POINTER_DAMP_K * tNorm;
            double p = (1.0 - (1.0 + kt) * Math.Exp(-kt)) / POINTER_DAMP_NORM;
            return p < 0.0 ? 0.0 : (p > 1.0 ? 1.0 : p);
        }

        // Smooth human-like single-arch quadratic Bezier driven by PointerEase (ZERO S-wave wiggle!)
        public static void FlightPoint(double x0, double y0, double x1, double y1, double tNorm, out double x, out double y)
        {
            double p = PointerEase(tNorm);
            double dx = x1 - x0;
            double dy = y1 - y0;
            double dist = Math.Sqrt(dx * dx + dy * dy);
            if (dist < 32.0)
            {
                x = x0 + dx * p;
                y = y0 + dy * p;
                return;
            }
            // Gentle single-sided arch (<= 5.5% of span, capped at 18 DIP) curving slightly upward/inward like a human wrist
            double arch = Math.Min(18.0, dist * 0.055);
            double nx = -dy / dist;
            double ny = dx / dist;
            if (ny > 0.0) { nx = -nx; ny = -ny; }
            double cx = (x0 + x1) * 0.5 + nx * arch;
            double cy = (y0 + y1) * 0.5 + ny * arch;
            double omt = 1.0 - p;
            x = omt * omt * x0 + 2.0 * omt * p * cx + p * p * x1;
            y = omt * omt * y0 + 2.0 * omt * p * cy + p * p * y1;
        }

        public static double FittsDurationS(double dx, double dy)
        {
            double d = Math.Sqrt(dx * dx + dy * dy);
            if (d < 8.0 || d > FITTS_INSTANT_DIST) return 0.0;
            double ms = (FITTS_BASE_MS * Math.Log(1.0 + d / FITTS_SCALE_PX)) / FITTS_LN7;
            // Snappy UI cursor timing so preview/demo never feels sluggish
            double s = (ms * 0.42) / 1000.0;
            if (s < 0.09) return 0.09;
            if (s > 0.24) return 0.24;
            return s;
        }

        // Exact closed-form underdamped analytical spring (zero Euler drift, velocity-continuous retarget)
        public sealed class Spring1D
        {
            private double _startT;
            private double _target;
            private double _x0;
            private double _v0;
            private bool _active;

            public double Target { get { return _target; } }

            public Spring1D(double initialValue)
            {
                _target = initialValue;
                _x0 = 0.0;
                _v0 = 0.0;
                _startT = 0.0;
                _active = false;
            }

            public void Snap(double value)
            {
                _target = value;
                _x0 = 0.0;
                _v0 = 0.0;
                _active = false;
            }

            public double EvalOffset(double now)
            {
                if (!_active) return 0.0;
                double dt = now - _startT;
                if (dt >= SPRING_SETTLE_S) return 0.0;
                if (dt < 0.0) dt = 0.0;
                double env = Math.Exp(-SPRING_C * dt);
                double wdT = SPRING_OMEGA_D * dt;
                double s = Math.Sin(wdT);
                double c = Math.Cos(wdT);
                double b = (SPRING_C * _x0 + _v0) / SPRING_OMEGA_D;
                return env * (_x0 * c + b * s);
            }

            public double EvalVel(double now)
            {
                if (!_active) return 0.0;
                double dt = now - _startT;
                if (dt >= SPRING_SETTLE_S) return 0.0;
                if (dt < 0.0) dt = 0.0;
                double env = Math.Exp(-SPRING_C * dt);
                double wdT = SPRING_OMEGA_D * dt;
                double s = Math.Sin(wdT);
                double c = Math.Cos(wdT);
                double b = (SPRING_C * _x0 + _v0) / SPRING_OMEGA_D;
                double disp = _x0 * c + b * s;
                return env * (-SPRING_C * disp + SPRING_OMEGA_D * (b * c - _x0 * s));
            }

            public double EvalPos(double now)
            {
                if (!_active) return _target;
                double dt = now - _startT;
                if (dt >= SPRING_SETTLE_S)
                {
                    _active = false;
                    _x0 = 0.0;
                    _v0 = 0.0;
                    return _target;
                }
                return _target + EvalOffset(now);
            }

            public void Retarget(double now, double newTarget)
            {
                if (!_active && Math.Abs(newTarget - _target) < 0.01)
                {
                    _target = newTarget;
                    return;
                }
                double curPos = EvalPos(now);
                double curVel = EvalVel(now);
                if (Math.Abs(curPos - newTarget) < 0.05 && Math.Abs(curVel) < 0.5)
                {
                    Snap(newTarget);
                    return;
                }
                _startT = now;
                _target = newTarget;
                _x0 = curPos - newTarget;
                _v0 = curVel;
                _active = true;
            }

            public bool IsSettled(double now)
            {
                if (!_active) return true;
                return (now - _startT) >= SPRING_SETTLE_S;
            }
        }
    }

    internal sealed class OverlayWindow : Window
    {
        private sealed class DrawEntry
        {
            public string Id;
            public UIElement Element;
            public Rect Bounds;
            public bool Keep;
            public DispatcherTimer FadeTimer;
        }

        private readonly Canvas _rootCanvas;
        private readonly Canvas _drawLayer;
        private readonly Canvas _cursorLayer;
        private readonly List<DrawEntry> _drawEntries = new List<DrawEntry>();
        private readonly Grid _cursorGroup;
        private readonly TranslateTransform _cursorTranslate;
        private readonly ScaleTransform _cursorScale;
        private readonly Border _cursorTagBorder;
        private readonly TextBlock _cursorTagText;
        private readonly Rectangle _selftestProbeRect;

        private bool _cursorVisible;
        private double _curX;
        private double _curY;
        private double _flightStartX;
        private double _flightStartY;
        private double _targetX;
        private double _targetY;
        private double _flightStartT;
        private double _flightDurS;
        private bool _flightActive;
        private bool _followOsCursor;
        private double _dpiScaleX = 1.0;
        private double _dpiScaleY = 1.0;
        public bool AffinityOk { get; private set; }
        public uint AffinityValue { get; private set; }
        public bool UsesSkydiveCursor { get; private set; }

        private static BitmapImage TryLoadSkydiveCursorBitmap()
        {
            try
            {
                Stream res = Assembly.GetExecutingAssembly().GetManifestResourceStream("FreefallHud.cursor_2x.png");
                if (res != null)
                {
                    using (res)
                    {
                        BitmapImage bmp = new BitmapImage();
                        bmp.BeginInit();
                        bmp.CacheOption = BitmapCacheOption.OnLoad;
                        bmp.StreamSource = res;
                        bmp.EndInit();
                        bmp.Freeze();
                        return bmp;
                    }
                }
            }
            catch { }
            try
            {
                string file = System.IO.Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "cursor_2x.png");
                if (File.Exists(file))
                {
                    BitmapImage bmp = new BitmapImage();
                    bmp.BeginInit();
                    bmp.CacheOption = BitmapCacheOption.OnLoad;
                    bmp.UriSource = new Uri(file, UriKind.Absolute);
                    bmp.EndInit();
                    bmp.Freeze();
                    return bmp;
                }
            }
            catch { }
            return null;
        }

        public OverlayWindow()
        {
            WindowStyle = WindowStyle.None;
            AllowsTransparency = true;
            Background = Brushes.Transparent;
            Topmost = true;
            ShowInTaskbar = false;
            ShowActivated = false;
            ResizeMode = ResizeMode.NoResize;
            Left = 0;
            Top = 0;
            Width = SystemParameters.PrimaryScreenWidth;
            Height = SystemParameters.PrimaryScreenHeight;

            _rootCanvas = new Canvas();
            _rootCanvas.IsHitTestVisible = false;
            _drawLayer = new Canvas();
            _drawLayer.IsHitTestVisible = false;
            _cursorLayer = new Canvas();
            _cursorLayer.IsHitTestVisible = false;

            _selftestProbeRect = new Rectangle();
            _selftestProbeRect.Width = 100;
            _selftestProbeRect.Height = 100;
            _selftestProbeRect.Fill = new SolidColorBrush(Color.FromRgb(255, 0, 255));
            _selftestProbeRect.Visibility = Visibility.Collapsed;
            Canvas.SetLeft(_selftestProbeRect, 120);
            Canvas.SetTop(_selftestProbeRect, 120);

            // Authentic Codex Skydive CUACursor 2x RGBA sprite (56x56 -> 28x28 DIP, tip hotspot at 6.5,5.5 DIP)
            _cursorGroup = new Grid();
            _cursorGroup.Opacity = 0;
            _cursorGroup.IsHitTestVisible = false;

            BitmapImage skydiveBmp = TryLoadSkydiveCursorBitmap();
            if (skydiveBmp != null)
            {
                UsesSkydiveCursor = true;
                Image cursorImg = new Image();
                cursorImg.Source = skydiveBmp;
                cursorImg.Width = 28;
                cursorImg.Height = 28;
                cursorImg.HorizontalAlignment = HorizontalAlignment.Left;
                cursorImg.VerticalAlignment = VerticalAlignment.Top;
                cursorImg.Margin = new Thickness(-6.5, -5.5, 0, 0);
                RenderOptions.SetBitmapScalingMode(cursorImg, BitmapScalingMode.HighQuality);
                _cursorGroup.Children.Add(cursorImg);
            }
            else
            {
                UsesSkydiveCursor = false;
                System.Windows.Shapes.Path arrow = new System.Windows.Shapes.Path();
                arrow.Data = Geometry.Parse("M 0,0 L 0,21 L 5.6,16.0 L 9.4,23.2 L 12.2,21.8 L 8.4,14.6 L 15.6,14.6 Z");
                arrow.Fill = new SolidColorBrush(Color.FromRgb(20, 18, 16));
                arrow.Stroke = new SolidColorBrush(Color.FromRgb(246, 242, 233));
                arrow.StrokeThickness = 1.4;
                arrow.StrokeLineJoin = PenLineJoin.Round;
                arrow.Effect = Theme.WarmShadow(8, 2, 0.35);
                _cursorGroup.Children.Add(arrow);
            }

            _cursorTagText = new TextBlock();
            _cursorTagText.FontFamily = Theme.BodyFont;
            _cursorTagText.FontSize = 11;
            _cursorTagText.Foreground = Theme.InkPrimary;
            _cursorTagText.Text = "";

            _cursorTagBorder = new Border();
            _cursorTagBorder.Background = Theme.ParchmentBg;
            _cursorTagBorder.BorderBrush = Theme.RimBorder;
            _cursorTagBorder.BorderThickness = new Thickness(1);
            _cursorTagBorder.CornerRadius = new CornerRadius(8);
            _cursorTagBorder.Padding = new Thickness(7, 2.5, 7, 2.5);
            _cursorTagBorder.Margin = new Thickness(18, 16, 0, 0);
            _cursorTagBorder.HorizontalAlignment = HorizontalAlignment.Left;
            _cursorTagBorder.VerticalAlignment = VerticalAlignment.Top;
            _cursorTagBorder.Visibility = Visibility.Collapsed;
            _cursorTagBorder.Effect = Theme.WarmShadow(10, 2, 0.18);
            _cursorTagBorder.Child = _cursorTagText;

            _cursorGroup.Children.Add(_cursorTagBorder);

            _cursorScale = new ScaleTransform(1.0, 1.0, 0, 0);
            _cursorTranslate = new TranslateTransform(0, 0);
            TransformGroup tg = new TransformGroup();
            tg.Children.Add(_cursorScale);
            tg.Children.Add(_cursorTranslate);
            _cursorGroup.RenderTransform = tg;

            _cursorLayer.Children.Add(_cursorGroup);
            _rootCanvas.Children.Add(_selftestProbeRect);
            _rootCanvas.Children.Add(_drawLayer);
            _rootCanvas.Children.Add(_cursorLayer);
            Content = _rootCanvas;

            SourceInitialized += OnSourceInitialized;
            CompositionTarget.Rendering += OnRenderTick;
        }

        private void OnSourceInitialized(object sender, EventArgs e)
        {
            IntPtr hwnd = new WindowInteropHelper(this).Handle;
            NativeMethods.AddExStyle(hwnd, NativeMethods.WS_EX_TRANSPARENT | NativeMethods.WS_EX_TOOLWINDOW | NativeMethods.WS_EX_NOACTIVATE);
            uint aff;
            AffinityOk = NativeMethods.ApplyCaptureExclusion(hwnd, out aff);
            AffinityValue = aff;

            PresentationSource src = PresentationSource.FromVisual(this);
            if (src != null && src.CompositionTarget != null)
            {
                _dpiScaleX = src.CompositionTarget.TransformToDevice.M11;
                _dpiScaleY = src.CompositionTarget.TransformToDevice.M22;
            }
        }

        public double DpiScaleX { get { return _dpiScaleX; } }
        public double DpiScaleY { get { return _dpiScaleY; } }

        public void ShowSelftestProbe()
        {
            _selftestProbeRect.Visibility = Visibility.Visible;
        }

        private double ToDipX(double physX) { return physX / Math.Max(0.5, _dpiScaleX); }
        private double ToDipY(double physY) { return physY / Math.Max(0.5, _dpiScaleY); }

        public void LaunchCursor(double originDipX, double originDipY, double physX, double physY, string label, bool syncOs)
        {
            double tx = ToDipX(physX);
            double ty = ToDipY(physY);
            _followOsCursor = syncOs;
            if (syncOs)
            {
                NativeMethods.WIN32_POINT pt;
                if (NativeMethods.GetCursorPos(out pt))
                {
                    tx = ToDipX(pt.X);
                    ty = ToDipY(pt.Y);
                }
                _curX = _targetX = _flightStartX = tx;
                _curY = _targetY = _flightStartY = ty;
                _flightActive = false;
            }
            else
            {
                _curX = originDipX;
                _curY = originDipY;
                _flightStartX = originDipX;
                _flightStartY = originDipY;
                _targetX = tx;
                _targetY = ty;
                _flightStartT = SkydiveMotion.Now();
                _flightDurS = SkydiveMotion.FittsDurationS(_targetX - _flightStartX, _targetY - _flightStartY);
                _flightActive = _flightDurS > 0.0;
                if (!_flightActive)
                {
                    _curX = _targetX;
                    _curY = _targetY;
                }
            }
            _cursorTranslate.X = _curX;
            _cursorTranslate.Y = _curY;
            SetCursorLabel(label);
            _cursorVisible = true;

            DoubleAnimation fade = new DoubleAnimation(0.0, 1.0, TimeSpan.FromMilliseconds(120));
            DoubleAnimation sx = new DoubleAnimation(0.75, 1.0, TimeSpan.FromMilliseconds(150));
            sx.EasingFunction = new CubicEase { EasingMode = EasingMode.EaseOut };
            DoubleAnimation sy = new DoubleAnimation(0.75, 1.0, TimeSpan.FromMilliseconds(150));
            sy.EasingFunction = new CubicEase { EasingMode = EasingMode.EaseOut };
            _cursorGroup.BeginAnimation(OpacityProperty, fade);
            _cursorScale.BeginAnimation(ScaleTransform.ScaleXProperty, sx);
            _cursorScale.BeginAnimation(ScaleTransform.ScaleYProperty, sy);
        }

        public void MoveCursor(double physX, double physY, string label, bool syncOs)
        {
            double dx = ToDipX(physX);
            double dy = ToDipY(physY);
            _followOsCursor = syncOs;
            if (!_cursorVisible)
            {
                _curX = dx;
                _curY = dy;
                _flightStartX = dx;
                _flightStartY = dy;
                _flightActive = false;
                _cursorTranslate.X = dx;
                _cursorTranslate.Y = dy;
                _cursorVisible = true;
                _cursorGroup.BeginAnimation(OpacityProperty, new DoubleAnimation(1.0, TimeSpan.FromMilliseconds(100)));
            }
            if (syncOs)
            {
                // Zero-lag lock to the real OS pointer position (smooth Bezier motion is driven by SendInput itself)
                _flightActive = false;
                _curX = _targetX = dx;
                _curY = _targetY = dy;
                _cursorTranslate.X = dx;
                _cursorTranslate.Y = dy;
            }
            else
            {
                _flightStartX = _curX;
                _flightStartY = _curY;
                _targetX = dx;
                _targetY = dy;
                _flightStartT = SkydiveMotion.Now();
                _flightDurS = SkydiveMotion.FittsDurationS(_targetX - _flightStartX, _targetY - _flightStartY);
                _flightActive = _flightDurS > 0.0;
                if (!_flightActive)
                {
                    _curX = dx;
                    _curY = dy;
                    _cursorTranslate.X = dx;
                    _cursorTranslate.Y = dy;
                }
            }
            if (!string.IsNullOrEmpty(label))
            {
                SetCursorLabel(label);
            }
        }

        public void ClickCursor(double physX, double physY, string button, string label, bool syncOs)
        {
            MoveCursor(physX, physY, label, syncOs);
            double dx = ToDipX(physX);
            double dy = ToDipY(physY);
            SpawnClickRipple(dx, dy, button == "right" ? Theme.AmberColor : Theme.TerracottaColor);

            // Brief tactile press dip on cursor arrow
            DoubleAnimationUsingKeyFrames press = new DoubleAnimationUsingKeyFrames();
            press.KeyFrames.Add(new LinearDoubleKeyFrame(0.84, KeyTime.FromTimeSpan(TimeSpan.FromMilliseconds(55))));
            press.KeyFrames.Add(new LinearDoubleKeyFrame(1.0, KeyTime.FromTimeSpan(TimeSpan.FromMilliseconds(150))));
            _cursorScale.BeginAnimation(ScaleTransform.ScaleXProperty, press);
            _cursorScale.BeginAnimation(ScaleTransform.ScaleYProperty, press.Clone());
        }

        public void HomeCursor(double destDipX, double destDipY)
        {
            _followOsCursor = false;
            if (!_cursorVisible) return;
            _flightStartX = _curX;
            _flightStartY = _curY;
            _targetX = destDipX;
            _targetY = destDipY;
            _flightStartT = SkydiveMotion.Now();
            _flightDurS = SkydiveMotion.FittsDurationS(_targetX - _flightStartX, _targetY - _flightStartY);
            _flightActive = _flightDurS > 0.0;
            _cursorVisible = false;
            SetCursorLabel("");
            DoubleAnimation fade = new DoubleAnimation(0.0, TimeSpan.FromMilliseconds(180));
            _cursorGroup.BeginAnimation(OpacityProperty, fade);
        }

        public Dictionary<string, object> GetCursorMetrics()
        {
            return new Dictionary<string, object>
            {
                { "visible", _cursorVisible },
                { "follow_os", _followOsCursor },
                { "curve", "quad_bezier_crit_damped" },
                { "x", Math.Round(_curX, 1) },
                { "y", Math.Round(_curY, 1) }
            };
        }

        private void SetCursorLabel(string label)
        {
            if (string.IsNullOrEmpty(label))
            {
                _cursorTagBorder.Visibility = Visibility.Collapsed;
                _cursorTagText.Text = "";
            }
            else
            {
                _cursorTagText.Text = label.Length > 34 ? label.Substring(0, 33) + "…" : label;
                _cursorTagBorder.Visibility = Visibility.Visible;
            }
        }

        private void SpawnClickRipple(double dipX, double dipY, Color ringColor)
        {
            Ellipse ring = new Ellipse();
            ring.Width = 44;
            ring.Height = 44;
            ring.Stroke = new SolidColorBrush(ringColor);
            ring.StrokeThickness = 2.0;
            ring.Fill = new SolidColorBrush(Color.FromArgb(36, ringColor.R, ringColor.G, ringColor.B));
            ring.IsHitTestVisible = false;

            ScaleTransform sc = new ScaleTransform(0.18, 0.18, 22, 22);
            ring.RenderTransform = sc;
            Canvas.SetLeft(ring, dipX - 22);
            Canvas.SetTop(ring, dipY - 22);
            _cursorLayer.Children.Add(ring);

            Duration dur = new Duration(TimeSpan.FromMilliseconds(340));
            CubicEase ease = new CubicEase { EasingMode = EasingMode.EaseOut };
            DoubleAnimation growX = new DoubleAnimation(0.18, 1.05, dur) { EasingFunction = ease };
            DoubleAnimation growY = new DoubleAnimation(0.18, 1.05, dur) { EasingFunction = ease };
            DoubleAnimation fade = new DoubleAnimation(0.92, 0.0, dur);
            fade.Completed += delegate { _cursorLayer.Children.Remove(ring); };

            sc.BeginAnimation(ScaleTransform.ScaleXProperty, growX);
            sc.BeginAnimation(ScaleTransform.ScaleYProperty, growY);
            ring.BeginAnimation(OpacityProperty, fade);
        }

        private void OnRenderTick(object sender, EventArgs e)
        {
            if (_followOsCursor && _cursorVisible)
            {
                NativeMethods.WIN32_POINT pt;
                if (NativeMethods.GetCursorPos(out pt))
                {
                    _curX = ToDipX(pt.X);
                    _curY = ToDipY(pt.Y);
                    _cursorTranslate.X = _curX;
                    _cursorTranslate.Y = _curY;
                }
                return;
            }
            if (!_flightActive) return;
            double now = SkydiveMotion.Now();
            double tNorm = _flightDurS > 0.0 ? (now - _flightStartT) / _flightDurS : 1.0;
            if (tNorm >= 1.0)
            {
                _curX = _targetX;
                _curY = _targetY;
                _flightActive = false;
            }
            else
            {
                SkydiveMotion.FlightPoint(_flightStartX, _flightStartY, _targetX, _targetY, tNorm, out _curX, out _curY);
            }
            _cursorTranslate.X = _curX;
            _cursorTranslate.Y = _curY;
        }

        // === Module 4B: Full Freefall draw.py 16-verb screen annotation renderer ===
        public int ActiveDrawCount { get { return _drawEntries.Count; } }

        public void ClearDrawings()
        {
            List<DrawEntry> snap = new List<DrawEntry>(_drawEntries);
            _drawEntries.Clear();
            foreach (DrawEntry ent in snap)
            {
                RemoveEntryAnimated(ent, true);
            }
        }

        private void RemoveEntryAnimated(DrawEntry ent, bool instant)
        {
            if (ent == null) return;
            if (ent.FadeTimer != null)
            {
                ent.FadeTimer.Stop();
                ent.FadeTimer = null;
            }
            _drawEntries.Remove(ent);
            if (instant)
            {
                _drawLayer.Children.Remove(ent.Element);
                return;
            }
            DoubleAnimation fade = new DoubleAnimation(0.0, TimeSpan.FromMilliseconds(220));
            fade.Completed += delegate { _drawLayer.Children.Remove(ent.Element); };
            ent.Element.BeginAnimation(OpacityProperty, fade);
        }

        private void EraseById(string id)
        {
            if (string.IsNullOrEmpty(id)) return;
            for (int i = _drawEntries.Count - 1; i >= 0; i--)
            {
                if (_drawEntries[i].Id == id)
                {
                    RemoveEntryAnimated(_drawEntries[i], false);
                }
            }
        }

        private void EraseByRect(Rect dipRect)
        {
            for (int i = _drawEntries.Count - 1; i >= 0; i--)
            {
                if (_drawEntries[i].Bounds.IntersectsWith(dipRect))
                {
                    RemoveEntryAnimated(_drawEntries[i], false);
                }
            }
        }

        private void RegisterDrawing(UIElement el, Rect bounds, string id, bool keep, int ttlMs)
        {
            if (!string.IsNullOrEmpty(id))
            {
                EraseById(id);
            }
            el.Opacity = 0.0;
            el.IsHitTestVisible = false;
            _drawLayer.Children.Add(el);
            el.BeginAnimation(OpacityProperty, new DoubleAnimation(0.0, 1.0, TimeSpan.FromMilliseconds(160)));

            DrawEntry entry = new DrawEntry { Id = id, Element = el, Bounds = bounds, Keep = keep };
            if (!keep && ttlMs > 0)
            {
                DispatcherTimer tm = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(ttlMs) };
                tm.Tick += delegate
                {
                    tm.Stop();
                    RemoveEntryAnimated(entry, false);
                };
                entry.FadeTimer = tm;
                tm.Start();
            }
            _drawEntries.Add(entry);
        }

        private Border BuildLabelTag(string text, Color accent)
        {
            Border b = new Border();
            b.Background = Theme.ParchmentCard;
            b.BorderBrush = new SolidColorBrush(Color.FromArgb(190, accent.R, accent.G, accent.B));
            b.BorderThickness = new Thickness(1);
            b.CornerRadius = new CornerRadius(9);
            b.Padding = new Thickness(7, 2.5, 8, 2.5);
            b.Effect = Theme.WarmShadow(10, 2, 0.20);

            StackPanel sp = new StackPanel { Orientation = Orientation.Horizontal, VerticalAlignment = VerticalAlignment.Center };
            Ellipse dot = new Ellipse { Width = 6.5, Height = 6.5, Fill = new SolidColorBrush(accent), Margin = new Thickness(0, 0, 5.5, 0) };
            TextBlock tb = new TextBlock();
            tb.Text = text;
            tb.FontFamily = Theme.BodyFont;
            tb.FontSize = 11.5;
            tb.FontWeight = FontWeights.SemiBold;
            tb.Foreground = Theme.InkPrimary;
            sp.Children.Add(dot);
            sp.Children.Add(tb);
            b.Child = sp;
            return b;
        }

        public void ApplyDraw(string verb, Dictionary<string, object> a)
        {
            if (string.IsNullOrEmpty(verb)) return;
            if (verb == "clear")
            {
                ClearDrawings();
                return;
            }
            if (a == null) a = new Dictionary<string, object>();
            string id = DictStr(a, "id");
            bool keep = DictBool(a, "keep");
            string label = DictStr(a, "label");
            string text = DictStr(a, "text");
            Color color = Theme.ParseDrawColor(DictStr(a, "color"), Theme.TerracottaColor);
            double strokeW = Math.Max(1.0, Math.Min(24.0, DictDouble(a, "width", 3.0)));
            int defaultTtl = 6500;

            if (verb == "erase")
            {
                if (!string.IsNullOrEmpty(id))
                {
                    EraseById(id);
                }
                else if (a.ContainsKey("w"))
                {
                    double rx = ToDipX(DictDouble(a, "x", 0));
                    double ry = ToDipY(DictDouble(a, "y", 0));
                    double rw = ToDipX(DictDouble(a, "w", 0));
                    double rh = ToDipY(DictDouble(a, "h", 0));
                    EraseByRect(new Rect(rx, ry, Math.Max(1, rw), Math.Max(1, rh)));
                }
                return;
            }

            if (verb == "box" || verb == "highlight")
            {
                double x = ToDipX(DictDouble(a, "x", 0));
                double y = ToDipY(DictDouble(a, "y", 0));
                double w = Math.Max(6, ToDipX(DictDouble(a, "w", 40)));
                double h = Math.Max(6, ToDipY(DictDouble(a, "h", 40)));
                Canvas grp = new Canvas();
                Border rect = new Border();
                rect.Width = w;
                rect.Height = h;
                rect.CornerRadius = new CornerRadius(8);
                rect.BorderBrush = new SolidColorBrush(color);
                rect.BorderThickness = new Thickness(strokeW);
                rect.Background = new SolidColorBrush(Color.FromArgb(34, color.R, color.G, color.B));
                rect.Effect = Theme.WarmShadow(12, 0, 0.25);
                Canvas.SetLeft(rect, x);
                Canvas.SetTop(rect, y);
                grp.Children.Add(rect);
                if (!string.IsNullOrEmpty(label))
                {
                    Border tag = BuildLabelTag(label, color);
                    Canvas.SetLeft(tag, x);
                    Canvas.SetTop(tag, Math.Max(4, y - 26));
                    grp.Children.Add(tag);
                }
                RegisterDrawing(grp, new Rect(x, y, w, h), id, keep, defaultTtl);
                return;
            }

            if (verb == "circle")
            {
                double cx = ToDipX(DictDouble(a, "x", 0));
                double cy = ToDipY(DictDouble(a, "y", 0));
                double r = Math.Max(6, DictDouble(a, "r", 30) / Math.Max(0.5, (_dpiScaleX + _dpiScaleY) / 2.0));
                Canvas grp = new Canvas();
                Ellipse el = new Ellipse();
                el.Width = r * 2.0;
                el.Height = r * 2.0;
                el.Stroke = new SolidColorBrush(color);
                el.StrokeThickness = strokeW;
                el.Fill = new SolidColorBrush(Color.FromArgb(30, color.R, color.G, color.B));
                el.Effect = Theme.WarmShadow(12, 0, 0.25);
                Canvas.SetLeft(el, cx - r);
                Canvas.SetTop(el, cy - r);
                grp.Children.Add(el);
                if (!string.IsNullOrEmpty(label))
                {
                    Border tag = BuildLabelTag(label, color);
                    Canvas.SetLeft(tag, Math.Max(4, cx - 36));
                    Canvas.SetTop(tag, Math.Max(4, cy - r - 28));
                    grp.Children.Add(tag);
                }
                RegisterDrawing(grp, new Rect(cx - r, cy - r, r * 2.0, r * 2.0), id, keep, defaultTtl);
                return;
            }

            if (verb == "ellipse")
            {
                double x = ToDipX(DictDouble(a, "x", 0));
                double y = ToDipY(DictDouble(a, "y", 0));
                double w = Math.Max(8, ToDipX(DictDouble(a, "w", 60)));
                double h = Math.Max(8, ToDipY(DictDouble(a, "h", 40)));
                Canvas grp = new Canvas();
                Ellipse el = new Ellipse();
                el.Width = w;
                el.Height = h;
                el.Stroke = new SolidColorBrush(color);
                el.StrokeThickness = strokeW;
                el.Fill = new SolidColorBrush(Color.FromArgb(30, color.R, color.G, color.B));
                el.Effect = Theme.WarmShadow(12, 0, 0.25);
                Canvas.SetLeft(el, x);
                Canvas.SetTop(el, y);
                grp.Children.Add(el);
                if (!string.IsNullOrEmpty(label))
                {
                    Border tag = BuildLabelTag(label, color);
                    Canvas.SetLeft(tag, x);
                    Canvas.SetTop(tag, Math.Max(4, y - 26));
                    grp.Children.Add(tag);
                }
                RegisterDrawing(grp, new Rect(x, y, w, h), id, keep, defaultTtl);
                return;
            }

            if (verb == "line" || verb == "arrow")
            {
                double x1 = ToDipX(DictDouble(a, "x1", 0));
                double y1 = ToDipY(DictDouble(a, "y1", 0));
                double x2 = ToDipX(DictDouble(a, "x2", 0));
                double y2 = ToDipY(DictDouble(a, "y2", 0));
                bool straight = (verb == "line") || DictBool(a, "straight");

                Canvas grp = new Canvas();
                double dx = x2 - x1;
                double dy = y2 - y1;
                double len = Math.Sqrt(dx * dx + dy * dy);
                if (len < 1.0) len = 1.0;

                double ctrlX = (x1 + x2) / 2.0 - dy * (straight ? 0.0 : 0.16);
                double ctrlY = (y1 + y2) / 2.0 + dx * (straight ? 0.0 : 0.16);

                PathFigure pf = new PathFigure { StartPoint = new Point(x1, y1), IsClosed = false };
                if (straight) pf.Segments.Add(new LineSegment(new Point(x2, y2), true));
                else pf.Segments.Add(new QuadraticBezierSegment(new Point(ctrlX, ctrlY), new Point(x2, y2), true));
                PathGeometry pg = new PathGeometry();
                pg.Figures.Add(pf);

                System.Windows.Shapes.Path shaft = new System.Windows.Shapes.Path();
                shaft.Data = pg;
                shaft.Stroke = new SolidColorBrush(color);
                shaft.StrokeThickness = strokeW;
                shaft.StrokeStartLineCap = PenLineCap.Round;
                shaft.StrokeEndLineCap = PenLineCap.Round;
                shaft.Effect = Theme.WarmShadow(10, 0, 0.25);
                grp.Children.Add(shaft);

                if (verb == "arrow")
                {
                    // Tangent at t=1 for quadratic Bezier is (P2 - Ctrl)
                    double tx = x2 - ctrlX;
                    double ty = y2 - ctrlY;
                    double tlen = Math.Sqrt(tx * tx + ty * ty);
                    if (tlen < 0.01) { tx = dx; ty = dy; tlen = len; }
                    double ux = tx / tlen;
                    double uy = ty / tlen;
                    double headLen = Math.Max(11.0, strokeW * 3.8);
                    double headW = headLen * 0.55;
                    Point tip = new Point(x2, y2);
                    Point leftPt = new Point(x2 - ux * headLen - uy * headW, y2 - uy * headLen + ux * headW);
                    Point rightPt = new Point(x2 - ux * headLen + uy * headW, y2 - uy * headLen - ux * headW);
                    Polygon head = new Polygon();
                    head.Points = new PointCollection { tip, leftPt, rightPt };
                    head.Fill = new SolidColorBrush(color);
                    head.Effect = Theme.WarmShadow(8, 0, 0.25);
                    grp.Children.Add(head);
                }

                if (!string.IsNullOrEmpty(label))
                {
                    double mx = straight ? (x1 + x2) / 2.0 : (0.25 * x1 + 0.5 * ctrlX + 0.25 * x2);
                    double my = straight ? (y1 + y2) / 2.0 : (0.25 * y1 + 0.5 * ctrlY + 0.25 * y2);
                    Border tag = BuildLabelTag(label, color);
                    Canvas.SetLeft(tag, mx + 6);
                    Canvas.SetTop(tag, Math.Max(4, my - 24));
                    grp.Children.Add(tag);
                }

                Rect bounds = new Rect(new Point(Math.Min(x1, x2), Math.Min(y1, y2)), new Point(Math.Max(x1, x2), Math.Max(y1, y2)));
                bounds.Inflate(16, 16);
                RegisterDrawing(grp, bounds, id, keep, defaultTtl);
                return;
            }

            if (verb == "stroke" || verb == "pen" || verb == "marker")
            {
                List<Point> pts = ExtractDipPoints(a);
                if (pts.Count < 2) return;
                bool isMarker = (verb == "marker");
                double w = a.ContainsKey("width") ? strokeW : (isMarker ? 18.0 : 3.0);
                Color strokeCol = isMarker ? Color.FromArgb(105, color.R, color.G, color.B) : color;

                PathFigure pf = new PathFigure { StartPoint = pts[0], IsClosed = false };
                if (pts.Count == 2)
                {
                    pf.Segments.Add(new LineSegment(pts[1], true));
                }
                else
                {
                    for (int i = 1; i < pts.Count - 1; i++)
                    {
                        Point mid = new Point((pts[i].X + pts[i + 1].X) / 2.0, (pts[i].Y + pts[i + 1].Y) / 2.0);
                        pf.Segments.Add(new QuadraticBezierSegment(pts[i], mid, true));
                    }
                    pf.Segments.Add(new LineSegment(pts[pts.Count - 1], true));
                }
                PathGeometry pg = new PathGeometry();
                pg.Figures.Add(pf);

                System.Windows.Shapes.Path path = new System.Windows.Shapes.Path();
                path.Data = pg;
                path.Stroke = new SolidColorBrush(strokeCol);
                path.StrokeThickness = w;
                path.StrokeStartLineCap = PenLineCap.Round;
                path.StrokeEndLineCap = PenLineCap.Round;
                path.StrokeLineJoin = PenLineJoin.Round;
                if (!isMarker) path.Effect = Theme.WarmShadow(8, 0, 0.22);

                double minX = pts[0].X, maxX = pts[0].X, minY = pts[0].Y, maxY = pts[0].Y;
                foreach (Point pt in pts)
                {
                    if (pt.X < minX) minX = pt.X;
                    if (pt.X > maxX) maxX = pt.X;
                    if (pt.Y < minY) minY = pt.Y;
                    if (pt.Y > maxY) maxY = pt.Y;
                }
                Rect bounds = new Rect(minX - w, minY - w, Math.Max(4, maxX - minX + w * 2), Math.Max(4, maxY - minY + w * 2));
                RegisterDrawing(path, bounds, id, keep, defaultTtl);
                return;
            }

            if (verb == "step")
            {
                int n = Math.Max(1, Math.Min(99, DictInt(a, "n", 1)));
                double x = ToDipX(DictDouble(a, "x", 0));
                double y = ToDipY(DictDouble(a, "y", 0));
                StackPanel row = new StackPanel { Orientation = Orientation.Horizontal, VerticalAlignment = VerticalAlignment.Center };

                Border badge = new Border();
                badge.Width = 26;
                badge.Height = 26;
                badge.CornerRadius = new CornerRadius(13);
                badge.Background = new SolidColorBrush(color);
                badge.BorderBrush = Theme.ParchmentCard;
                badge.BorderThickness = new Thickness(1.8);
                badge.Effect = Theme.WarmShadow(10, 2, 0.28);
                TextBlock num = new TextBlock();
                num.Text = n.ToString(CultureInfo.InvariantCulture);
                num.FontFamily = Theme.MonoFont;
                num.FontSize = 12;
                num.FontWeight = FontWeights.Bold;
                num.Foreground = Theme.ParchmentCard;
                num.HorizontalAlignment = HorizontalAlignment.Center;
                num.VerticalAlignment = VerticalAlignment.Center;
                badge.Child = num;
                row.Children.Add(badge);

                if (!string.IsNullOrEmpty(label))
                {
                    Border tag = BuildLabelTag(label, color);
                    tag.Margin = new Thickness(6, 0, 0, 0);
                    row.Children.Add(tag);
                }
                Canvas.SetLeft(row, x - 13);
                Canvas.SetTop(row, y - 13);
                RegisterDrawing(row, new Rect(x - 13, y - 13, 180, 30), id, keep, defaultTtl);
                return;
            }

            if (verb == "label")
            {
                double x = ToDipX(DictDouble(a, "x", 0));
                double y = ToDipY(DictDouble(a, "y", 0));
                Border tag = BuildLabelTag(text, color);
                Canvas.SetLeft(tag, x);
                Canvas.SetTop(tag, y);
                RegisterDrawing(tag, new Rect(x, y, 220, 28), id, keep, defaultTtl);
                return;
            }

            if (verb == "card")
            {
                double x = ToDipX(DictDouble(a, "x", 0));
                double y = ToDipY(DictDouble(a, "y", 0));
                Border card = new Border();
                card.Background = Theme.ParchmentCard;
                card.BorderBrush = Theme.RimBorder;
                card.BorderThickness = new Thickness(1);
                card.CornerRadius = new CornerRadius(12);
                card.Padding = new Thickness(11, 8, 12, 8);
                card.MaxWidth = 320;
                card.Effect = Theme.WarmShadow(16, 4, 0.22);

                Grid g = new Grid();
                g.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
                g.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
                Border bar = new Border { Width = 3, CornerRadius = new CornerRadius(1.5), Background = new SolidColorBrush(color), Margin = new Thickness(0, 1, 9, 1) };
                TextBlock tb = new TextBlock();
                tb.Text = text;
                tb.FontFamily = Theme.BodyFont;
                tb.FontSize = 12;
                tb.Foreground = Theme.InkPrimary;
                tb.TextWrapping = TextWrapping.Wrap;
                Grid.SetColumn(bar, 0);
                Grid.SetColumn(tb, 1);
                g.Children.Add(bar);
                g.Children.Add(tb);
                card.Child = g;

                double clampedX = Math.Max(12, Math.Min(SystemParameters.WorkArea.Right - 340, x));
                double clampedY = Math.Max(12, Math.Min(SystemParameters.WorkArea.Bottom - 160, y));
                Canvas.SetLeft(card, clampedX);
                Canvas.SetTop(card, clampedY);
                RegisterDrawing(card, new Rect(clampedX, clampedY, 320, 120), id, keep, 9000);
                return;
            }

            if (verb == "text")
            {
                double x = ToDipX(DictDouble(a, "x", 0));
                double y = ToDipY(DictDouble(a, "y", 0));
                TextBlock tb = new TextBlock();
                tb.Text = text;
                tb.FontFamily = Theme.SerifFont;
                tb.FontSize = 15;
                tb.FontWeight = FontWeights.SemiBold;
                tb.Foreground = new SolidColorBrush(color);
                DropShadowEffect halo = new DropShadowEffect { Color = Theme.ParchmentBgColor, BlurRadius = 8, ShadowDepth = 0, Opacity = 0.95 };
                halo.Freeze();
                tb.Effect = halo;
                Canvas.SetLeft(tb, x);
                Canvas.SetTop(tb, y);
                RegisterDrawing(tb, new Rect(x, y, 260, 28), id, keep, defaultTtl);
            }
        }

        private List<Point> ExtractDipPoints(Dictionary<string, object> a)
        {
            List<Point> pts = new List<Point>();
            object raw;
            if (!a.TryGetValue("pts", out raw) || raw == null) return pts;
            IEnumerable seq = raw as IEnumerable;
            if (seq == null) return pts;
            foreach (object pairObj in seq)
            {
                IEnumerable pair = pairObj as IEnumerable;
                if (pair == null) continue;
                List<double> coords = new List<double>();
                foreach (object c in pair)
                {
                    try { coords.Add(Convert.ToDouble(c, CultureInfo.InvariantCulture)); }
                    catch { }
                }
                if (coords.Count >= 2)
                {
                    pts.Add(new Point(ToDipX(coords[0]), ToDipY(coords[1])));
                }
            }
            return pts;
        }

        private static string DictStr(Dictionary<string, object> d, string k)
        {
            object v;
            return (d.TryGetValue(k, out v) && v != null) ? Convert.ToString(v, CultureInfo.InvariantCulture) : "";
        }

        private static bool DictBool(Dictionary<string, object> d, string k)
        {
            object v;
            if (!d.TryGetValue(k, out v) || v == null) return false;
            try { return Convert.ToBoolean(v, CultureInfo.InvariantCulture); }
            catch { return false; }
        }

        private static int DictInt(Dictionary<string, object> d, string k, int def)
        {
            object v;
            if (!d.TryGetValue(k, out v) || v == null) return def;
            try { return Convert.ToInt32(v, CultureInfo.InvariantCulture); }
            catch { return def; }
        }

        private static double DictDouble(Dictionary<string, object> d, string k, double def)
        {
            object v;
            if (!d.TryGetValue(k, out v) || v == null) return def;
            try { return Convert.ToDouble(v, CultureInfo.InvariantCulture); }
            catch { return def; }
        }
    }

    internal sealed class AnswerCardWindow : Window
    {
        private const double BODY_FONT_SIZE = 14.2;
        private const double BODY_LINE_H = BODY_FONT_SIZE * 1.46; // 20.732 DIP
        // Exact RasterInkLabelWindows proportions: pad_v = 0.425 * lineH (~8.8 DIP -> single-line pill ~38.3 DIP == ORB_SIZE!)
        private static readonly double PAD_V = Math.Round(SkydiveMotion.PAD_RATIO * BODY_LINE_H, 1);
        private static readonly double PAD_H = Math.Round(Math.Max(14.0, SkydiveMotion.PAD_RATIO * BODY_LINE_H * 1.7), 1);
        private static readonly double ANCHOR_GAP_V = Math.Round((SkydiveMotion.GAP_RATIO + SkydiveMotion.PAD_RATIO) * BODY_LINE_H, 1);

        private const double SHADOW_L = 28.0;
        private const double SHADOW_T = 20.0;
        private const double SHADOW_R = 28.0;
        private const double SHADOW_B = 32.0;
        private const double ORB_SIZE = 38.0;
        private const double MIN_CARD_W = 84.0;
        private const double MAX_CARD_W = 306.0;
        private const double MIN_CARD_H = 38.0;
        private const double MAX_CARD_H = 448.0;
        private const double EDGE_PAD = 14.0;
        private const double TOP_PILL_CLEAR = 56.0;
        private const double ANCHOR_GAP = 14.0;

        // Luminous warm porcelain-parchment (pops crisply on both dark Codex & light apps)
        private static readonly SolidColorBrush PlatterFill = FreezeBrush(Color.FromArgb(250, 250, 247, 241));
        private static readonly SolidColorBrush PlatterRim = FreezeBrush(Color.FromArgb(95, 198, 186, 168));
        private static readonly SolidColorBrush PlatterInnerGlow = FreezeBrush(Color.FromArgb(225, 255, 255, 255));
        private static readonly SolidColorBrush InkTail1 = FreezeBrush(Color.FromArgb(204, 36, 32, 27));
        private static readonly SolidColorBrush InkTail2 = FreezeBrush(Color.FromArgb(148, 36, 32, 27));
        private static readonly SolidColorBrush InkTail3 = FreezeBrush(Color.FromArgb(94, 36, 32, 27));

        private static SolidColorBrush FreezeBrush(Color c)
        {
            SolidColorBrush b = new SolidColorBrush(c);
            b.Freeze();
            return b;
        }

        private readonly Grid _shell;
        private readonly Border _card;
        private readonly Border _innerRim;
        private readonly Grid _orbHost;
        private readonly Ellipse _orbDot;
        private readonly Border _hoverActions;
        private readonly Button _copyBtn;
        private readonly TextBlock _copyLabel;
        private readonly Button _pinBtn;
        private readonly TextBlock _pinLabel;
        private readonly StackPanel _bodyPanel;
        private readonly ScrollViewer _scroll;
        private readonly TranslateTransform _slide;
        private readonly ScaleTransform _popScale;
        private readonly DispatcherTimer _springTimer;

        private string _rawText = "";
        private bool _pinned = false;
        private bool _userDragged = false;
        private bool _isStreaming = false;
        private bool _isThinkingOrb = false;
        private TextBlock _streamBlock = null;
        private double _dpiScaleX = 1.0;
        private double _dpiScaleY = 1.0;

        private bool _hasAnchor = false;
        private double _anchorDipX = 0.0;
        private double _anchorDipY = 0.0;
        private double _anchorDipW = 0.0;
        private double _anchorDipH = 0.0;
        private bool _quadrantLocked = false;
        private bool _preferRight = true;
        private bool _preferBelow = true;

        private readonly SkydiveMotion.Spring1D _sprW = new SkydiveMotion.Spring1D(ORB_SIZE);
        private readonly SkydiveMotion.Spring1D _sprH = new SkydiveMotion.Spring1D(ORB_SIZE);
        private readonly SkydiveMotion.Spring1D _sprL = new SkydiveMotion.Spring1D(0.0);
        private readonly SkydiveMotion.Spring1D _sprT = new SkydiveMotion.Spring1D(0.0);
        private double _curCardW = ORB_SIZE;
        private double _curCardH = ORB_SIZE;
        private double _targetCardW = ORB_SIZE;
        private double _targetCardH = ORB_SIZE;
        private double _curLeft = 0.0;
        private double _curTop = 0.0;
        private double _targetLeft = 0.0;
        private double _targetTop = 0.0;
        private bool _posInitialized = false;

        public bool AffinityOk { get; private set; }
        public uint AffinityValue { get; private set; }

        public AnswerCardWindow()
        {
            WindowStyle = WindowStyle.None;
            AllowsTransparency = true;
            Background = Brushes.Transparent;
            Topmost = true;
            ShowInTaskbar = false;
            ShowActivated = false;
            SizeToContent = SizeToContent.Manual;
            ResizeMode = ResizeMode.NoResize;
            Width = ORB_SIZE + SHADOW_L + SHADOW_R;
            Height = ORB_SIZE + SHADOW_T + SHADOW_B;

            _shell = new Grid();
            _shell.Margin = new Thickness(SHADOW_L, SHADOW_T, SHADOW_R, SHADOW_B);
            _slide = new TranslateTransform(0, 6);
            _popScale = new ScaleTransform(0.76, 0.76);
            TransformGroup tg = new TransformGroup();
            tg.Children.Add(_popScale);
            tg.Children.Add(_slide);
            _shell.RenderTransformOrigin = new Point(0.5, 0.5);
            _shell.RenderTransform = tg;
            _shell.Opacity = 0;

            _card = new Border();
            _card.Background = PlatterFill;
            _card.BorderBrush = PlatterRim;
            _card.BorderThickness = new Thickness(0.9);
            _card.CornerRadius = new CornerRadius(ORB_SIZE * 0.5);
            _card.Effect = Theme.WarmShadow(30, 9, 0.28);
            _card.Width = ORB_SIZE;
            _card.Height = ORB_SIZE;
            _card.HorizontalAlignment = HorizontalAlignment.Left;
            _card.VerticalAlignment = VerticalAlignment.Top;
            _card.Cursor = Cursors.Arrow;

            Grid root = new Grid();

            // Whisper-thin inner porcelain highlight
            _innerRim = new Border();
            _innerRim.CornerRadius = new CornerRadius(ORB_SIZE * 0.5 - 1.0);
            _innerRim.BorderBrush = PlatterInnerGlow;
            _innerRim.BorderThickness = new Thickness(1);
            _innerRim.IsHitTestVisible = false;

            // Stage 0 thinking orb centered dot (matches Skydive 00:36.333 & 00:50.000)
            _orbHost = new Grid();
            _orbHost.HorizontalAlignment = HorizontalAlignment.Center;
            _orbHost.VerticalAlignment = VerticalAlignment.Center;
            _orbHost.Visibility = Visibility.Collapsed;
            _orbHost.IsHitTestVisible = false;
            _orbDot = new Ellipse();
            _orbDot.Width = 9.5;
            _orbDot.Height = 9.5;
            _orbDot.Fill = Theme.InkPrimary;
            _orbDot.RenderTransformOrigin = new Point(0.5, 0.5);
            _orbDot.RenderTransform = new ScaleTransform(1.0, 1.0);
            _orbHost.Children.Add(_orbDot);

            // Content body using exact Skydive RasterInkLabelWindows proportions (0.425 * lineH vertical)
            _bodyPanel = new StackPanel { Margin = new Thickness(PAD_H, PAD_V, PAD_H, PAD_V) };
            _scroll = new ScrollViewer();
            _scroll.VerticalScrollBarVisibility = ScrollBarVisibility.Hidden;
            _scroll.HorizontalScrollBarVisibility = ScrollBarVisibility.Disabled;
            _scroll.Content = _bodyPanel;
            _scroll.Background = Brushes.Transparent;

            // Hover-only floating action pill (hidden at rest so the bubble stays airy like Skydive)
            StackPanel actions = new StackPanel { Orientation = Orientation.Horizontal, VerticalAlignment = VerticalAlignment.Center };

            _copyLabel = new TextBlock { Text = "复制", FontFamily = Theme.BodyFont, FontSize = 10.5, Foreground = Theme.InkSecondary };
            _copyBtn = BuildChipButton(_copyLabel, "复制回答内容到剪贴板");
            _copyBtn.Click += delegate { CopyToClipboard(); };

            _pinLabel = new TextBlock { Text = "置顶", FontFamily = Theme.BodyFont, FontSize = 10.5, Foreground = Theme.InkSecondary };
            _pinBtn = BuildChipButton(_pinLabel, "固定位置，防止自动替换");
            _pinBtn.Margin = new Thickness(4, 0, 0, 0);
            _pinBtn.Click += delegate { TogglePin(); };

            TextBlock closeGlyph = new TextBlock { Text = "×", FontFamily = Theme.BodyFont, FontSize = 13, FontWeight = FontWeights.SemiBold, Foreground = Theme.InkSecondary, Margin = new Thickness(0, -1, 0, 0) };
            Button closeBtn = BuildChipButton(closeGlyph, "关闭悬浮气泡");
            closeBtn.Margin = new Thickness(4, 0, 0, 0);
            closeBtn.Click += delegate { HideCard(); };

            actions.Children.Add(_copyBtn);
            actions.Children.Add(_pinBtn);
            actions.Children.Add(closeBtn);

            _hoverActions = new Border();
            _hoverActions.Background = new SolidColorBrush(Color.FromArgb(242, 250, 247, 241));
            _hoverActions.BorderBrush = PlatterRim;
            _hoverActions.BorderThickness = new Thickness(0.9);
            _hoverActions.CornerRadius = new CornerRadius(11);
            _hoverActions.Padding = new Thickness(4, 2.5, 4, 2.5);
            _hoverActions.HorizontalAlignment = HorizontalAlignment.Right;
            _hoverActions.VerticalAlignment = VerticalAlignment.Top;
            _hoverActions.Margin = new Thickness(0, 6, 7, 0);
            _hoverActions.Opacity = 0.0;
            _hoverActions.IsHitTestVisible = false;
            _hoverActions.Effect = Theme.WarmShadow(8, 2, 0.14);
            _hoverActions.Child = actions;

            root.Children.Add(_innerRim);
            root.Children.Add(_orbHost);
            root.Children.Add(_scroll);
            root.Children.Add(_hoverActions);
            _card.Child = root;

            _card.MouseEnter += delegate { if (!_isThinkingOrb) SetHoverActionsVisible(true); };
            _card.MouseLeave += delegate { SetHoverActionsVisible(false); };
            _card.MouseLeftButtonDown += delegate(object s, MouseButtonEventArgs e)
            {
                if (e.LeftButton == MouseButtonState.Pressed && !IsInsideButton(e.OriginalSource as DependencyObject))
                {
                    _userDragged = true;
                    _springTimer.Stop();
                    _sprW.Snap(_curCardW);
                    _sprH.Snap(_curCardH);
                    try
                    {
                        DragMove();
                        _curLeft = _targetLeft = Left;
                        _curTop = _targetTop = Top;
                        _sprL.Snap(_curLeft);
                        _sprT.Snap(_curTop);
                    }
                    catch { }
                }
            };

            _shell.Children.Add(_card);
            Content = _shell;

            _springTimer = new DispatcherTimer(DispatcherPriority.Render);
            _springTimer.Interval = TimeSpan.FromMilliseconds(16);
            _springTimer.Tick += OnSpringTick;

            SourceInitialized += OnSourceInitialized;
        }

        private static bool IsInsideButton(DependencyObject obj)
        {
            DependencyObject cur = obj;
            while (cur != null)
            {
                if (cur is Button) return true;
                cur = VisualTreeHelper.GetParent(cur);
            }
            return false;
        }

        private void SetHoverActionsVisible(bool show)
        {
            _hoverActions.IsHitTestVisible = show;
            DoubleAnimation anim = new DoubleAnimation(show ? 1.0 : 0.0, TimeSpan.FromMilliseconds(show ? 120 : 180));
            _hoverActions.BeginAnimation(OpacityProperty, anim);
        }

        private static Button BuildChipButton(UIElement child, string tip)
        {
            Button btn = new Button();
            btn.Background = Theme.ParchmentChip;
            btn.BorderThickness = new Thickness(0);
            btn.Padding = new Thickness(7, 2, 7, 2);
            btn.Cursor = Cursors.Hand;
            btn.Focusable = false;
            btn.ToolTip = tip;
            btn.Content = child;

            ControlTemplate tpl = new ControlTemplate(typeof(Button));
            FrameworkElementFactory bd = new FrameworkElementFactory(typeof(Border));
            bd.Name = "Bg";
            bd.SetValue(Border.CornerRadiusProperty, new CornerRadius(8.5));
            bd.SetValue(Border.BackgroundProperty, Theme.ParchmentChip);
            bd.SetValue(Border.PaddingProperty, new TemplateBindingExtension(PaddingProperty));
            FrameworkElementFactory cp = new FrameworkElementFactory(typeof(ContentPresenter));
            cp.SetValue(HorizontalAlignmentProperty, HorizontalAlignment.Center);
            cp.SetValue(VerticalAlignmentProperty, VerticalAlignment.Center);
            bd.AppendChild(cp);
            tpl.VisualTree = bd;

            Trigger hover = new Trigger { Property = UIElement.IsMouseOverProperty, Value = true };
            hover.Setters.Add(new Setter(Border.BackgroundProperty, Theme.RimBorder, "Bg"));
            tpl.Triggers.Add(hover);

            btn.Template = tpl;
            return btn;
        }

        private void OnSourceInitialized(object sender, EventArgs e)
        {
            IntPtr hwnd = new WindowInteropHelper(this).Handle;
            NativeMethods.AddExStyle(hwnd, NativeMethods.WS_EX_TOOLWINDOW | NativeMethods.WS_EX_NOACTIVATE);
            uint aff;
            AffinityOk = NativeMethods.ApplyCaptureExclusion(hwnd, out aff);
            AffinityValue = aff;

            PresentationSource src = PresentationSource.FromVisual(this);
            if (src != null && src.CompositionTarget != null)
            {
                _dpiScaleX = src.CompositionTarget.TransformToDevice.M11;
                _dpiScaleY = src.CompositionTarget.TransformToDevice.M22;
            }
        }

        private void CopyToClipboard()
        {
            if (string.IsNullOrEmpty(_rawText)) return;
            try
            {
                Clipboard.SetText(_rawText);
                _copyLabel.Text = "已复制";
                _copyLabel.Foreground = Theme.Sage;
                DispatcherTimer reset = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(1500) };
                reset.Tick += delegate
                {
                    reset.Stop();
                    _copyLabel.Text = "复制";
                    _copyLabel.Foreground = Theme.InkSecondary;
                };
                reset.Start();
            }
            catch { }
        }

        private void TogglePin()
        {
            _pinned = !_pinned;
            Topmost = true;
            _pinLabel.Text = _pinned ? "已置顶" : "置顶";
            _pinLabel.Foreground = _pinned ? Theme.Terracotta : Theme.InkSecondary;
        }

        private void StartOrbPulse(bool active)
        {
            ScaleTransform sc = _orbDot.RenderTransform as ScaleTransform;
            if (active)
            {
                DoubleAnimation pulseOp = new DoubleAnimation(0.45, 1.0, TimeSpan.FromMilliseconds(520)) { AutoReverse = true, RepeatBehavior = RepeatBehavior.Forever };
                _orbDot.BeginAnimation(OpacityProperty, pulseOp);
                if (sc != null)
                {
                    DoubleAnimation pulseSc = new DoubleAnimation(0.86, 1.08, TimeSpan.FromMilliseconds(520)) { AutoReverse = true, RepeatBehavior = RepeatBehavior.Forever };
                    sc.BeginAnimation(ScaleTransform.ScaleXProperty, pulseSc);
                    sc.BeginAnimation(ScaleTransform.ScaleYProperty, pulseSc);
                }
            }
            else
            {
                _orbDot.BeginAnimation(OpacityProperty, null);
                _orbDot.Opacity = 1.0;
                if (sc != null)
                {
                    sc.BeginAnimation(ScaleTransform.ScaleXProperty, null);
                    sc.BeginAnimation(ScaleTransform.ScaleYProperty, null);
                    sc.ScaleX = 1.0;
                    sc.ScaleY = 1.0;
                }
            }
        }

        private static InlineUIContainer BuildStreamingDot()
        {
            Ellipse dot = new Ellipse();
            dot.Width = 8.5;
            dot.Height = 8.5;
            dot.Fill = Theme.InkPrimary;
            dot.Margin = new Thickness(5, 0, 0, -1);
            dot.VerticalAlignment = VerticalAlignment.Center;
            DoubleAnimation breathe = new DoubleAnimation(0.42, 1.0, TimeSpan.FromMilliseconds(460))
            {
                AutoReverse = true,
                RepeatBehavior = RepeatBehavior.Forever
            };
            dot.BeginAnimation(OpacityProperty, breathe);
            InlineUIContainer box = new InlineUIContainer(dot);
            box.BaselineAlignment = BaselineAlignment.Center;
            return box;
        }

        private void PopulateStreamingInlines(string text)
        {
            if (_streamBlock == null) return;
            _streamBlock.Inlines.Clear();
            int len = text.Length;
            int tailCount = Math.Min(3, Math.Max(0, len - 1));
            int solidLen = len - tailCount;
            if (solidLen > 0)
            {
                _streamBlock.Inlines.Add(new Run(text.Substring(0, solidLen)) { Foreground = Theme.InkPrimary });
            }
            if (tailCount >= 3)
            {
                _streamBlock.Inlines.Add(new Run(text.Substring(solidLen, 1)) { Foreground = InkTail1 });
                _streamBlock.Inlines.Add(new Run(text.Substring(solidLen + 1, 1)) { Foreground = InkTail2 });
                _streamBlock.Inlines.Add(new Run(text.Substring(solidLen + 2, 1)) { Foreground = InkTail3 });
            }
            else if (tailCount == 2)
            {
                _streamBlock.Inlines.Add(new Run(text.Substring(solidLen, 1)) { Foreground = InkTail1 });
                _streamBlock.Inlines.Add(new Run(text.Substring(solidLen + 1, 1)) { Foreground = InkTail2 });
            }
            else if (tailCount == 1)
            {
                _streamBlock.Inlines.Add(new Run(text.Substring(solidLen, 1)) { Foreground = InkTail1 });
            }
            _streamBlock.Inlines.Add(BuildStreamingDot());
        }

        private void UpdateAnchor(bool hasAnchor, double physX, double physY, double physW, double physH, bool lockFreshQuadrant)
        {
            if (!hasAnchor) return;
            double sx = Math.Max(0.5, _dpiScaleX);
            double sy = Math.Max(0.5, _dpiScaleY);
            _hasAnchor = true;
            _anchorDipX = physX / sx;
            _anchorDipY = physY / sy;
            _anchorDipW = Math.Max(0.0, physW / sx);
            _anchorDipH = Math.Max(0.0, physH / sy);

            if (lockFreshQuadrant || !_quadrantLocked)
            {
                Rect wa = SystemParameters.WorkArea;
                double halfW = _anchorDipW * 0.5;
                double halfH = _anchorDipH * 0.5;
                double spaceRight = (wa.Right - EDGE_PAD) - (_anchorDipX + halfW + ANCHOR_GAP);
                double spaceLeft = (_anchorDipX - halfW - ANCHOR_GAP) - (wa.Left + EDGE_PAD);
                double spaceAbove = (_anchorDipY - halfH - ANCHOR_GAP) - (wa.Top + TOP_PILL_CLEAR);
                double spaceBelow = (wa.Bottom - EDGE_PAD) - (_anchorDipY + halfH + ANCHOR_GAP);

                if (_anchorDipX < wa.Left + wa.Width * 0.5)
                {
                    _preferRight = !(spaceRight < 220.0 && spaceLeft > spaceRight);
                }
                else
                {
                    _preferRight = (spaceLeft < 220.0 && spaceRight > spaceLeft);
                }

                bool nearBottom = (_anchorDipY > wa.Top + wa.Height * 0.66);
                _preferBelow = !(nearBottom && spaceAbove >= Math.Max(150.0, spaceBelow));
                _quadrantLocked = true;
            }
        }

        private void ComputeTargetSize(bool isStreaming)
        {
            if (_isThinkingOrb)
            {
                _targetCardW = ORB_SIZE;
                _targetCardH = ORB_SIZE;
                _scroll.VerticalScrollBarVisibility = ScrollBarVisibility.Hidden;
                return;
            }

            double w;
            if (isStreaming && _streamBlock != null)
            {
                // Measure natural unconstrained single-line width so orb stretches into a pill first, then wraps cleanly.
                TextBlock probe = new TextBlock();
                probe.FontFamily = _streamBlock.FontFamily;
                probe.FontSize = _streamBlock.FontSize;
                probe.Text = _rawText;
                probe.TextWrapping = TextWrapping.NoWrap;
                probe.Measure(new Size(double.PositiveInfinity, double.PositiveInfinity));
                // Include proportional horizontal margins + inline dot (14px) + safety slack
                double naturalW = probe.DesiredSize.Width + PAD_H * 2.0 + 22.0;
                w = Math.Max(MIN_CARD_W, Math.Min(MAX_CARD_W, Math.Ceiling(naturalW)));
            }
            else
            {
                double maxLineW = 0.0;
                string[] lines = (_rawText ?? "").Split('\n');
                for (int i = 0; i < lines.Length; i++)
                {
                    string ln = lines[i].Trim();
                    if (string.IsNullOrEmpty(ln)) continue;
                    TextBlock probe = new TextBlock();
                    probe.FontFamily = Theme.BodyFont;
                    probe.FontSize = ln.StartsWith("#") ? 15.2 : 14.0;
                    probe.Text = ln;
                    probe.TextWrapping = TextWrapping.NoWrap;
                    probe.Measure(new Size(double.PositiveInfinity, double.PositiveInfinity));
                    if (probe.DesiredSize.Width > maxLineW) maxLineW = probe.DesiredSize.Width;
                }
                double padExtra = (_rawText != null && (_rawText.Contains("```") || _rawText.Contains("\n"))) ? (PAD_H * 2.0 + 20.0) : (PAD_H * 2.0 + 8.0);
                w = Math.Max(MIN_CARD_W + 16.0, Math.Min(MAX_CARD_W, Math.Ceiling(maxLineW + padExtra)));
            }

            // _bodyPanel already carries proportional Margin (PAD_H, PAD_V, PAD_H, PAD_V)
            double innerW = Math.Max(56.0, w - 4.0);
            _bodyPanel.Measure(new Size(innerW, double.PositiveInfinity));
            double measuredH = _bodyPanel.DesiredSize.Height + 2.0;
            bool needsScroll = measuredH > MAX_CARD_H;
            _scroll.VerticalScrollBarVisibility = needsScroll ? ScrollBarVisibility.Auto : ScrollBarVisibility.Hidden;
            double h = Math.Max(MIN_CARD_H, Math.Min(MAX_CARD_H, Math.Ceiling(measuredH)));

            _targetCardW = w;
            _targetCardH = h;
        }

        private void ComputeTargetPosition()
        {
            Rect wa = SystemParameters.WorkArea;
            double totalW = _targetCardW + SHADOW_L + SHADOW_R;
            double totalH = _targetCardH + SHADOW_T + SHADOW_B;
            double topMin = wa.Top + TOP_PILL_CLEAR - SHADOW_T;
            double topMax = Math.Max(topMin, wa.Bottom - totalH - EDGE_PAD + SHADOW_B);
            double leftMin = wa.Left + EDGE_PAD - SHADOW_L;
            double leftMax = Math.Max(leftMin, wa.Right - totalW - EDGE_PAD + SHADOW_R);

            if ((_pinned || _userDragged) && _posInitialized)
            {
                _targetLeft = Math.Max(leftMin, Math.Min(leftMax, _curLeft));
                _targetTop = Math.Max(topMin, Math.Min(topMax, _curTop));
                return;
            }

            if (_hasAnchor)
            {
                double halfW = _anchorDipW * 0.5;
                double halfH = _anchorDipH * 0.5;
                double cardLeft;
                double cardTop;
                // Sidebar-hug placement (Skydive 00:36.333): when anchor is inside a narrow left rail (<160 DIP),
                // drop right underneath the item slightly inset from the left edge so it hugs the target without covering it.
                bool inLeftRail = (_anchorDipX < wa.Left + 160.0 && _preferRight && _preferBelow);
                if (inLeftRail)
                {
                    cardLeft = Math.Max(wa.Left + EDGE_PAD, _anchorDipX + Math.Min(halfW, 24.0) + 8.0);
                    cardTop = _anchorDipY + Math.Max(halfH, ANCHOR_GAP_V) + ANCHOR_GAP_V;
                }
                else
                {
                    cardLeft = _preferRight
                        ? (_anchorDipX + halfW + ANCHOR_GAP)
                        : (_anchorDipX - halfW - ANCHOR_GAP - _targetCardW);
                    cardTop = _preferBelow
                        ? (_anchorDipY - Math.Min(18.0, halfH * 0.4))
                        : (_anchorDipY + halfH - _targetCardH);
                }

                double winLeft = cardLeft - SHADOW_L;
                double winTop = cardTop - SHADOW_T;
                _targetLeft = Math.Max(leftMin, Math.Min(leftMax, winLeft));
                _targetTop = Math.Max(topMin, Math.Min(topMax, winTop));
            }
            else
            {
                _targetLeft = Math.Max(leftMin, wa.Right - totalW - 18.0 + SHADOW_R);
                _targetTop = Math.Max(topMin, wa.Top + TOP_PILL_CLEAR + 4.0 - SHADOW_T);
            }
        }

        private void ApplyGeometryNow()
        {
            _card.Width = _curCardW;
            _card.Height = _curCardH;
            // Full pill radius when orb or single-line capsule, plush 19 DIP rounded corners when multi-line card
            double r = (_curCardH <= 50.0) ? Math.Min(21.5, _curCardH * 0.5) : 19.0;
            _card.CornerRadius = new CornerRadius(r);
            _innerRim.CornerRadius = new CornerRadius(Math.Max(4.0, r - 1.0));
            _scroll.MaxHeight = Math.Max(20.0, _curCardH - 2.0);
            Width = _curCardW + SHADOW_L + SHADOW_R;
            Height = _curCardH + SHADOW_T + SHADOW_B;
            Left = _curLeft;
            Top = _curTop;
        }

        private void OnSpringTick(object sender, EventArgs e)
        {
            double now = SkydiveMotion.Now();
            _curCardW = Math.Max(ORB_SIZE, _sprW.EvalPos(now));
            _curCardH = Math.Max(ORB_SIZE, _sprH.EvalPos(now));
            _curLeft = _sprL.EvalPos(now);
            _curTop = _sprT.EvalPos(now);

            if (_sprW.IsSettled(now) && _sprH.IsSettled(now) && _sprL.IsSettled(now) && _sprT.IsSettled(now))
            {
                _curCardW = _targetCardW;
                _curCardH = _targetCardH;
                _curLeft = _targetLeft;
                _curTop = _targetTop;
                _springTimer.Stop();
            }
            ApplyGeometryNow();
            if (_isStreaming) _scroll.ScrollToEnd();
        }

        private void PresentPlatter(bool isFreshAppear, bool startFromOrb)
        {
            double now = SkydiveMotion.Now();
            if (!IsVisible) Show();
            if (isFreshAppear || !_posInitialized)
            {
                if (startFromOrb)
                {
                    // Authentic Skydive bloom: emerge from a 38x38 orb right at the anchor and unfold via closed-form PlatterSpring.
                    _curCardW = ORB_SIZE;
                    _curCardH = ORB_SIZE;
                }
                else
                {
                    _curCardW = Math.Max(ORB_SIZE, _targetCardW * 0.88);
                    _curCardH = Math.Max(ORB_SIZE, _targetCardH * 0.90);
                }
                _curLeft = _targetLeft;
                _curTop = _targetTop;
                _sprW.Snap(_curCardW);
                _sprH.Snap(_curCardH);
                _sprL.Snap(_curLeft);
                _sprT.Snap(_curTop);
                _sprW.Retarget(now, _targetCardW);
                _sprH.Retarget(now, _targetCardH);
                _posInitialized = true;
                ApplyGeometryNow();

                // Use Skydive InkLabelQueue stageDuration (0.45s) & smoothstep-compatible reveal easing
                CubicEase slideEase = new CubicEase { EasingMode = EasingMode.EaseOut };
                _shell.BeginAnimation(OpacityProperty, new DoubleAnimation(0.0, 1.0, TimeSpan.FromMilliseconds(160)));
                _slide.BeginAnimation(TranslateTransform.YProperty, new DoubleAnimation(_preferBelow ? 6.0 : -6.0, 0.0, TimeSpan.FromMilliseconds(220)) { EasingFunction = slideEase });
                _popScale.BeginAnimation(ScaleTransform.ScaleXProperty, new DoubleAnimation(0.84, 1.0, TimeSpan.FromMilliseconds(240)) { EasingFunction = slideEase });
                _popScale.BeginAnimation(ScaleTransform.ScaleYProperty, new DoubleAnimation(0.84, 1.0, TimeSpan.FromMilliseconds(240)) { EasingFunction = slideEase });
            }
            else
            {
                // Velocity-continuous analytical retarget matching PlatterSpring_2 @ 0x14073d050
                _sprW.Retarget(now, _targetCardW);
                _sprH.Retarget(now, _targetCardH);
                _sprL.Retarget(now, _targetLeft);
                _sprT.Retarget(now, _targetTop);
                _shell.Opacity = 1.0;
                _slide.Y = 0.0;
                _popScale.ScaleX = 1.0;
                _popScale.ScaleY = 1.0;
            }
            if (!_springTimer.IsEnabled) _springTimer.Start();
        }

        public void ShowThinkingOrb(bool hasAnchor, double physX, double physY, double physW, double physH)
        {
            _isThinkingOrb = true;
            _isStreaming = false;
            _streamBlock = null;
            _userDragged = false;
            if (!_pinned) _quadrantLocked = false;
            SetHoverActionsVisible(false);

            if (hasAnchor) UpdateAnchor(true, physX, physY, physW, physH, true);
            else if (!_pinned) { _hasAnchor = false; _quadrantLocked = false; }

            _scroll.Visibility = Visibility.Collapsed;
            _orbHost.Visibility = Visibility.Visible;
            StartOrbPulse(true);

            ComputeTargetSize(false);
            ComputeTargetPosition();
            PresentPlatter(true, true);
        }

        public void ShowStreamingAnswer(string text, string title, bool hasAnchor, double physX, double physY, double physW, double physH, bool isNewStream)
        {
            if (string.IsNullOrEmpty(text)) return;
            bool wasVisible = IsVisible && _shell.Opacity > 0.2;
            bool wasOrb = _isThinkingOrb && wasVisible;
            bool startingFresh = isNewStream || (!_isStreaming && !wasOrb) || _streamBlock == null || !wasVisible;

            if (_isThinkingOrb)
            {
                _isThinkingOrb = false;
                StartOrbPulse(false);
                _orbHost.Visibility = Visibility.Collapsed;
                _scroll.Visibility = Visibility.Visible;
            }

            if (startingFresh || _streamBlock == null)
            {
                _isStreaming = true;
                _userDragged = false;
                if (!_pinned && !wasOrb) _quadrantLocked = false;
                _bodyPanel.Children.Clear();
                _streamBlock = new TextBlock();
                _streamBlock.FontFamily = Theme.BodyFont;
                _streamBlock.FontSize = 14.2;
                _streamBlock.Foreground = Theme.InkPrimary;
                _streamBlock.TextWrapping = TextWrapping.Wrap;
                _streamBlock.LineHeight = 14.2 * 1.46;
                _bodyPanel.Children.Add(_streamBlock);
            }

            if (hasAnchor && (!_pinned || startingFresh))
            {
                UpdateAnchor(true, physX, physY, physW, physH, startingFresh && !wasOrb);
            }
            else if (startingFresh && !hasAnchor && !_pinned && !wasOrb)
            {
                _hasAnchor = false;
                _quadrantLocked = false;
            }

            _rawText = text.Replace("\r\n", "\n");
            PopulateStreamingInlines(_rawText);

            ComputeTargetSize(true);
            ComputeTargetPosition();
            PresentPlatter(!wasVisible || (isNewStream && !wasOrb), true);
            _scroll.ScrollToEnd();
        }

        public void ShowAnswer(string text, string title, bool hasAnchor, double physX, double physY, double physW, double physH)
        {
            if (string.IsNullOrWhiteSpace(text)) return;
            bool wasStreamingVisible = (_isStreaming || _isThinkingOrb) && IsVisible && _shell.Opacity > 0.4;
            if (_isThinkingOrb)
            {
                _isThinkingOrb = false;
                StartOrbPulse(false);
                _orbHost.Visibility = Visibility.Collapsed;
                _scroll.Visibility = Visibility.Visible;
            }
            _isStreaming = false;
            _streamBlock = null;
            if (!wasStreamingVisible)
            {
                _userDragged = false;
                if (!_pinned) _quadrantLocked = false;
            }

            if (hasAnchor && !_pinned)
            {
                UpdateAnchor(true, physX, physY, physW, physH, !wasStreamingVisible);
            }
            else if (!wasStreamingVisible && !hasAnchor && !_pinned)
            {
                _hasAnchor = false;
                _quadrantLocked = false;
            }

            _rawText = text.Replace("\r\n", "\n").Trim();
            RenderMarkdown(_rawText);

            ComputeTargetSize(false);
            ComputeTargetPosition();
            PresentPlatter(!wasStreamingVisible, false);
            _scroll.ScrollToTop();
        }

        public Dictionary<string, object> GetPlatterMetrics()
        {
            return new Dictionary<string, object>
            {
                { "visible", IsVisible && _shell.Opacity > 0.1 },
                { "thinking_orb", _isThinkingOrb },
                { "streaming", _isStreaming },
                { "left", Math.Round(Left, 1) },
                { "top", Math.Round(Top, 1) },
                { "width", Math.Round(Width, 1) },
                { "height", Math.Round(Height, 1) },
                { "card_w", Math.Round(_curCardW, 1) },
                { "card_h", Math.Round(_curCardH, 1) },
                { "target_w", Math.Round(_targetCardW, 1) },
                { "target_h", Math.Round(_targetCardH, 1) },
                { "corner_radius", Math.Round(_card.CornerRadius.TopLeft, 1) },
                { "has_anchor", _hasAnchor },
                { "prefer_right", _preferRight },
                { "prefer_below", _preferBelow },
                { "hover_opacity", Math.Round(_hoverActions.Opacity, 2) },
                { "text_len", _rawText != null ? _rawText.Length : 0 },
                { "physics", "closed_form_skydive" },
                { "spring_c", SkydiveMotion.SPRING_C },
                { "spring_wd", SkydiveMotion.SPRING_OMEGA_D },
                { "spring_settle_s", SkydiveMotion.SPRING_SETTLE_S },
                { "pad_v", PAD_V },
                { "pad_h", PAD_H },
                { "gap_v", ANCHOR_GAP_V }
            };
        }

        public void HideCard()
        {
            _isStreaming = false;
            _isThinkingOrb = false;
            StartOrbPulse(false);
            _springTimer.Stop();
            _sprW.Snap(_curCardW);
            _sprH.Snap(_curCardH);
            _sprL.Snap(_curLeft);
            _sprT.Snap(_curTop);
            if (!IsVisible) return;
            DoubleAnimation fade = new DoubleAnimation(0.0, TimeSpan.FromMilliseconds(150));
            fade.Completed += delegate
            {
                if (_shell.Opacity < 0.05)
                {
                    Hide();
                    _posInitialized = false;
                    _quadrantLocked = false;
                }
            };
            _shell.BeginAnimation(OpacityProperty, fade);
            _popScale.BeginAnimation(ScaleTransform.ScaleXProperty, new DoubleAnimation(0.92, TimeSpan.FromMilliseconds(140)));
            _popScale.BeginAnimation(ScaleTransform.ScaleYProperty, new DoubleAnimation(0.92, TimeSpan.FromMilliseconds(140)));
        }

        private void RenderMarkdown(string md)
        {
            _bodyPanel.Children.Clear();
            string[] lines = md.Split('\n');
            bool inCode = false;
            StringBuilder codeBuf = new StringBuilder();

            for (int i = 0; i < lines.Length; i++)
            {
                string line = lines[i];
                string trimmed = line.Trim();

                if (trimmed.StartsWith("```"))
                {
                    if (!inCode)
                    {
                        inCode = true;
                        codeBuf.Clear();
                    }
                    else
                    {
                        inCode = false;
                        AddCodeBlock(codeBuf.ToString().TrimEnd('\n'));
                    }
                    continue;
                }
                if (inCode)
                {
                    codeBuf.AppendLine(line);
                    continue;
                }
                if (string.IsNullOrEmpty(trimmed))
                {
                    _bodyPanel.Children.Add(new Border { Height = 5 });
                    continue;
                }
                if (trimmed.StartsWith("### "))
                {
                    AddHeading(trimmed.Substring(4), 13.5);
                }
                else if (trimmed.StartsWith("## "))
                {
                    AddHeading(trimmed.Substring(3), 14.5);
                }
                else if (trimmed.StartsWith("# "))
                {
                    AddHeading(trimmed.Substring(2), 16.0);
                }
                else if (trimmed.StartsWith("> "))
                {
                    AddQuote(trimmed.Substring(2));
                }
                else if (trimmed.StartsWith("- ") || trimmed.StartsWith("* "))
                {
                    AddListItem("•", trimmed.Substring(2));
                }
                else
                {
                    int dotIdx = trimmed.IndexOf(". ");
                    if (dotIdx > 0 && dotIdx <= 3 && IsDigits(trimmed.Substring(0, dotIdx)))
                    {
                        AddListItem(trimmed.Substring(0, dotIdx + 1), trimmed.Substring(dotIdx + 2));
                    }
                    else
                    {
                        TextBlock p = CreateInlineParagraph(trimmed, 14.0, Theme.InkPrimary);
                        p.Margin = new Thickness(0, 1.5, 0, 2.5);
                        _bodyPanel.Children.Add(p);
                    }
                }
            }
            if (inCode && codeBuf.Length > 0)
            {
                AddCodeBlock(codeBuf.ToString().TrimEnd('\n'));
            }
        }

        private static bool IsDigits(string s)
        {
            if (string.IsNullOrEmpty(s)) return false;
            for (int i = 0; i < s.Length; i++)
            {
                if (!char.IsDigit(s[i])) return false;
            }
            return true;
        }

        private void AddHeading(string text, double size)
        {
            TextBlock tb = new TextBlock();
            tb.Text = text;
            tb.FontFamily = Theme.SerifFont;
            tb.FontSize = size;
            tb.FontWeight = FontWeights.Bold;
            tb.Foreground = Theme.InkPrimary;
            tb.TextWrapping = TextWrapping.Wrap;
            tb.Margin = new Thickness(0, 6, 0, 3);
            _bodyPanel.Children.Add(tb);
        }

        private void AddQuote(string text)
        {
            Border b = new Border();
            b.BorderBrush = Theme.Terracotta;
            b.BorderThickness = new Thickness(3, 0, 0, 0);
            b.Padding = new Thickness(9, 3, 4, 3);
            b.Margin = new Thickness(0, 3, 0, 4);
            b.Child = CreateInlineParagraph(text, 12.2, Theme.InkSecondary);
            _bodyPanel.Children.Add(b);
        }

        private void AddListItem(string marker, string text)
        {
            Grid row = new Grid { Margin = new Thickness(2, 2, 0, 2.5) };
            row.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(20) });
            row.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });

            TextBlock mk = new TextBlock();
            mk.Text = marker;
            mk.FontFamily = Theme.MonoFont;
            mk.FontSize = 12;
            mk.FontWeight = FontWeights.SemiBold;
            mk.Foreground = Theme.Terracotta;

            TextBlock content = CreateInlineParagraph(text, 12.6, Theme.InkPrimary);
            Grid.SetColumn(mk, 0);
            Grid.SetColumn(content, 1);
            row.Children.Add(mk);
            row.Children.Add(content);
            _bodyPanel.Children.Add(row);
        }

        private void AddCodeBlock(string code)
        {
            Border box = new Border();
            box.Background = new SolidColorBrush(Color.FromRgb(239, 233, 220));
            box.BorderBrush = Theme.RimBorder;
            box.BorderThickness = new Thickness(1);
            box.CornerRadius = new CornerRadius(8);
            box.Padding = new Thickness(10, 7, 10, 7);
            box.Margin = new Thickness(0, 4, 0, 5);

            TextBlock tb = new TextBlock();
            tb.Text = code;
            tb.FontFamily = Theme.MonoFont;
            tb.FontSize = 11.5;
            tb.Foreground = Theme.InkPrimary;
            tb.TextWrapping = TextWrapping.Wrap;
            box.Child = tb;
            _bodyPanel.Children.Add(box);
        }

        private static TextBlock CreateInlineParagraph(string text, double fontSize, Brush fg)
        {
            TextBlock tb = new TextBlock();
            tb.FontFamily = Theme.BodyFont;
            tb.FontSize = fontSize;
            tb.Foreground = fg;
            tb.TextWrapping = TextWrapping.Wrap;
            tb.LineHeight = fontSize * 1.48;

            int idx = 0;
            while (idx < text.Length)
            {
                int codePos = text.IndexOf('`', idx);
                int boldPos = text.IndexOf("**", idx, StringComparison.Ordinal);
                int next = -1;
                bool isCode = false;
                if (codePos >= 0 && (boldPos < 0 || codePos < boldPos)) { next = codePos; isCode = true; }
                else if (boldPos >= 0) { next = boldPos; isCode = false; }

                if (next < 0)
                {
                    tb.Inlines.Add(new Run(text.Substring(idx)));
                    break;
                }
                if (next > idx)
                {
                    tb.Inlines.Add(new Run(text.Substring(idx, next - idx)));
                }
                if (isCode)
                {
                    int end = text.IndexOf('`', next + 1);
                    if (end < 0)
                    {
                        tb.Inlines.Add(new Run(text.Substring(next)));
                        break;
                    }
                    Run r = new Run(" " + text.Substring(next + 1, end - next - 1) + " ");
                    r.FontFamily = Theme.MonoFont;
                    r.FontSize = fontSize - 0.8;
                    r.Background = Theme.ParchmentChip;
                    r.Foreground = Theme.Terracotta;
                    tb.Inlines.Add(r);
                    idx = end + 1;
                }
                else
                {
                    int end = text.IndexOf("**", next + 2, StringComparison.Ordinal);
                    if (end < 0)
                    {
                        tb.Inlines.Add(new Run(text.Substring(next)));
                        break;
                    }
                    Run r = new Run(text.Substring(next + 2, end - next - 2));
                    r.FontWeight = FontWeights.Bold;
                    tb.Inlines.Add(r);
                    idx = end + 2;
                }
            }
            return tb;
        }
    }

    internal sealed class NoticePillWindow : Window
    {
        private readonly Border _card;
        private readonly Border _accentBar;
        private readonly TextBlock _titleText;
        private readonly TextBlock _detailText;
        private readonly TranslateTransform _slide;
        private readonly DispatcherTimer _hideTimer;
        public bool AffinityOk { get; private set; }
        public uint AffinityValue { get; private set; }

        public NoticePillWindow()
        {
            WindowStyle = WindowStyle.None;
            AllowsTransparency = true;
            Background = Brushes.Transparent;
            Topmost = true;
            ShowInTaskbar = false;
            ShowActivated = false;
            SizeToContent = SizeToContent.WidthAndHeight;
            ResizeMode = ResizeMode.NoResize;

            Grid shell = new Grid();
            shell.Margin = new Thickness(18, 8, 18, 18);
            _slide = new TranslateTransform(0, -8);
            shell.RenderTransform = _slide;
            shell.Opacity = 0;

            _card = new Border();
            _card.Background = Theme.ParchmentCard;
            _card.BorderBrush = Theme.RimBorder;
            _card.BorderThickness = new Thickness(1);
            _card.CornerRadius = new CornerRadius(14);
            _card.MaxWidth = 420;
            _card.MinWidth = 200;
            _card.Padding = new Thickness(12, 8, 14, 8);
            _card.Effect = Theme.WarmShadow(18, 5, 0.20);
            _card.Cursor = Cursors.Hand;
            _card.MouseLeftButtonUp += delegate { HideNotice(); };

            Grid row = new Grid();
            row.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
            row.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });

            _accentBar = new Border();
            _accentBar.Width = 3.5;
            _accentBar.CornerRadius = new CornerRadius(2);
            _accentBar.Background = Theme.Terracotta;
            _accentBar.Margin = new Thickness(0, 2, 10, 2);

            StackPanel texts = new StackPanel();
            _titleText = new TextBlock();
            _titleText.FontFamily = Theme.SerifFont;
            _titleText.FontSize = 12.5;
            _titleText.FontWeight = FontWeights.SemiBold;
            _titleText.Foreground = Theme.InkPrimary;
            _titleText.TextWrapping = TextWrapping.Wrap;

            _detailText = new TextBlock();
            _detailText.FontFamily = Theme.BodyFont;
            _detailText.FontSize = 11.5;
            _detailText.Foreground = Theme.InkSecondary;
            _detailText.TextWrapping = TextWrapping.Wrap;
            _detailText.Margin = new Thickness(0, 2, 0, 0);
            _detailText.Visibility = Visibility.Collapsed;

            texts.Children.Add(_titleText);
            texts.Children.Add(_detailText);
            Grid.SetColumn(_accentBar, 0);
            Grid.SetColumn(texts, 1);
            row.Children.Add(_accentBar);
            row.Children.Add(texts);
            _card.Child = row;
            shell.Children.Add(_card);
            Content = shell;

            _hideTimer = new DispatcherTimer();
            _hideTimer.Tick += delegate
            {
                _hideTimer.Stop();
                HideNotice();
            };

            SourceInitialized += OnSourceInitialized;
        }

        private void OnSourceInitialized(object sender, EventArgs e)
        {
            IntPtr hwnd = new WindowInteropHelper(this).Handle;
            NativeMethods.AddExStyle(hwnd, NativeMethods.WS_EX_TOOLWINDOW | NativeMethods.WS_EX_NOACTIVATE);
            uint aff;
            AffinityOk = NativeMethods.ApplyCaptureExclusion(hwnd, out aff);
            AffinityValue = aff;
        }

        public void ShowNotice(string level, string title, string detail, int ttlMs)
        {
            if (level == "blocked" || level == "error") _accentBar.Background = Theme.Crimson;
            else if (level == "warn") _accentBar.Background = Theme.Amber;
            else _accentBar.Background = Theme.Terracotta;

            _titleText.Text = title ?? "";
            if (!string.IsNullOrEmpty(detail))
            {
                _detailText.Text = detail;
                _detailText.Visibility = Visibility.Visible;
            }
            else
            {
                _detailText.Visibility = Visibility.Collapsed;
            }

            if (!IsVisible) Show();
            UpdateLayout();
            Rect wa = SystemParameters.WorkArea;
            Left = wa.Left + (wa.Width - ActualWidth) / 2.0;
            Top = wa.Top + 50;

            Grid shell = (Grid)Content;
            CubicEase ease = new CubicEase { EasingMode = EasingMode.EaseOut };
            shell.BeginAnimation(OpacityProperty, new DoubleAnimation(0.0, 1.0, TimeSpan.FromMilliseconds(180)));
            _slide.BeginAnimation(TranslateTransform.YProperty, new DoubleAnimation(-8.0, 0.0, TimeSpan.FromMilliseconds(200)) { EasingFunction = ease });

            _hideTimer.Stop();
            if (ttlMs > 0)
            {
                _hideTimer.Interval = TimeSpan.FromMilliseconds(Math.Max(1200, ttlMs));
                _hideTimer.Start();
            }
        }

        public void HideNotice()
        {
            _hideTimer.Stop();
            if (!IsVisible) return;
            Grid shell = (Grid)Content;
            DoubleAnimation fade = new DoubleAnimation(0.0, TimeSpan.FromMilliseconds(160));
            fade.Completed += delegate
            {
                if (shell.Opacity < 0.05) Hide();
            };
            shell.BeginAnimation(OpacityProperty, fade);
            _slide.BeginAnimation(TranslateTransform.YProperty, new DoubleAnimation(-6.0, TimeSpan.FromMilliseconds(160)));
        }
    }

    internal sealed class CapsuleWindow : Window
    {
        private const int HOTKEY_ID = 0x4646;
        private readonly Action<string, Dictionary<string, object>> _sendCommand;
        private readonly Grid _shell;
        private readonly Border _rim;
        private readonly Border _submissionGlow;

        // Expanded Composer elements
        private readonly Grid _composerPanel;
        private readonly Ellipse _composerDot;
        private readonly Border _modeChip;
        private readonly TextBlock _modeChipText;
        private readonly Border _dictateChip;
        private readonly TextBlock _dictateChipText;
        private readonly TextBox _inputBox;
        private readonly TextBlock _placeholderText;
        private readonly TextBlock _composerCaption;
        private readonly StackPanel _composerWaveform;
        private readonly ScaleTransform[] _compBars = new ScaleTransform[4];
        private readonly Button _micBtn;
        private readonly System.Windows.Shapes.Path _micPath;
        private readonly Line _micSlash;
        private readonly Button _dockToggleBtn;
        private readonly Button _composerStopBtn;
        private readonly Button _quitBtn;

        // Compact Top TaskPill elements (Skydive TaskPill + 3-layer TaskWorkingTitle shimmer)
        private readonly Grid _pillPanel;
        private readonly Grid _pillSpinner;
        private readonly RotateTransform _spinnerRot;
        private readonly Ellipse _pillStatusDot;
        private readonly StackPanel _pillWaveform;
        private readonly ScaleTransform[] _pillBars = new ScaleTransform[4];
        private readonly TextBlock _shimmerMid;
        private readonly TextBlock _shimmerLead;
        private readonly TextBlock _shimmerTrail;
        private readonly Storyboard _shimmerBoard;
        private readonly Border _routeChip;
        private readonly TextBlock _routeChipText;
        private readonly Button _pillStopBtn;

        private bool _expanded = true;
        private string _phase = "connecting";
        private string _mode = "preview";
        private bool _micMuted = false;
        private bool _hotkeyRegistered = false;
        private bool _isWorking = false;
        private bool _spinnerRunning = false;
        private bool _shimmerRunning = false;
        private IntPtr _prevForegroundHwnd = IntPtr.Zero;
        private int _focusReleases = 0;

        public bool AffinityOk { get; private set; }
        public uint AffinityValue { get; private set; }

        public CapsuleWindow(Action<string, Dictionary<string, object>> sendCommand)
        {
            _sendCommand = sendCommand;

            WindowStyle = WindowStyle.None;
            AllowsTransparency = true;
            Background = Brushes.Transparent;
            Topmost = true;
            ShowInTaskbar = false;
            ResizeMode = ResizeMode.NoResize;
            Width = 510;
            Height = 132;

            _shell = new Grid();
            _shell.Margin = new Thickness(24, 18, 24, 24);
            _shell.HorizontalAlignment = HorizontalAlignment.Center;
            _shell.VerticalAlignment = VerticalAlignment.Top;

            _rim = new Border();
            _rim.Background = Theme.ParchmentBg;
            _rim.BorderBrush = Theme.RimBorder;
            _rim.BorderThickness = new Thickness(1);
            _rim.CornerRadius = new CornerRadius(18);
            _rim.Effect = Theme.WarmShadow(22, 6, 0.24);
            _rim.Width = 456;
            _rim.MinHeight = 46;

            // Subtle inner glass top rim highlight
            Border innerHighlight = new Border();
            innerHighlight.CornerRadius = new CornerRadius(17);
            innerHighlight.BorderBrush = Theme.InnerLight;
            innerHighlight.BorderThickness = new Thickness(0, 1, 0, 0);
            innerHighlight.IsHitTestVisible = false;

            // Skydive SubmissionGlow (120x2 bottom gradient flash)
            _submissionGlow = new Border();
            _submissionGlow.Width = 136;
            _submissionGlow.Height = 2.2;
            _submissionGlow.CornerRadius = new CornerRadius(1.1);
            _submissionGlow.HorizontalAlignment = HorizontalAlignment.Center;
            _submissionGlow.VerticalAlignment = VerticalAlignment.Bottom;
            _submissionGlow.Margin = new Thickness(0, 0, 0, 1);
            _submissionGlow.Opacity = 0;
            _submissionGlow.IsHitTestVisible = false;
            LinearGradientBrush glowBrush = new LinearGradientBrush();
            glowBrush.StartPoint = new Point(0, 0);
            glowBrush.EndPoint = new Point(1, 0);
            glowBrush.GradientStops.Add(new GradientStop(Color.FromArgb(0, 201, 100, 66), 0.0));
            glowBrush.GradientStops.Add(new GradientStop(Color.FromArgb(215, 201, 100, 66), 0.5));
            glowBrush.GradientStops.Add(new GradientStop(Color.FromArgb(0, 201, 100, 66), 1.0));
            _submissionGlow.Background = glowBrush;

            // === 1. Expanded Bottom Composer Panel ===
            _composerPanel = new Grid();
            _composerPanel.Margin = new Thickness(12, 8, 10, 8);
            _composerPanel.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
            _composerPanel.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });

            Grid topRow = new Grid();
            topRow.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
            topRow.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
            topRow.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });

            StackPanel leftCluster = new StackPanel();
            leftCluster.Orientation = Orientation.Horizontal;
            leftCluster.VerticalAlignment = VerticalAlignment.Center;

            _composerDot = new Ellipse();
            _composerDot.Width = 8;
            _composerDot.Height = 8;
            _composerDot.Fill = Theme.Terracotta;
            _composerDot.Margin = new Thickness(2, 0, 8, 0);

            _modeChipText = new TextBlock();
            _modeChipText.Text = "预演";
            _modeChipText.FontFamily = Theme.MonoFont;
            _modeChipText.FontSize = 10.5;
            _modeChipText.FontWeight = FontWeights.SemiBold;
            _modeChipText.Foreground = Theme.InkSecondary;

            _modeChip = new Border();
            _modeChip.Background = Theme.ParchmentChip;
            _modeChip.CornerRadius = new CornerRadius(9);
            _modeChip.Padding = new Thickness(7, 2.5, 7, 2.5);
            _modeChip.Margin = new Thickness(0, 0, 8, 0);
            _modeChip.Cursor = Cursors.Hand;
            _modeChip.ToolTip = "点击切换 预演 / 实操";
            _modeChip.Child = _modeChipText;
            _modeChip.MouseLeftButtonUp += delegate
            {
                string nextMode = _mode == "live" ? "preview" : "live";
                _sendCommand("set_mode", new Dictionary<string, object> { { "mode", nextMode } });
            };

            _dictateChipText = new TextBlock();
            _dictateChipText.Text = "听写";
            _dictateChipText.FontFamily = Theme.MonoFont;
            _dictateChipText.FontSize = 10.5;
            _dictateChipText.FontWeight = FontWeights.SemiBold;
            _dictateChipText.Foreground = Theme.Sage;

            _dictateChip = new Border();
            _dictateChip.Background = new SolidColorBrush(Color.FromArgb(30, 63, 125, 88));
            _dictateChip.CornerRadius = new CornerRadius(9);
            _dictateChip.Padding = new Thickness(7, 2.5, 7, 2.5);
            _dictateChip.Margin = new Thickness(0, 0, 8, 0);
            _dictateChip.Cursor = Cursors.Hand;
            _dictateChip.ToolTip = "点击进入/退出流式听写直通态（锁鼠标边说边打）";
            _dictateChip.Child = _dictateChipText;
            _dictateChip.MouseLeftButtonUp += delegate
            {
                _sendCommand("toggle_dictation", null);
            };

            leftCluster.Children.Add(_composerDot);
            leftCluster.Children.Add(_modeChip);
            leftCluster.Children.Add(_dictateChip);

            Grid inputHost = new Grid();
            inputHost.VerticalAlignment = VerticalAlignment.Center;

            _placeholderText = new TextBlock();
            _placeholderText.Text = "说话或输入指令… (Enter 发送 / Esc 收起)";
            _placeholderText.FontFamily = Theme.SerifFont;
            _placeholderText.FontSize = 13;
            _placeholderText.Foreground = Theme.InkTertiary;
            _placeholderText.VerticalAlignment = VerticalAlignment.Center;
            _placeholderText.Margin = new Thickness(3, 0, 4, 0);
            _placeholderText.IsHitTestVisible = false;

            _inputBox = new TextBox();
            _inputBox.FontFamily = Theme.BodyFont;
            _inputBox.FontSize = 13;
            _inputBox.Foreground = Theme.InkPrimary;
            _inputBox.CaretBrush = Theme.Terracotta;
            _inputBox.SelectionBrush = Theme.TerracottaSoft;
            _inputBox.Background = Brushes.Transparent;
            _inputBox.BorderThickness = new Thickness(0);
            _inputBox.VerticalContentAlignment = VerticalAlignment.Center;
            _inputBox.Padding = new Thickness(2, 3, 4, 3);
            _inputBox.TextChanged += delegate
            {
                _placeholderText.Visibility = string.IsNullOrEmpty(_inputBox.Text) ? Visibility.Visible : Visibility.Collapsed;
            };
            _inputBox.PreviewKeyDown += OnInputKeyDown;

            inputHost.Children.Add(_placeholderText);
            inputHost.Children.Add(_inputBox);

            StackPanel rightCluster = new StackPanel();
            rightCluster.Orientation = Orientation.Horizontal;
            rightCluster.VerticalAlignment = VerticalAlignment.Center;

            _composerWaveform = BuildWaveform(_compBars, 15, Theme.Terracotta);
            _composerWaveform.Margin = new Thickness(6, 0, 6, 0);

            _micBtn = BuildIconButton(24, "静音 / 取消静音麦克风");
            Grid micGlyph = new Grid { Width = 14, Height = 14 };
            _micPath = new System.Windows.Shapes.Path();
            _micPath.Data = Geometry.Parse("M 7,1.5 A 2.2,2.2 0 0 0 4.8,3.7 L 4.8,7.3 A 2.2,2.2 0 0 0 9.2,7.3 L 9.2,3.7 A 2.2,2.2 0 0 0 7,1.5 Z M 3.2,7.0 A 3.8,3.8 0 0 0 10.8,7.0 M 7,10.8 L 7,13 M 4.8,13 L 9.2,13");
            _micPath.Stroke = Theme.InkSecondary;
            _micPath.StrokeThickness = 1.25;
            _micPath.StrokeStartLineCap = PenLineCap.Round;
            _micPath.StrokeEndLineCap = PenLineCap.Round;
            _micSlash = new Line { X1 = 2, Y1 = 2, X2 = 12, Y2 = 12, Stroke = Theme.Crimson, StrokeThickness = 1.4, Visibility = Visibility.Collapsed };
            micGlyph.Children.Add(_micPath);
            micGlyph.Children.Add(_micSlash);
            _micBtn.Content = micGlyph;
            _micBtn.Click += delegate { _sendCommand("toggle_mic", null); };

            _dockToggleBtn = BuildIconButton(24, "上浮收起到屏幕顶部");
            System.Windows.Shapes.Path upArrow = new System.Windows.Shapes.Path();
            upArrow.Data = Geometry.Parse("M 3,9 L 7,5 L 11,9");
            upArrow.Stroke = Theme.InkSecondary;
            upArrow.StrokeThickness = 1.35;
            upArrow.StrokeStartLineCap = PenLineCap.Round;
            upArrow.StrokeEndLineCap = PenLineCap.Round;
            upArrow.Width = 14;
            upArrow.Height = 14;
            _dockToggleBtn.Content = upArrow;
            _dockToggleBtn.Click += delegate { SetExpanded(false, true); };

            _composerStopBtn = BuildStopButton(24, 9, 1.75, "停止当前任务 (Esc)");
            _composerStopBtn.Margin = new Thickness(4, 0, 0, 0);
            _composerStopBtn.Visibility = Visibility.Collapsed;
            _composerStopBtn.Click += delegate { _sendCommand("stop", null); };

            _quitBtn = BuildIconButton(22, "退出并释放 Titan 双 3090");
            _quitBtn.Margin = new Thickness(2, 0, 0, 0);
            System.Windows.Shapes.Path closeX = new System.Windows.Shapes.Path();
            closeX.Data = Geometry.Parse("M 3.5,3.5 L 10.5,10.5 M 10.5,3.5 L 3.5,10.5");
            closeX.Stroke = Theme.InkTertiary;
            closeX.StrokeThickness = 1.25;
            closeX.StrokeStartLineCap = PenLineCap.Round;
            closeX.StrokeEndLineCap = PenLineCap.Round;
            closeX.Width = 14;
            closeX.Height = 14;
            _quitBtn.Content = closeX;
            _quitBtn.Click += delegate { _sendCommand("quit", null); };

            rightCluster.Children.Add(_composerWaveform);
            rightCluster.Children.Add(_micBtn);
            rightCluster.Children.Add(_dockToggleBtn);
            rightCluster.Children.Add(_composerStopBtn);
            rightCluster.Children.Add(_quitBtn);

            Grid.SetColumn(leftCluster, 0);
            Grid.SetColumn(inputHost, 1);
            Grid.SetColumn(rightCluster, 2);
            topRow.Children.Add(leftCluster);
            topRow.Children.Add(inputHost);
            topRow.Children.Add(rightCluster);

            _composerCaption = new TextBlock();
            _composerCaption.FontFamily = Theme.BodyFont;
            _composerCaption.FontSize = 11.5;
            _composerCaption.Foreground = Theme.InkSecondary;
            _composerCaption.TextTrimming = TextTrimming.CharacterEllipsis;
            _composerCaption.Margin = new Thickness(4, 5, 4, 0);
            _composerCaption.Visibility = Visibility.Collapsed;
            Grid.SetRow(_composerCaption, 1);

            _composerPanel.Children.Add(topRow);
            _composerPanel.Children.Add(_composerCaption);

            // === 2. Compact Top TaskPill Panel (Skydive TaskPill + TaskWorkingTitle) ===
            _pillPanel = new Grid();
            _pillPanel.Margin = new Thickness(11, 5, 6, 5);
            _pillPanel.Visibility = Visibility.Collapsed;
            _pillPanel.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
            _pillPanel.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
            _pillPanel.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
            _pillPanel.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });

            Grid pillIconHost = new Grid { Width = 18, Height = 16, Margin = new Thickness(0, 0, 7, 0), VerticalAlignment = VerticalAlignment.Center };

            // 12x12 Skydive TaskActivity spinning arc (subtle track ring + rotating terracotta arc)
            _pillSpinner = new Grid { Width = 12, Height = 12, HorizontalAlignment = HorizontalAlignment.Center, VerticalAlignment = VerticalAlignment.Center };
            Ellipse trackRing = new Ellipse();
            trackRing.Width = 10.8;
            trackRing.Height = 10.8;
            trackRing.Stroke = new SolidColorBrush(Color.FromArgb(46, 201, 100, 66));
            trackRing.StrokeThickness = 1.4;
            trackRing.HorizontalAlignment = HorizontalAlignment.Center;
            trackRing.VerticalAlignment = VerticalAlignment.Center;

            System.Windows.Shapes.Path arc = new System.Windows.Shapes.Path();
            arc.Width = 12;
            arc.Height = 12;
            arc.Data = Geometry.Parse("M11.375,6 A5.375,5.375 0 1 1 6,0.625");
            arc.Stroke = Theme.Terracotta;
            arc.StrokeThickness = 1.5;
            arc.StrokeStartLineCap = PenLineCap.Round;
            arc.StrokeEndLineCap = PenLineCap.Round;
            _spinnerRot = new RotateTransform(0, 6, 6);
            arc.RenderTransform = _spinnerRot;
            _pillSpinner.Children.Add(trackRing);
            _pillSpinner.Children.Add(arc);

            _pillStatusDot = new Ellipse { Width = 7.5, Height = 7.5, Fill = Theme.Sage, Visibility = Visibility.Collapsed };
            _pillWaveform = BuildWaveform(_pillBars, 12, Theme.Terracotta);
            _pillWaveform.Visibility = Visibility.Collapsed;

            pillIconHost.Children.Add(_pillSpinner);
            pillIconHost.Children.Add(_pillStatusDot);
            pillIconHost.Children.Add(_pillWaveform);

            // 3-layer Skydive TaskWorkingTitle opacity shimmer
            Grid titleHost = new Grid { VerticalAlignment = VerticalAlignment.Center, Cursor = Cursors.Hand };
            titleHost.ToolTip = "点击展开输入胶囊 (Alt+Shift+Space)";
            titleHost.MouseLeftButtonUp += delegate { SetExpanded(true, true); };

            _shimmerMid = BuildShimmerLayer(Theme.InkPrimaryColor, 0.0, 0.25, 0.5, 0.75, 1.0, true);
            _shimmerLead = BuildShimmerLayer(Theme.InkPrimaryColor, 0.0, 0.25, 0.5, -1, -1, false);
            _shimmerTrail = BuildShimmerLayer(Theme.InkPrimaryColor, 0.5, 0.75, 1.0, -1, -1, false);
            titleHost.Children.Add(_shimmerMid);
            titleHost.Children.Add(_shimmerLead);
            titleHost.Children.Add(_shimmerTrail);

            _routeChipText = new TextBlock();
            _routeChipText.FontFamily = Theme.MonoFont;
            _routeChipText.FontSize = 10;
            _routeChipText.FontWeight = FontWeights.SemiBold;
            _routeChipText.Foreground = Theme.Terracotta;
            _routeChip = new Border();
            _routeChip.Background = Theme.TerracottaSoft;
            _routeChip.CornerRadius = new CornerRadius(7);
            _routeChip.Padding = new Thickness(5.5, 1.5, 5.5, 1.5);
            _routeChip.Margin = new Thickness(7, 0, 2, 0);
            _routeChip.VerticalAlignment = VerticalAlignment.Center;
            _routeChip.Visibility = Visibility.Collapsed;
            _routeChip.Child = _routeChipText;

            _pillStopBtn = BuildStopButton(22, 6, 1.333, "停止当前任务 / 退出听写 (Esc)");
            _pillStopBtn.Margin = new Thickness(6, 0, 0, 0);
            _pillStopBtn.Click += delegate
            {
                if (_phase == "dictating") _sendCommand("exit_dictation", null);
                else if (_isWorking) _sendCommand("stop", null);
                else SetExpanded(true, true);
            };

            Grid.SetColumn(pillIconHost, 0);
            Grid.SetColumn(titleHost, 1);
            Grid.SetColumn(_routeChip, 2);
            Grid.SetColumn(_pillStopBtn, 3);
            _pillPanel.Children.Add(pillIconHost);
            _pillPanel.Children.Add(titleHost);
            _pillPanel.Children.Add(_routeChip);
            _pillPanel.Children.Add(_pillStopBtn);

            Grid contentStack = new Grid();
            contentStack.Children.Add(innerHighlight);
            contentStack.Children.Add(_composerPanel);
            contentStack.Children.Add(_pillPanel);
            contentStack.Children.Add(_submissionGlow);
            _rim.Child = contentStack;

            _rim.MouseLeftButtonDown += delegate(object s, MouseButtonEventArgs e)
            {
                if (e.OriginalSource == _rim || e.OriginalSource == innerHighlight)
                {
                    try { DragMove(); } catch { }
                }
            };

            _shell.Children.Add(_rim);
            Content = _shell;

            // Shimmer animation (exact Skydive 3.6s cadence: 2.4s sweep + 1.2s rest)
            _shimmerBoard = new Storyboard { RepeatBehavior = RepeatBehavior.Forever, Duration = new Duration(TimeSpan.FromSeconds(3.6)) };
            AddShimmerKeyframes(_shimmerBoard, _shimmerLead, 0.0, 0.533, 1.067);
            AddShimmerKeyframes(_shimmerBoard, _shimmerMid, 0.667, 1.200, 1.733);
            AddShimmerKeyframes(_shimmerBoard, _shimmerTrail, 1.333, 1.867, 2.400);

            SourceInitialized += OnSourceInitialized;
            Closed += OnWindowClosed;
            PreviewMouseDown += delegate { RememberPreviousForeground(); };
        }

        private void RememberPreviousForeground()
        {
            try
            {
                IntPtr fg = NativeMethods.GetForegroundWindow();
                if (fg != IntPtr.Zero && !NativeMethods.IsOwnProcessWindow(fg))
                {
                    _prevForegroundHwnd = fg;
                }
            }
            catch { }
        }

        public void ReleaseFocusToPreviousWindow()
        {
            try
            {
                Keyboard.ClearFocus();
                IntPtr myHwnd = new WindowInteropHelper(this).Handle;
                if (myHwnd != IntPtr.Zero)
                {
                    NativeMethods.AddExStyle(myHwnd, NativeMethods.WS_EX_NOACTIVATE);
                }
                IntPtr fg = NativeMethods.GetForegroundWindow();
                if (fg == IntPtr.Zero || NativeMethods.IsOwnProcessWindow(fg))
                {
                    IntPtr target = IntPtr.Zero;
                    if (NativeMethods.IsGoodExternalTarget(_prevForegroundHwnd))
                    {
                        target = _prevForegroundHwnd;
                    }
                    else if (myHwnd != IntPtr.Zero)
                    {
                        target = NativeMethods.FindNextExternalVisibleWindow(myHwnd);
                    }
                    if (target != IntPtr.Zero)
                    {
                        NativeMethods.SetForegroundWindow(target);
                        _focusReleases++;
                    }
                }
            }
            catch { }
        }

        public Dictionary<string, object> GetCapsuleMetrics()
        {
            IntPtr fg = NativeMethods.GetForegroundWindow();
            return new Dictionary<string, object>
            {
                { "expanded", _expanded },
                { "own_foreground", NativeMethods.IsOwnProcessWindow(fg) },
                { "focus_releases", _focusReleases }
            };
        }

        private static StackPanel BuildWaveform(ScaleTransform[] outBars, double height, Brush brush)
        {
            StackPanel sp = new StackPanel { Orientation = Orientation.Horizontal, VerticalAlignment = VerticalAlignment.Center };
            for (int i = 0; i < 4; i++)
            {
                ScaleTransform sc = new ScaleTransform(1.0, 0.1875, 0.75, height / 2.0);
                outBars[i] = sc;
                Border bar = new Border();
                bar.Width = 1.6;
                bar.Height = height;
                bar.CornerRadius = new CornerRadius(0.8);
                bar.Background = brush;
                bar.VerticalAlignment = VerticalAlignment.Center;
                if (i > 0) bar.Margin = new Thickness(2.4, 0, 0, 0);
                bar.RenderTransform = sc;
                sp.Children.Add(bar);
            }
            return sp;
        }

        private static TextBlock BuildShimmerLayer(Color ink, double a, double b, double c, double d, double e, bool isMiddle)
        {
            TextBlock tb = new TextBlock();
            tb.FontFamily = Theme.SerifFont;
            tb.FontSize = 12.5;
            tb.FontWeight = FontWeights.Medium;
            tb.TextWrapping = TextWrapping.NoWrap;
            tb.TextTrimming = TextTrimming.CharacterEllipsis;
            tb.VerticalAlignment = VerticalAlignment.Center;
            tb.Text = "正在连接 Titan…";

            Color full = Color.FromArgb(228, ink.R, ink.G, ink.B);
            Color blend = Color.FromArgb(165, ink.R, ink.G, ink.B);
            Color clear = Color.FromArgb(0, ink.R, ink.G, ink.B);

            LinearGradientBrush br = new LinearGradientBrush { StartPoint = new Point(0, 0), EndPoint = new Point(1, 0) };
            if (isMiddle)
            {
                br.GradientStops.Add(new GradientStop(clear, a));
                br.GradientStops.Add(new GradientStop(blend, b));
                br.GradientStops.Add(new GradientStop(full, c));
                br.GradientStops.Add(new GradientStop(blend, d));
                br.GradientStops.Add(new GradientStop(clear, e));
            }
            else if (a == 0.0)
            {
                br.GradientStops.Add(new GradientStop(full, a));
                br.GradientStops.Add(new GradientStop(blend, b));
                br.GradientStops.Add(new GradientStop(clear, c));
            }
            else
            {
                br.GradientStops.Add(new GradientStop(clear, a));
                br.GradientStops.Add(new GradientStop(blend, b));
                br.GradientStops.Add(new GradientStop(full, c));
            }
            tb.Foreground = br;
            return tb;
        }

        private static void AddShimmerKeyframes(Storyboard sb, DependencyObject target, double t0, double t1, double t2)
        {
            DoubleAnimationUsingKeyFrames anim = new DoubleAnimationUsingKeyFrames();
            anim.KeyFrames.Add(new LinearDoubleKeyFrame(1.0, KeyTime.FromTimeSpan(TimeSpan.FromSeconds(t0))));
            anim.KeyFrames.Add(new LinearDoubleKeyFrame(0.36, KeyTime.FromTimeSpan(TimeSpan.FromSeconds(t1))));
            anim.KeyFrames.Add(new LinearDoubleKeyFrame(1.0, KeyTime.FromTimeSpan(TimeSpan.FromSeconds(t2))));
            Storyboard.SetTarget(anim, target);
            Storyboard.SetTargetProperty(anim, new PropertyPath(OpacityProperty));
            sb.Children.Add(anim);
        }

        private static Button BuildIconButton(double size, string tip)
        {
            Button btn = new Button();
            btn.Width = size;
            btn.Height = size;
            btn.Background = Brushes.Transparent;
            btn.BorderThickness = new Thickness(0);
            btn.Cursor = Cursors.Hand;
            btn.Focusable = false;
            btn.ToolTip = tip;

            ControlTemplate tpl = new ControlTemplate(typeof(Button));
            FrameworkElementFactory bd = new FrameworkElementFactory(typeof(Border));
            bd.Name = "Bg";
            bd.SetValue(Border.CornerRadiusProperty, new CornerRadius(size / 2.0));
            bd.SetValue(Border.BackgroundProperty, Brushes.Transparent);
            FrameworkElementFactory cp = new FrameworkElementFactory(typeof(ContentPresenter));
            cp.SetValue(HorizontalAlignmentProperty, HorizontalAlignment.Center);
            cp.SetValue(VerticalAlignmentProperty, VerticalAlignment.Center);
            bd.AppendChild(cp);
            tpl.VisualTree = bd;

            Trigger hover = new Trigger { Property = UIElement.IsMouseOverProperty, Value = true };
            hover.Setters.Add(new Setter(Border.BackgroundProperty, Theme.ParchmentChip, "Bg"));
            tpl.Triggers.Add(hover);

            btn.Template = tpl;
            return btn;
        }

        private static Button BuildStopButton(double size, double squareSize, double squareRadius, string tip)
        {
            Button btn = new Button();
            btn.Width = size;
            btn.Height = size;
            btn.Cursor = Cursors.Hand;
            btn.Focusable = false;
            btn.ToolTip = tip;

            ControlTemplate tpl = new ControlTemplate(typeof(Button));
            FrameworkElementFactory root = new FrameworkElementFactory(typeof(Grid));
            FrameworkElementFactory el = new FrameworkElementFactory(typeof(Ellipse));
            el.Name = "Face";
            el.SetValue(Shape.FillProperty, Theme.StopCircle);
            FrameworkElementFactory sq = new FrameworkElementFactory(typeof(Border));
            sq.SetValue(WidthProperty, squareSize);
            sq.SetValue(HeightProperty, squareSize);
            sq.SetValue(Border.CornerRadiusProperty, new CornerRadius(squareRadius));
            sq.SetValue(Border.BackgroundProperty, Theme.StopGlyph);
            sq.SetValue(HorizontalAlignmentProperty, HorizontalAlignment.Center);
            sq.SetValue(VerticalAlignmentProperty, VerticalAlignment.Center);
            root.AppendChild(el);
            root.AppendChild(sq);
            tpl.VisualTree = root;

            Trigger hover = new Trigger { Property = UIElement.IsMouseOverProperty, Value = true };
            hover.Setters.Add(new Setter(Shape.FillProperty, Theme.StopCircleHover, "Face"));
            tpl.Triggers.Add(hover);

            btn.Template = tpl;
            return btn;
        }

        private void OnSourceInitialized(object sender, EventArgs e)
        {
            IntPtr hwnd = new WindowInteropHelper(this).Handle;
            NativeMethods.AddExStyle(hwnd, NativeMethods.WS_EX_TOOLWINDOW);
            uint aff;
            AffinityOk = NativeMethods.ApplyCaptureExclusion(hwnd, out aff);
            AffinityValue = aff;

            HwndSource src = HwndSource.FromHwnd(hwnd);
            if (src != null)
            {
                src.AddHook(WndProc);
                _hotkeyRegistered = NativeMethods.RegisterHotKey(hwnd, HOTKEY_ID, NativeMethods.MOD_ALT | NativeMethods.MOD_SHIFT | NativeMethods.MOD_NOREPEAT, NativeMethods.VK_SPACE);
            }
            PositionImmediate();
        }

        private void OnWindowClosed(object sender, EventArgs e)
        {
            if (_hotkeyRegistered)
            {
                IntPtr hwnd = new WindowInteropHelper(this).Handle;
                NativeMethods.UnregisterHotKey(hwnd, HOTKEY_ID);
                _hotkeyRegistered = false;
            }
        }

        private IntPtr WndProc(IntPtr hwnd, int msg, IntPtr wParam, IntPtr lParam, ref bool handled)
        {
            if (msg == NativeMethods.WM_ACTIVATE)
            {
                int state = (int)(wParam.ToInt64() & 0xFFFF);
                if (state != 0 && lParam != IntPtr.Zero && NativeMethods.IsGoodExternalTarget(lParam))
                {
                    _prevForegroundHwnd = lParam;
                }
            }
            else if (msg == NativeMethods.WM_HOTKEY && wParam.ToInt32() == HOTKEY_ID)
            {
                if (!_expanded) RememberPreviousForeground();
                SetExpanded(!_expanded, true);
                if (_expanded)
                {
                    NativeMethods.RemoveExStyle(hwnd, NativeMethods.WS_EX_NOACTIVATE);
                    Activate();
                    _inputBox.Focus();
                }
                handled = true;
            }
            return IntPtr.Zero;
        }

        private void OnInputKeyDown(object sender, KeyEventArgs e)
        {
            if (e.Key == Key.Enter && (Keyboard.Modifiers & ModifierKeys.Shift) == 0)
            {
                e.Handled = true;
                string txt = (_inputBox.Text ?? "").Trim();
                if (!string.IsNullOrEmpty(txt))
                {
                    _inputBox.Text = "";
                    FlashSubmissionGlow();
                    SetExpanded(false, true);
                    ReleaseFocusToPreviousWindow();
                    _sendCommand("submit", new Dictionary<string, object> { { "text", txt } });
                }
            }
            else if (e.Key == Key.Escape)
            {
                e.Handled = true;
                if (!string.IsNullOrEmpty(_inputBox.Text))
                {
                    _inputBox.Text = "";
                }
                else if (_isWorking)
                {
                    _sendCommand("stop", null);
                }
                else
                {
                    SetExpanded(false, true);
                }
            }
        }

        public void FlashSubmissionGlow()
        {
            DoubleAnimationUsingKeyFrames anim = new DoubleAnimationUsingKeyFrames();
            anim.KeyFrames.Add(new LinearDoubleKeyFrame(1.0, KeyTime.FromTimeSpan(TimeSpan.FromMilliseconds(90))));
            anim.KeyFrames.Add(new LinearDoubleKeyFrame(0.0, KeyTime.FromTimeSpan(TimeSpan.FromMilliseconds(320))));
            _submissionGlow.BeginAnimation(OpacityProperty, anim);
        }

        public Point GetPillCenterDip()
        {
            return new Point(Left + Width / 2.0, Top + (_expanded ? 42.0 : 34.0));
        }

        private void PositionImmediate()
        {
            Rect wa = SystemParameters.WorkArea;
            Left = Math.Max(wa.Left + 8.0, wa.Left + (wa.Width - Width) / 2.0);
            Top = _expanded ? Math.Max(wa.Top + 12.0, wa.Bottom - 98.0) : (wa.Top + 6.0);
        }

        public void EnsureVisible(bool expand)
        {
            if (expand) RememberPreviousForeground();
            if (!IsVisible) Show();
            if (WindowState == WindowState.Minimized) WindowState = WindowState.Normal;
            Topmost = false;
            Topmost = true;
            SetExpanded(expand, false);
            if (expand)
            {
                IntPtr h = new WindowInteropHelper(this).Handle;
                if (h != IntPtr.Zero) NativeMethods.RemoveExStyle(h, NativeMethods.WS_EX_NOACTIVATE);
                Activate();
                _inputBox.Focus();
            }
        }

        public void ToggleExpandedFromTray()
        {
            EnsureVisible(!_expanded);
        }

        public void SetExpanded(bool expand, bool animate)
        {
            if (_expanded == expand && animate) return;
            _expanded = expand;

            _composerPanel.Visibility = _expanded ? Visibility.Visible : Visibility.Collapsed;
            _pillPanel.Visibility = _expanded ? Visibility.Collapsed : Visibility.Visible;

            if (_expanded)
            {
                IntPtr h = new WindowInteropHelper(this).Handle;
                if (h != IntPtr.Zero) NativeMethods.RemoveExStyle(h, NativeMethods.WS_EX_NOACTIVATE);
            }
            else
            {
                ReleaseFocusToPreviousWindow();
            }

            Rect wa = SystemParameters.WorkArea;
            double targetLeft = Math.Max(wa.Left + 8.0, wa.Left + (wa.Width - Width) / 2.0);
            double targetTop = _expanded ? Math.Max(wa.Top + 12.0, wa.Bottom - 98.0) : (wa.Top + 6.0);
            double targetRimW = _expanded ? 456.0 : 344.0;
            double targetRimMinH = _expanded ? 46.0 : 34.0;

            _rim.MinHeight = targetRimMinH;
            _rim.CornerRadius = new CornerRadius(_expanded ? 18.0 : 17.0);

            double fromTop = double.IsNaN(Top) ? targetTop : Top;
            double fromLeft = double.IsNaN(Left) ? targetLeft : Left;
            double fromRimW = (_rim.ActualWidth > 10 && !double.IsNaN(_rim.ActualWidth))
                ? _rim.ActualWidth
                : (double.IsNaN(_rim.Width) ? targetRimW : _rim.Width);

            if (!animate || double.IsNaN(Top) || double.IsNaN(Left))
            {
                BeginAnimation(TopProperty, null);
                BeginAnimation(LeftProperty, null);
                _rim.BeginAnimation(WidthProperty, null);
                Left = targetLeft;
                Top = targetTop;
                _rim.Width = targetRimW;
                return;
            }

            Duration dur = new Duration(TimeSpan.FromMilliseconds(300));
            CubicEase ease = new CubicEase { EasingMode = EasingMode.EaseInOut };
            BeginAnimation(TopProperty, new DoubleAnimation(fromTop, targetTop, dur) { EasingFunction = ease });
            BeginAnimation(LeftProperty, new DoubleAnimation(fromLeft, targetLeft, dur) { EasingFunction = ease });
            _rim.BeginAnimation(WidthProperty, new DoubleAnimation(fromRimW, targetRimW, dur) { EasingFunction = ease });
        }

        public void ApplyState(string phase, string title, string subtitle, string mode, string route, int cachedPct, bool idlePaused, bool micMuted)
        {
            _phase = phase ?? "ready";
            _mode = (mode == "live") ? "live" : "preview";
            _micMuted = micMuted;
            bool isDictating = (_phase == "dictating");
            _isWorking = (_phase == "working" || _phase == "steered" || _phase == "fast_tool");

            // Update mode & dictation chips
            _modeChipText.Text = (_mode == "live") ? "实操" : "预演";
            _modeChip.Background = (_mode == "live") ? Theme.TerracottaSoft : Theme.ParchmentChip;
            _modeChipText.Foreground = (_mode == "live") ? Theme.Terracotta : Theme.InkSecondary;

            _dictateChipText.Text = isDictating ? "听写中" : "听写";
            _dictateChip.Background = isDictating
                ? new SolidColorBrush(Color.FromArgb(62, 63, 125, 88))
                : new SolidColorBrush(Color.FromArgb(26, 63, 125, 88));
            _dictateChipText.Foreground = Theme.Sage;

            // Update mic mute visuals
            _micSlash.Visibility = _micMuted ? Visibility.Visible : Visibility.Collapsed;
            _micPath.Stroke = _micMuted ? Theme.InkTertiary : Theme.InkSecondary;

            // Update status text in 3-layer shimmer
            string pillLabel = !string.IsNullOrEmpty(title) ? title : _phase;
            _shimmerMid.Text = pillLabel;
            _shimmerLead.Text = pillLabel;
            _shimmerTrail.Text = pillLabel;

            if (!string.IsNullOrEmpty(subtitle))
            {
                _composerCaption.Text = subtitle;
                _composerCaption.Visibility = Visibility.Visible;
            }
            else if (!_isWorking && !isDictating)
            {
                _composerCaption.Visibility = Visibility.Collapsed;
            }

            // Route badge (S1 / S2 / Qwen3-ASR / Dictating / Fast)
            if (isDictating || route == "dictating")
            {
                _routeChipText.Text = "听写直通";
                _routeChip.Background = new SolidColorBrush(Color.FromArgb(46, 63, 125, 88));
                _routeChipText.Foreground = Theme.Sage;
                _routeChip.Visibility = Visibility.Visible;
            }
            else if (route == "think")
            {
                _routeChipText.Text = cachedPct > 0 ? string.Format("S2·{0}%", cachedPct) : "S2";
                _routeChip.Background = new SolidColorBrush(Color.FromArgb(38, 185, 119, 46));
                _routeChipText.Foreground = Theme.Amber;
                _routeChip.Visibility = Visibility.Visible;
            }
            else if (route == "fast")
            {
                _routeChipText.Text = cachedPct > 0 ? string.Format("S1·{0}%", cachedPct) : "S1";
                _routeChip.Background = Theme.TerracottaSoft;
                _routeChipText.Foreground = Theme.Terracotta;
                _routeChip.Visibility = Visibility.Visible;
            }
            else if (route == "qwen_asr" || _phase == "refining")
            {
                _routeChipText.Text = "精听";
                _routeChip.Background = new SolidColorBrush(Color.FromArgb(34, 63, 125, 88));
                _routeChipText.Foreground = Theme.Sage;
                _routeChip.Visibility = Visibility.Visible;
            }
            else if (route == "router" || _phase == "routing")
            {
                _routeChipText.Text = "路由";
                _routeChip.Background = Theme.TerracottaSoft;
                _routeChipText.Foreground = Theme.Terracotta;
                _routeChip.Visibility = Visibility.Visible;
            }
            else if (route == "asr" || _phase == "hearing")
            {
                _routeChipText.Text = "听译";
                _routeChip.Background = new SolidColorBrush(Color.FromArgb(34, 63, 125, 88));
                _routeChipText.Foreground = Theme.Sage;
                _routeChip.Visibility = Visibility.Visible;
            }
            else if (_phase == "fast_tool")
            {
                _routeChipText.Text = "快通道";
                _routeChip.Background = new SolidColorBrush(Color.FromArgb(34, 63, 125, 88));
                _routeChipText.Foreground = Theme.Sage;
                _routeChip.Visibility = Visibility.Visible;
            }
            else
            {
                _routeChip.Visibility = Visibility.Collapsed;
            }

            bool spinning = (
                _phase == "connecting" || _phase == "prewarming" || _phase == "reconnecting"
                || _phase == "refining" || _phase == "routing"
                || _phase == "working" || _phase == "steered"
            );
            bool listening = (_phase == "listening" || _phase == "ready" || _phase == "hearing" || isDictating);

            _pillSpinner.Visibility = spinning ? Visibility.Visible : Visibility.Collapsed;
            _pillWaveform.Visibility = (!spinning && listening && !idlePaused && !_micMuted) ? Visibility.Visible : Visibility.Collapsed;
            _pillStatusDot.Visibility = (!spinning && _pillWaveform.Visibility != Visibility.Visible) ? Visibility.Visible : Visibility.Collapsed;

            if (_phase == "error") _pillStatusDot.Fill = _composerDot.Fill = Theme.Crimson;
            else if (isDictating || _phase == "fast_tool" || _phase == "hearing") _pillStatusDot.Fill = _composerDot.Fill = Theme.Sage;
            else if (idlePaused) _pillStatusDot.Fill = _composerDot.Fill = Theme.InkTertiary;
            else if (listening) _pillStatusDot.Fill = _composerDot.Fill = Theme.Sage;
            else _pillStatusDot.Fill = _composerDot.Fill = Theme.Terracotta;

            _composerStopBtn.Visibility = (_isWorking || isDictating) ? Visibility.Visible : Visibility.Collapsed;
            _pillStopBtn.Visibility = (_isWorking || spinning || isDictating) ? Visibility.Visible : Visibility.Collapsed;

            if (spinning)
            {
                if (!_spinnerRunning)
                {
                    _spinnerRunning = true;
                    DoubleAnimation spinAnim = new DoubleAnimation(0.0, 360.0, TimeSpan.FromSeconds(0.95));
                    spinAnim.RepeatBehavior = RepeatBehavior.Forever;
                    _spinnerRot.BeginAnimation(RotateTransform.AngleProperty, spinAnim);
                }
                if (!_shimmerRunning)
                {
                    _shimmerRunning = true;
                    _shimmerBoard.Begin(this, true);
                }
            }
            else
            {
                if (_spinnerRunning)
                {
                    _spinnerRunning = false;
                    _spinnerRot.BeginAnimation(RotateTransform.AngleProperty, null);
                    _spinnerRot.Angle = 0.0;
                }
                if (_shimmerRunning)
                {
                    _shimmerRunning = false;
                    _shimmerBoard.Stop(this);
                }
                _shimmerLead.Opacity = 1.0;
                _shimmerMid.Opacity = 1.0;
                _shimmerTrail.Opacity = 1.0;
            }

            // Skydive dynamic dock transitions: glide up to top TaskPill while connecting/refining/routing/working/dictating;
            if (_phase == "connecting" || _phase == "prewarming" || _phase == "refining" || _phase == "routing"
                || _phase == "working" || _phase == "steered" || _phase == "fast_tool" || isDictating)
            {
                SetExpanded(false, true);
            }
            else if (_phase == "ready")
            {
                SetExpanded(true, true);
            }
        }

        private byte[] _lastSpinnerPixels = null;

        public Dictionary<string, object> CaptureSpinnerSample()
        {
            double dpiX = 96.0, dpiY = 96.0;
            PresentationSource src = PresentationSource.FromVisual(this);
            if (src != null && src.CompositionTarget != null)
            {
                dpiX = 96.0 * src.CompositionTarget.TransformToDevice.M11;
                dpiY = 96.0 * src.CompositionTarget.TransformToDevice.M22;
            }
            int pxW = Math.Max(12, (int)Math.Round(12.0 * dpiX / 96.0));
            int pxH = Math.Max(12, (int)Math.Round(12.0 * dpiY / 96.0));
            int nonEmpty = 0;
            int diffPx = 0;
            uint hash = 2166136261u;
            try
            {
                _pillSpinner.UpdateLayout();
                RenderTargetBitmap rtb = new RenderTargetBitmap(pxW, pxH, dpiX, dpiY, PixelFormats.Pbgra32);
                rtb.Render(_pillSpinner);
                int stride = pxW * 4;
                byte[] buf = new byte[stride * pxH];
                rtb.CopyPixels(buf, stride, 0);
                for (int i = 0; i < buf.Length; i += 4)
                {
                    byte b = buf[i], g = buf[i + 1], r = buf[i + 2], a = buf[i + 3];
                    if (a > 16) nonEmpty++;
                    hash ^= b; hash *= 16777619u;
                    hash ^= g; hash *= 16777619u;
                    hash ^= r; hash *= 16777619u;
                    hash ^= a; hash *= 16777619u;
                    if (_lastSpinnerPixels != null && _lastSpinnerPixels.Length == buf.Length)
                    {
                        if (Math.Abs(b - _lastSpinnerPixels[i]) >= 8
                            || Math.Abs(g - _lastSpinnerPixels[i + 1]) >= 8
                            || Math.Abs(r - _lastSpinnerPixels[i + 2]) >= 8
                            || Math.Abs(a - _lastSpinnerPixels[i + 3]) >= 8)
                        {
                            diffPx++;
                        }
                    }
                }
                _lastSpinnerPixels = buf;
            }
            catch { }

            return new Dictionary<string, object>
            {
                { "phase", _phase },
                { "running", _spinnerRunning },
                { "visible", _pillSpinner.Visibility == Visibility.Visible },
                { "angle", Math.Round(_spinnerRot.Angle, 2) },
                { "px_w", pxW },
                { "px_h", pxH },
                { "non_empty_px", nonEmpty },
                { "diff_px", diffPx },
                { "hash", hash.ToString("x8") }
            };
        }

        public void ApplyCaption(string text, bool isFinal)
        {
            if (string.IsNullOrEmpty(text)) return;
            string line = (isFinal ? "「" + text + "」" : text + "…");
            _composerCaption.Text = line;
            _composerCaption.Visibility = Visibility.Visible;
            if (!_expanded && (_phase == "listening" || _phase == "ready"))
            {
                string shortText = line.Length > 24 ? line.Substring(0, 23) + "…" : line;
                _shimmerMid.Text = shortText;
                _shimmerLead.Text = shortText;
                _shimmerTrail.Text = shortText;
            }
        }

        public void ApplyMicBars(double[] bars)
        {
            if (bars == null || bars.Length < 4) return;
            for (int i = 0; i < 4; i++)
            {
                double v = _micMuted ? 0.14 : (0.18 + 0.82 * Math.Max(0.0, Math.Min(1.0, bars[i])));
                _compBars[i].ScaleY = v;
                _pillBars[i].ScaleY = v;
            }
        }
    }

    internal sealed class HudApp : Application
    {
        private readonly int _port;
        private readonly string _token;
        private readonly bool _demoMode;
        private readonly bool _selftestMode;
        private readonly JavaScriptSerializer _json = new JavaScriptSerializer();

        private OverlayWindow _overlay;
        private NoticePillWindow _notice;
        private AnswerCardWindow _answerCard;
        private CapsuleWindow _capsule;

        private System.Windows.Forms.NotifyIcon _trayIcon;
        private System.Drawing.Icon _trayIconHandle;
        private IntPtr _trayHicon = IntPtr.Zero;

        private TcpClient _tcp;
        private StreamWriter _writer;
        private readonly object _writeLock = new object();
        private volatile bool _stopping = false;

        // Skydive-aligned runtime WDA/WS_EX_TRANSPARENT/fullscreen watchdog (GetWindowDisplayAffinity_1 + SHQueryUserNotifState_1)
        private DispatcherTimer _guardTimer;
        private int _guardChecks = 0;
        private int _guardRepairs = 0;
        private bool _guardWdaAllOk = true;
        private bool _guardOverlayTransOk = true;
        private bool _guardFullScreenD3D = false;

        public HudApp(int port, string token, bool demoMode, bool selftestMode)
        {
            _port = port;
            _token = token ?? "";
            _demoMode = demoMode;
            _selftestMode = selftestMode;
            ShutdownMode = ShutdownMode.OnExplicitShutdown;
            DispatcherUnhandledException += OnDispatcherUnhandledException;
            AppDomain.CurrentDomain.UnhandledException += OnDomainUnhandledException;
        }

        internal static void LogCrash(string where, object err)
        {
            try
            {
                string exeDir = System.IO.Path.GetDirectoryName(Assembly.GetExecutingAssembly().Location) ?? ".";
                string runsDir = System.IO.Path.GetFullPath(System.IO.Path.Combine(exeDir, "..", "..", "runs"));
                if (!Directory.Exists(runsDir)) Directory.CreateDirectory(runsDir);
                string logPath = System.IO.Path.Combine(runsDir, "hud-crash.log");
                string line = string.Format(
                    "[{0}] [{1}] {2}{3}",
                    DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss.fff"),
                    where,
                    err != null ? err.ToString() : "(null)",
                    Environment.NewLine
                );
                File.AppendAllText(logPath, line, Encoding.UTF8);
            }
            catch { }
        }

        private void OnDispatcherUnhandledException(object sender, DispatcherUnhandledExceptionEventArgs e)
        {
            LogCrash("DispatcherUnhandledException", e.Exception);
            e.Handled = true;
        }

        private void OnDomainUnhandledException(object sender, UnhandledExceptionEventArgs e)
        {
            LogCrash("DomainUnhandledException", e.ExceptionObject);
            DisposeTrayIcon();
        }

        private void InitTrayIcon()
        {
            if (_selftestMode) return;
            try
            {
                using (System.Drawing.Bitmap bmp = new System.Drawing.Bitmap(32, 32))
                using (System.Drawing.Graphics g = System.Drawing.Graphics.FromImage(bmp))
                {
                    g.SmoothingMode = System.Drawing.Drawing2D.SmoothingMode.AntiAlias;
                    g.Clear(System.Drawing.Color.Transparent);
                    using (System.Drawing.SolidBrush bg = new System.Drawing.SolidBrush(System.Drawing.Color.FromArgb(255, 246, 242, 233)))
                    using (System.Drawing.Pen rim = new System.Drawing.Pen(System.Drawing.Color.FromArgb(255, 201, 100, 66), 3.0f))
                    using (System.Drawing.SolidBrush dot = new System.Drawing.SolidBrush(System.Drawing.Color.FromArgb(255, 201, 100, 66)))
                    {
                        g.FillEllipse(bg, 2, 2, 28, 28);
                        g.DrawEllipse(rim, 3, 3, 26, 26);
                        g.FillEllipse(dot, 11, 11, 10, 10);
                    }
                    _trayHicon = bmp.GetHicon();
                    _trayIconHandle = System.Drawing.Icon.FromHandle(_trayHicon);
                }

                System.Windows.Forms.ContextMenu menu = new System.Windows.Forms.ContextMenu();
                menu.MenuItems.Add("唤出 / 收起胶囊 (Alt+Shift+Space)", delegate
                {
                    Dispatcher.BeginInvoke(new Action(delegate { if (_capsule != null) _capsule.ToggleExpandedFromTray(); }));
                });
                menu.MenuItems.Add("切换流式听写直通态", delegate
                {
                    SendCommand("toggle_dictation", null);
                });
                menu.MenuItems.Add("停止当前任务 (Esc)", delegate
                {
                    SendCommand("stop", null);
                });
                menu.MenuItems.Add("-");
                menu.MenuItems.Add("退出并释放 Titan 双 3090", delegate
                {
                    _stopping = true;
                    SendCommand("quit", null);
                    Dispatcher.BeginInvoke(new Action(delegate
                    {
                        DispatcherTimer forceQuit = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(400) };
                        forceQuit.Tick += delegate
                        {
                            forceQuit.Stop();
                            Shutdown();
                        };
                        forceQuit.Start();
                    }));
                });

                _trayIcon = new System.Windows.Forms.NotifyIcon();
                _trayIcon.Icon = _trayIconHandle;
                _trayIcon.Text = "Freefall 语音助手 (点击唤出胶囊)";
                _trayIcon.ContextMenu = menu;
                _trayIcon.MouseClick += delegate(object s, System.Windows.Forms.MouseEventArgs me)
                {
                    if (me.Button == System.Windows.Forms.MouseButtons.Left)
                    {
                        Dispatcher.BeginInvoke(new Action(delegate { if (_capsule != null) _capsule.EnsureVisible(true); }));
                    }
                };
                _trayIcon.Visible = true;
            }
            catch (Exception ex)
            {
                LogCrash("InitTrayIcon", ex);
                DisposeTrayIcon();
            }
        }

        private void UpdateTrayTip(string phase, string title)
        {
            if (_trayIcon == null) return;
            try
            {
                string s = "Freefall · " + (!string.IsNullOrEmpty(title) ? title : (phase ?? "就绪"));
                if (s.Length > 60) s = s.Substring(0, 59) + "…";
                _trayIcon.Text = s;
            }
            catch { }
        }

        private void DisposeTrayIcon()
        {
            try
            {
                if (_trayIcon != null)
                {
                    _trayIcon.Visible = false;
                    _trayIcon.Dispose();
                    _trayIcon = null;
                }
            }
            catch { }
            try
            {
                if (_trayIconHandle != null)
                {
                    _trayIconHandle.Dispose();
                    _trayIconHandle = null;
                }
            }
            catch { }
            if (_trayHicon != IntPtr.Zero)
            {
                try { NativeMethods.DestroyIcon(_trayHicon); } catch { }
                _trayHicon = IntPtr.Zero;
            }
        }

        protected override void OnExit(ExitEventArgs e)
        {
            if (_guardTimer != null)
            {
                _guardTimer.Stop();
                _guardTimer = null;
            }
            DisposeTrayIcon();
            base.OnExit(e);
        }

        private void RunSecurityAndFullscreenWatchdog()
        {
            _guardChecks++;
            uint a1, a2, a3, a4;
            bool t1, tDummy;
            bool r1, r2, r3, r4;
            bool ok1 = NativeMethods.VerifyAndReassertSecurity(new WindowInteropHelper(_overlay).Handle, true, out a1, out t1, out r1);
            bool ok2 = NativeMethods.VerifyAndReassertSecurity(new WindowInteropHelper(_capsule).Handle, false, out a2, out tDummy, out r2);
            bool ok3 = NativeMethods.VerifyAndReassertSecurity(new WindowInteropHelper(_notice).Handle, false, out a3, out tDummy, out r3);
            bool ok4 = NativeMethods.VerifyAndReassertSecurity(new WindowInteropHelper(_answerCard).Handle, false, out a4, out tDummy, out r4);
            if (r1 || r2 || r3 || r4) _guardRepairs++;
            _guardWdaAllOk = ok1 && ok2 && ok3 && ok4;
            _guardOverlayTransOk = t1;

            bool fsNow = NativeMethods.IsD3DFullScreenActive();
            if (fsNow != _guardFullScreenD3D)
            {
                _guardFullScreenD3D = fsNow;
                IntPtr fg = NativeMethods.GetForegroundWindow();
                IntPtr insertAfter = fsNow ? NativeMethods.HWND_NOTOPMOST : NativeMethods.HWND_TOPMOST;
                Window[] wins = new Window[] { _overlay, _capsule, _notice, _answerCard };
                for (int i = 0; i < wins.Length; i++)
                {
                    IntPtr h = new WindowInteropHelper(wins[i]).Handle;
                    if (h != IntPtr.Zero && h != fg)
                    {
                        NativeMethods.SetWindowPos(h, insertAfter, 0, 0, 0, 0, NativeMethods.SWP_NOSIZE | NativeMethods.SWP_NOMOVE | NativeMethods.SWP_NOACTIVATE);
                    }
                }
            }
        }

        protected override void OnStartup(StartupEventArgs e)
        {
            base.OnStartup(e);
            _overlay = new OverlayWindow();
            _notice = new NoticePillWindow();
            _answerCard = new AnswerCardWindow();
            _capsule = new CapsuleWindow(SendCommand);
            InitTrayIcon();

            _overlay.Show();
            _capsule.Show();
            // Briefly touch NoticePill and AnswerCard handles so WDA_EXCLUDEFROMCAPTURE is applied upfront
            _notice.Show();
            _notice.Hide();
            _answerCard.Show();
            _answerCard.Hide();

            RunSecurityAndFullscreenWatchdog();
            _guardTimer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(1500) };
            _guardTimer.Tick += delegate { RunSecurityAndFullscreenWatchdog(); };
            _guardTimer.Start();

            if (_selftestMode)
            {
                _overlay.ShowSelftestProbe();
                _capsule.ApplyState("ready", "隐身自检中", "WDA_EXCLUDEFROMCAPTURE 验证", "preview", "", 0, false, false);
                _capsule.SetExpanded(true, false);
            }

            if (_port > 0)
            {
                Thread t = new Thread(BridgeLoop);
                t.IsBackground = true;
                t.Start();
            }
            else if (_demoMode)
            {
                StartDemoSequence();
            }
        }

        private void BridgeLoop()
        {
            try
            {
                _tcp = new TcpClient();
                _tcp.NoDelay = true;
                _tcp.Connect("127.0.0.1", _port);
                NetworkStream ns = _tcp.GetStream();
                StreamReader reader = new StreamReader(ns, Encoding.UTF8);
                _writer = new StreamWriter(ns, new UTF8Encoding(false)) { AutoFlush = true };

                SendRaw(new Dictionary<string, object>
                {
                    { "type", "hello" },
                    { "role", "hud" },
                    { "token", _token }
                });

                Dispatcher.BeginInvoke(new Action(delegate
                {
                    bool allOk = _overlay.AffinityOk && _capsule.AffinityOk && _notice.AffinityOk && _answerCard.AffinityOk;
                    SendRaw(new Dictionary<string, object>
                    {
                        { "type", "hud_ready" },
                        { "affinity_ok", allOk },
                        { "answer_affinity_ok", _answerCard.AffinityOk },
                        { "tray_ok", _trayIcon != null },
                        { "cursor_asset", _overlay.UsesSkydiveCursor ? "skydive_2x_png" : "vector_fallback" },
                        { "affinity", (int)_overlay.AffinityValue },
                        { "dpi_scale_x", Math.Round(_overlay.DpiScaleX, 3) },
                        { "dpi_scale_y", Math.Round(_overlay.DpiScaleY, 3) },
                        { "screen_w", (int)Math.Round(SystemParameters.PrimaryScreenWidth * _overlay.DpiScaleX) },
                        { "screen_h", (int)Math.Round(SystemParameters.PrimaryScreenHeight * _overlay.DpiScaleY) }
                    });
                }));

                string line;
                while (!_stopping && (line = reader.ReadLine()) != null)
                {
                    if (string.IsNullOrWhiteSpace(line)) continue;
                    Dictionary<string, object> ev = null;
                    try { ev = _json.Deserialize<Dictionary<string, object>>(line); }
                    catch { continue; }
                    if (ev == null) continue;
                    string kind = GetStr(ev, "type");
                    if (kind == "shutdown")
                    {
                        _stopping = true;
                        Dispatcher.BeginInvoke(new Action(Shutdown));
                        break;
                    }
                    Dispatcher.BeginInvoke(new Action(delegate { HandleEvent(ev); }));
                }
            }
            catch { }
            finally
            {
                if (!_stopping && !_demoMode)
                {
                    Dispatcher.BeginInvoke(new Action(Shutdown));
                }
            }
        }

        private void SendRaw(Dictionary<string, object> payload)
        {
            lock (_writeLock)
            {
                if (_writer == null) return;
                try { _writer.WriteLine(_json.Serialize(payload)); }
                catch { }
            }
        }

        private void SendCommand(string action, Dictionary<string, object> extra)
        {
            Dictionary<string, object> msg = new Dictionary<string, object>();
            msg["type"] = "cmd";
            msg["action"] = action;
            if (extra != null)
            {
                foreach (KeyValuePair<string, object> kv in extra)
                {
                    msg[kv.Key] = kv.Value;
                }
            }
            SendRaw(msg);
            if (action == "quit" && _port == 0)
            {
                Shutdown();
            }
        }

        private void HandleEvent(Dictionary<string, object> ev)
        {
            try
            {
                HandleEventCore(ev);
            }
            catch (Exception ex)
            {
                LogCrash("HandleEvent", ex);
            }
        }

        private void HandleEventCore(Dictionary<string, object> ev)
        {
            string kind = GetStr(ev, "type");
            if (kind == "state")
            {
                string ph = GetStr(ev, "phase");
                string ti = GetStr(ev, "title");
                _capsule.ApplyState(
                    ph,
                    ti,
                    GetStr(ev, "subtitle"),
                    GetStr(ev, "mode"),
                    GetStr(ev, "route"),
                    GetInt(ev, "cached_pct", 0),
                    GetBool(ev, "idle_paused"),
                    GetBool(ev, "mic_muted")
                );
                UpdateTrayTip(ph, ti);
            }
            else if (kind == "show")
            {
                _capsule.EnsureVisible(GetBool(ev, "expand"));
            }
            else if (kind == "caption")
            {
                _capsule.ApplyCaption(GetStr(ev, "text"), GetBool(ev, "final"));
            }
            else if (kind == "mic")
            {
                double[] bars = GetDoubleArray(ev, "bars");
                if (bars != null) _capsule.ApplyMicBars(bars);
            }
            else if (kind == "notice")
            {
                _notice.ShowNotice(
                    GetStr(ev, "level"),
                    GetStr(ev, "title"),
                    GetStr(ev, "detail"),
                    GetInt(ev, "ttl_ms", 4200)
                );
            }
            else if (kind == "cursor")
            {
                string act = GetStr(ev, "action");
                double x = GetDouble(ev, "x", 0);
                double y = GetDouble(ev, "y", 0);
                string btn = GetStr(ev, "button");
                string label = GetStr(ev, "label");
                bool syncOs = GetBool(ev, "sync");
                Point origin = _capsule.GetPillCenterDip();
                if (act == "launch") _overlay.LaunchCursor(origin.X, origin.Y, x, y, label, syncOs);
                else if (act == "move") _overlay.MoveCursor(x, y, label, syncOs);
                else if (act == "click") _overlay.ClickCursor(x, y, btn, label, syncOs);
                else if (act == "home" || act == "hide") _overlay.HomeCursor(origin.X, origin.Y);
            }
            else if (kind == "draw")
            {
                string verb = GetStr(ev, "verb");
                object rawArgs;
                Dictionary<string, object> dargs = (ev.TryGetValue("args", out rawArgs) ? rawArgs as Dictionary<string, object> : null);
                _overlay.ApplyDraw(verb, dargs);
            }
            else if (kind == "answer_thinking")
            {
                bool hasAnchor = ev.ContainsKey("x") && ev.ContainsKey("y");
                _answerCard.ShowThinkingOrb(
                    hasAnchor,
                    GetDouble(ev, "x", 0),
                    GetDouble(ev, "y", 0),
                    GetDouble(ev, "w", 0),
                    GetDouble(ev, "h", 0)
                );
            }
            else if (kind == "answer_stream")
            {
                bool hasAnchor = ev.ContainsKey("x") && ev.ContainsKey("y");
                _answerCard.ShowStreamingAnswer(
                    GetStr(ev, "text"),
                    GetStr(ev, "title"),
                    hasAnchor,
                    GetDouble(ev, "x", 0),
                    GetDouble(ev, "y", 0),
                    GetDouble(ev, "w", 0),
                    GetDouble(ev, "h", 0),
                    GetBool(ev, "reset")
                );
            }
            else if (kind == "answer")
            {
                bool hasAnchor = ev.ContainsKey("x") && ev.ContainsKey("y");
                _answerCard.ShowAnswer(
                    GetStr(ev, "text"),
                    GetStr(ev, "title"),
                    hasAnchor,
                    GetDouble(ev, "x", 0),
                    GetDouble(ev, "y", 0),
                    GetDouble(ev, "w", 0),
                    GetDouble(ev, "h", 0)
                );
            }
            else if (kind == "answer_hide")
            {
                _answerCard.HideCard();
            }
            else if (kind == "inspect_hud")
            {
                RunSecurityAndFullscreenWatchdog();
                SendRaw(new Dictionary<string, object>
                {
                    { "type", "hud_inspect" },
                    { "req_id", GetStr(ev, "req_id") },
                    { "spinner", _capsule.CaptureSpinnerSample() },
                    { "capsule", _capsule.GetCapsuleMetrics() },
                    { "platter", _answerCard.GetPlatterMetrics() },
                    { "cursor", _overlay.GetCursorMetrics() },
                    { "watchdog", new Dictionary<string, object>
                        {
                            { "checks", _guardChecks },
                            { "repairs", _guardRepairs },
                            { "wda_all_ok", _guardWdaAllOk },
                            { "overlay_transparent_ok", _guardOverlayTransOk },
                            { "fullscreen_d3d", _guardFullScreenD3D }
                        }
                    }
                });
            }
            else if (kind == "chime")
            {
                SoftChime.Play(GetStr(ev, "kind"));
            }
        }

        private void StartDemoSequence()
        {
            int step = 0;
            Random rng = new Random();
            DispatcherTimer waveTimer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(70) };
            waveTimer.Tick += delegate
            {
                _capsule.ApplyMicBars(new double[]
                {
                    0.15 + rng.NextDouble() * 0.75,
                    0.20 + rng.NextDouble() * 0.80,
                    0.18 + rng.NextDouble() * 0.78,
                    0.12 + rng.NextDouble() * 0.65
                });
            };
            waveTimer.Start();

            DispatcherTimer script = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(1600) };
            script.Tick += delegate
            {
                step++;
                Point origin = _capsule.GetPillCenterDip();
                if (step == 1)
                {
                    _capsule.ApplyState("connecting", "正在连接 Titan 双 3090…", "", "preview", "", 0, false, false);
                }
                else if (step == 2)
                {
                    SoftChime.Play("start");
                    _capsule.ApplyState("ready", "静音全双工就绪", "说话或输入指令…", "preview", "", 0, false, false);
                    _capsule.ApplyCaption("帮我圈出记事本按钮并给出说明", false);
                }
                else if (step == 3)
                {
                    _capsule.FlashSubmissionGlow();
                    _capsule.ApplyState("working", "标注目标并回答", "", "preview", "think", 55, false, false);
                    _overlay.LaunchCursor(origin.X, origin.Y, 1280, 760, "Dexter · Notepad", false);
                    _overlay.ApplyDraw("circle", new Dictionary<string, object> { { "x", 1280 }, { "y", 760 }, { "r", 86 }, { "label", "目标按钮" }, { "color", "orange" }, { "id", "demo1" } });
                    _overlay.ApplyDraw("arrow", new Dictionary<string, object> { { "x1", 960 }, { "y1", 620 }, { "x2", 1200 }, { "y2", 720 }, { "label", "点击这里" }, { "color", "red" }, { "id", "demo2" } });
                    _overlay.ApplyDraw("step", new Dictionary<string, object> { { "n", 1 }, { "x", 950 }, { "y", 610 }, { "label", "第一步" }, { "color", "blue" }, { "id", "demo3" } });
                }
                else if (step == 4)
                {
                    _overlay.ClickCursor(1280, 760, "left", "click 640 400", false);
                    _answerCard.ShowAnswer(
                        "## 操作摘要\n已定位并标注目标区域：\n1. 使用 **Dexter-1** 30 Hz 视觉伺服精点目标\n2. 启用 `Qwen3-ASR-0.6B` 二遍中文精听纠偏\n> 所有标注与卡片均开启 `WDA_EXCLUDEFROMCAPTURE` 截屏隐身\n```\nclick 640 400\n```",
                        "Freefall · 悬浮结果卡片",
                        true, 1280, 760, 172, 172
                    );
                }
                else if (step == 5)
                {
                    SoftChime.Play("done");
                    _overlay.HomeCursor(origin.X, origin.Y);
                    _notice.ShowNotice("info", "快通道与标注层就绪", "按 Alt+Shift+Space 随时唤出胶囊", 2600);
                    _capsule.ApplyState("fast_tool", "快通道完成：Notepad", "", "preview", "", 0, false, false);
                }
                else if (step >= 8)
                {
                    _overlay.ClearDrawings();
                    _answerCard.HideCard();
                    waveTimer.Stop();
                    script.Stop();
                    Shutdown();
                }
            };
            _capsule.ApplyState("prewarming", "预热四模型 (AmphionLive + Qwen4)…", "", "preview", "", 0, false, false);
            script.Start();
        }

        private static string GetStr(Dictionary<string, object> d, string k)
        {
            object v;
            return (d.TryGetValue(k, out v) && v != null) ? Convert.ToString(v, CultureInfo.InvariantCulture) : "";
        }

        private static bool GetBool(Dictionary<string, object> d, string k)
        {
            object v;
            if (!d.TryGetValue(k, out v) || v == null) return false;
            try { return Convert.ToBoolean(v, CultureInfo.InvariantCulture); }
            catch { return false; }
        }

        private static int GetInt(Dictionary<string, object> d, string k, int def)
        {
            object v;
            if (!d.TryGetValue(k, out v) || v == null) return def;
            try { return Convert.ToInt32(v, CultureInfo.InvariantCulture); }
            catch { return def; }
        }

        private static double GetDouble(Dictionary<string, object> d, string k, double def)
        {
            object v;
            if (!d.TryGetValue(k, out v) || v == null) return def;
            try { return Convert.ToDouble(v, CultureInfo.InvariantCulture); }
            catch { return def; }
        }

        private static double[] GetDoubleArray(Dictionary<string, object> d, string k)
        {
            object v;
            if (!d.TryGetValue(k, out v) || v == null) return null;
            IEnumerable seq = v as IEnumerable;
            if (seq == null || v is string) return null;
            List<double> list = new List<double>();
            foreach (object item in seq)
            {
                try { list.Add(Convert.ToDouble(item, CultureInfo.InvariantCulture)); }
                catch { list.Add(0.0); }
            }
            return list.ToArray();
        }
    }

    internal static class Program
    {
        [STAThread]
        public static int Main(string[] args)
        {
            NativeMethods.EnablePerMonitorDpi();
            int port = 0;
            bool demo = false;
            bool selftest = false;
            for (int i = 0; i < args.Length; i++)
            {
                if (args[i] == "--port" && i + 1 < args.Length)
                {
                    int.TryParse(args[++i], out port);
                }
                else if (args[i] == "--demo")
                {
                    demo = true;
                }
                else if (args[i] == "--selftest")
                {
                    selftest = true;
                }
            }
            string token = Environment.GetEnvironmentVariable("FF_HUD_TOKEN") ?? "";
            HudApp app = new HudApp(port, token, demo, selftest);
            return app.Run();
        }
    }
}
