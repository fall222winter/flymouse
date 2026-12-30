// UiaProbe.cs - Fast persistent Windows UI Automation scanner for Freefall (zero external dependencies).
// Compiled via Windows built-in 64-bit .NET Framework 4.8 csc.exe -> titan/hud/UiaProbe.exe.
// Protocol: stdin JSON-Lines request -> stdout JSON-Lines response with frame-scaled Freefall elements.

using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Web.Script.Serialization;
using System.Windows;
using System.Windows.Automation;

namespace FreefallUia
{
    internal static class Native
    {
        public static readonly IntPtr DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = new IntPtr(-4);

        [DllImport("user32.dll", SetLastError = true)]
        public static extern bool SetProcessDpiAwarenessContext(IntPtr dpiContext);

        [DllImport("user32.dll", SetLastError = true)]
        public static extern bool SetProcessDPIAware();

        [DllImport("user32.dll")]
        public static extern IntPtr GetForegroundWindow();

        [DllImport("user32.dll")]
        public static extern bool IsWindow(IntPtr hWnd);

        [DllImport("user32.dll")]
        public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint pid);

        [StructLayout(LayoutKind.Sequential)]
        public struct RECT
        {
            public int Left;
            public int Top;
            public int Right;
            public int Bottom;
        }

        [DllImport("user32.dll", CharSet = CharSet.Unicode)]
        public static extern int GetWindowTextW(IntPtr hWnd, StringBuilder sb, int maxCount);

        [DllImport("user32.dll")]
        public static extern bool GetWindowRect(IntPtr hWnd, out RECT lpRect);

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
    }

    internal sealed class ScoredItem
    {
        public int Priority;
        public int Y;
        public int X;
        public Dictionary<string, object> Dict;
    }

    internal static class Program
    {
        private static readonly JavaScriptSerializer Json = new JavaScriptSerializer { MaxJsonLength = 8 * 1024 * 1024 };

        private static readonly Condition ActionCond = new AndCondition(
            new PropertyCondition(AutomationElement.IsOffscreenProperty, false),
            new OrCondition(
                new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Edit),
                new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.ComboBox),
                new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Button),
                new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.TabItem),
                new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.MenuItem),
                new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Hyperlink),
                new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.CheckBox),
                new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.RadioButton),
                new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Slider),
                new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.SplitButton),
                new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Spinner)
            )
        );

        private static readonly HashSet<string> SkipProcs = new HashSet<string>(StringComparer.OrdinalIgnoreCase)
        {
            "FreefallHUD", "UiaProbe"
        };

        private static string MapRole(int ctId, bool isPassword)
        {
            if (isPassword) return "password";
            switch (ctId)
            {
                case 50000: return "AXButton";
                case 50002: return "AXCheckBox";
                case 50003: return "AXComboBox";
                case 50004: return "AXTextField";
                case 50005: return "AXLink";
                case 50007: return "AXRow";
                case 50011: return "AXMenuItem";
                case 50013: return "AXRadioButton";
                case 50015: return "AXSlider";
                case 50016: return "AXIncrementor";
                case 50019: return "AXTab";
                case 50031: return "AXMenuButton";
                default: return "AXButton";
            }
        }

        private static string CleanText(string raw, int maxLen)
        {
            if (string.IsNullOrEmpty(raw)) return "";
            StringBuilder sb = new StringBuilder(Math.Min(raw.Length, maxLen + 8));
            bool lastSpace = false;
            for (int i = 0; i < raw.Length && sb.Length < maxLen; i++)
            {
                char ch = raw[i];
                if (char.IsControl(ch) || char.IsWhiteSpace(ch))
                {
                    if (!lastSpace && sb.Length > 0)
                    {
                        sb.Append(' ');
                        lastSpace = true;
                    }
                }
                else
                {
                    sb.Append(ch);
                    lastSpace = false;
                }
            }
            return sb.ToString().Trim();
        }

        private static string RepetitivePrefix(string name)
        {
            if (string.IsNullOrEmpty(name)) return "";
            if (name.StartsWith("More options for ", StringComparison.OrdinalIgnoreCase)) return "more_options";
            if (name.StartsWith("更多选项", StringComparison.OrdinalIgnoreCase)) return "more_options_zh";
            if (name.StartsWith("关闭标签页", StringComparison.OrdinalIgnoreCase)) return "close_tab_zh";
            if (name.StartsWith("Close tab", StringComparison.OrdinalIgnoreCase)) return "close_tab";
            return "";
        }

        private static Dictionary<string, object> Scan(Dictionary<string, object> req)
        {
            Stopwatch sw = Stopwatch.StartNew();
            int reqId = GetInt(req, "id", 0);
            long reqHwnd = GetLong(req, "hwnd", 0);
            double dispX = GetDouble(req, "disp_x", 0.0);
            double dispY = GetDouble(req, "disp_y", 0.0);
            double dispW = Math.Max(1.0, GetDouble(req, "disp_w", 2560.0));
            double dispH = Math.Max(1.0, GetDouble(req, "disp_h", 1600.0));
            int frameW = Math.Max(1, GetInt(req, "frame_w", 1280));
            int frameH = Math.Max(1, GetInt(req, "frame_h", 800));
            int limit = Math.Max(10, Math.Min(150, GetInt(req, "limit", 36)));
            int timeoutMs = Math.Max(60, Math.Min(800, GetInt(req, "timeout_ms", 260)));

            IntPtr hwnd = (reqHwnd != 0) ? new IntPtr(reqHwnd) : Native.GetForegroundWindow();
            if (hwnd == IntPtr.Zero || !Native.IsWindow(hwnd))
            {
                return BuildEmpty(reqId, sw.ElapsedMilliseconds, 0, new int[] { 0, 0, 0, 0 }, "", "", "no_foreground_window");
            }

            Native.RECT wRect;
            int[] rectArr = Native.GetWindowRect(hwnd, out wRect)
                ? new int[] { wRect.Left, wRect.Top, wRect.Right, wRect.Bottom }
                : new int[] { 0, 0, 0, 0 };

            string procName = "";
            try
            {
                uint pid;
                Native.GetWindowThreadProcessId(hwnd, out pid);
                if (pid > 0)
                {
                    using (Process p = Process.GetProcessById((int)pid))
                    {
                        procName = p.ProcessName ?? "";
                    }
                }
            }
            catch { }

            if (SkipProcs.Contains(procName))
            {
                return BuildEmpty(reqId, sw.ElapsedMilliseconds, hwnd.ToInt64(), rectArr, "", procName, "skipped_hud_window");
            }

            StringBuilder titleBuf = new StringBuilder(160);
            Native.GetWindowTextW(hwnd, titleBuf, titleBuf.Capacity);
            string title = CleanText(titleBuf.ToString(), 64);

            double sx = frameW / dispW;
            double sy = frameH / dispH;

            List<ScoredItem> scored = new List<ScoredItem>(limit * 2);
            Dictionary<string, int> repCounts = new Dictionary<string, int>();
            HashSet<string> dedupGeo = new HashSet<string>();
            bool truncated = false;

            try
            {
                AutomationElement root = AutomationElement.FromHandle(hwnd);
                if (root == null)
                {
                    return BuildEmpty(reqId, sw.ElapsedMilliseconds, hwnd.ToInt64(), rectArr, title, procName, "null_root");
                }

                CacheRequest cr = new CacheRequest();
                cr.Add(AutomationElement.ControlTypeProperty);
                cr.Add(AutomationElement.NameProperty);
                cr.Add(AutomationElement.BoundingRectangleProperty);
                cr.Add(AutomationElement.IsEnabledProperty);
                cr.Add(AutomationElement.IsPasswordProperty);
                cr.Add(AutomationElement.HasKeyboardFocusProperty);
                cr.Add(AutomationElement.HelpTextProperty);
                cr.Add(ValuePattern.Pattern);
                cr.Add(ValuePattern.ValueProperty);
                cr.TreeScope = TreeScope.Element;

                using (cr.Activate())
                {
                    AutomationElementCollection found = root.FindAll(TreeScope.Descendants, ActionCond);
                    int total = (found != null) ? found.Count : 0;
                    int maxScan = Math.Min(total, 360);
                    if (total > maxScan) truncated = true;
                    // Always grant at least 45ms after FindAll completes so already-fetched elements are harvested.
                    long iterDeadlineMs = Math.Max((long)timeoutMs, sw.ElapsedMilliseconds + 45L);

                    for (int i = 0; i < maxScan; i++)
                    {
                        if (sw.ElapsedMilliseconds > iterDeadlineMs)
                        {
                            truncated = true;
                            break;
                        }
                        try
                        {
                            AutomationElement el = found[i];
                            AutomationElement.AutomationElementInformation c = el.Cached;
                            Rect r = c.BoundingRectangle;
                            if (r.IsEmpty || double.IsInfinity(r.X) || double.IsInfinity(r.Y)
                                || r.Width < 8.0 || r.Height < 8.0
                                || r.Width > dispW * 0.96 || r.Height > dispH * 0.92)
                            {
                                continue;
                            }

                            int fx = (int)Math.Round((r.X - dispX) * sx);
                            int fy = (int)Math.Round((r.Y - dispY) * sy);
                            int fw = Math.Max(2, (int)Math.Round(r.Width * sx));
                            int fh = Math.Max(2, (int)Math.Round(r.Height * sy));
                            int cx = fx + fw / 2;
                            int cy = fy + fh / 2;
                            if (cx < 0 || cx >= frameW || cy < 0 || cy >= frameH) continue;

                            int ctId = c.ControlType.Id;
                            bool isPassword = c.IsPassword;
                            bool enabled = c.IsEnabled;
                            bool hasFocus = c.HasKeyboardFocus;
                            string role = MapRole(ctId, isPassword);
                            string name = isPassword ? "" : CleanText(c.Name, 28);
                            string help = (isPassword || !string.IsNullOrEmpty(name)) ? "" : CleanText(c.HelpText, 24);

                            // Skip unnamed non-editable items unless they have help text
                            bool isInput = (ctId == 50004 || ctId == 50003 || ctId == 50016);
                            if (!isPassword && !isInput && string.IsNullOrEmpty(name) && string.IsNullOrEmpty(help))
                            {
                                continue;
                            }

                            // Collapse repetitive sidebar action noise (e.g. dozens of "More options for ...")
                            string repKey = RepetitivePrefix(name);
                            if (!string.IsNullOrEmpty(repKey))
                            {
                                int cnt;
                                repCounts.TryGetValue(repKey, out cnt);
                                if (cnt >= 2) continue;
                                repCounts[repKey] = cnt + 1;
                            }

                            // Deduplicate overlapping identical role+center within 4px
                            string geoKey = role + ":" + (cx / 4) + ":" + (cy / 4);
                            if (!dedupGeo.Add(geoKey)) continue;

                            string val = "";
                            if (!isPassword && isInput)
                            {
                                try
                                {
                                    object patObj;
                                    if (el.TryGetCachedPattern(ValuePattern.Pattern, out patObj))
                                    {
                                        ValuePattern vp = patObj as ValuePattern;
                                        if (vp != null) val = CleanText(vp.Cached.Value, 32);
                                    }
                                }
                                catch { }
                            }

                            int prio;
                            if (hasFocus || isInput) prio = 0;
                            else if (ctId == 50011 || ctId == 50031) prio = 1; // MenuItem / SplitButton
                            else if (fy < (int)(frameH * 0.14)) prio = 2;      // Top chrome / tabs / toolbar
                            else if (ctId == 50000 || ctId == 50002 || ctId == 50013 || ctId == 50019 || ctId == 50015) prio = 1; // Main-area buttons/tabs/controls
                            else prio = 3; // Hyperlinks / sidebar links

                            Dictionary<string, object> item = new Dictionary<string, object>();
                            item["role"] = role;
                            item["x"] = fx;
                            item["y"] = fy;
                            item["w"] = fw;
                            item["h"] = fh;
                            if (!isPassword)
                            {
                                if (!string.IsNullOrEmpty(name)) item["title"] = name;
                                if (!string.IsNullOrEmpty(help) && help != name) item["help"] = help;
                                if (!string.IsNullOrEmpty(val) && val != name) item["value"] = val;
                            }
                            if (!enabled) item["enabled"] = false;

                            scored.Add(new ScoredItem { Priority = prio, Y = fy, X = fx, Dict = item });
                        }
                        catch { }
                    }
                }
            }
            catch (Exception ex)
            {
                return BuildEmpty(reqId, sw.ElapsedMilliseconds, hwnd.ToInt64(), rectArr, title, procName, ex.GetType().Name);
            }

            scored.Sort(delegate(ScoredItem a, ScoredItem b)
            {
                int cmp = a.Priority.CompareTo(b.Priority);
                if (cmp != 0) return cmp;
                cmp = a.Y.CompareTo(b.Y);
                if (cmp != 0) return cmp;
                return a.X.CompareTo(b.X);
            });

            if (scored.Count > limit) truncated = true;
            int kept = Math.Min(scored.Count, limit);
            List<Dictionary<string, object>> elements = new List<Dictionary<string, object>>(kept);
            for (int i = 0; i < kept; i++)
            {
                Dictionary<string, object> d = scored[i].Dict;
                d["n"] = i + 1;
                elements.Add(d);
            }

            sw.Stop();
            return new Dictionary<string, object>
            {
                { "id", reqId },
                { "ok", true },
                { "ms", sw.ElapsedMilliseconds },
                { "hwnd", hwnd.ToInt64() },
                { "rect", rectArr },
                { "title", title },
                { "proc", procName },
                { "truncated", truncated },
                { "elements", elements }
            };
        }

        private static Dictionary<string, object> BuildEmpty(int reqId, long ms, long hwnd, int[] rect, string title, string proc, string reason)
        {
            return new Dictionary<string, object>
            {
                { "id", reqId },
                { "ok", true },
                { "ms", ms },
                { "hwnd", hwnd },
                { "rect", rect },
                { "title", title },
                { "proc", proc },
                { "reason", reason },
                { "truncated", false },
                { "elements", new List<Dictionary<string, object>>() }
            };
        }

        private static int GetInt(Dictionary<string, object> d, string k, int def)
        {
            object v;
            if (!d.TryGetValue(k, out v) || v == null) return def;
            try { return Convert.ToInt32(v, CultureInfo.InvariantCulture); }
            catch { return def; }
        }

        private static long GetLong(Dictionary<string, object> d, string k, long def)
        {
            object v;
            if (!d.TryGetValue(k, out v) || v == null) return def;
            try { return Convert.ToInt64(v, CultureInfo.InvariantCulture); }
            catch { return def; }
        }

        private static double GetDouble(Dictionary<string, object> d, string k, double def)
        {
            object v;
            if (!d.TryGetValue(k, out v) || v == null) return def;
            try { return Convert.ToDouble(v, CultureInfo.InvariantCulture); }
            catch { return def; }
        }

        [MTAThread]
        public static int Main(string[] args)
        {
            Native.EnablePerMonitorDpi();
            Console.InputEncoding = new UTF8Encoding(false);
            Console.OutputEncoding = new UTF8Encoding(false);

            // Warm UIA COM runtime once on startup
            try
            {
                IntPtr fg = Native.GetForegroundWindow();
                if (fg != IntPtr.Zero) AutomationElement.FromHandle(fg);
            }
            catch { }

            Console.WriteLine(Json.Serialize(new Dictionary<string, object> { { "type", "ready" }, { "pid", Process.GetCurrentProcess().Id } }));
            Console.Out.Flush();

            string line;
            while ((line = Console.ReadLine()) != null)
            {
                if (string.IsNullOrWhiteSpace(line)) continue;
                Dictionary<string, object> req = null;
                try { req = Json.Deserialize<Dictionary<string, object>>(line); }
                catch { continue; }
                if (req == null) continue;
                object typeObj;
                if (req.TryGetValue("type", out typeObj) && Convert.ToString(typeObj) == "shutdown")
                {
                    break;
                }
                Dictionary<string, object> resp = Scan(req);
                Console.WriteLine(Json.Serialize(resp));
                Console.Out.Flush();
            }
            return 0;
        }
    }
}
