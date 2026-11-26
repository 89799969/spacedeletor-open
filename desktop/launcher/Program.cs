// Windows GUI bootstrapper. The embedded portable payload remains unchanged.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;

public sealed class BundleFile {
    public string path { get; set; }
    public string sha256 { get; set; }
    public long bytes { get; set; }
}
public sealed class Bundle {
    public string payload_sha256 { get; set; }
    public List<BundleFile> files { get; set; }
}
public sealed class Prepared {
    public string directory;
    public bool reused;
}

internal static class Launcher {
    static readonly JavaScriptSerializer Json = new JavaScriptSerializer { MaxJsonLength = 4194304 };
    static readonly string[] Keys = { "LLM_PROVIDER", "LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL",
        "DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL", "DEEPSEEK_MODEL", "MIMO_API_KEY", "MIMO_BASE_URL",
        "MIMO_MODEL", "SILICONFLOW_API_KEY", "SILICONFLOW_BASE_URL", "SILICONFLOW_MODEL" };
    const long MaxExpanded = 268435456;
    static readonly List<string> CacheRejections = new List<string>();

    [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr window);
    [DllImport("user32.dll")] static extern bool ShowWindow(IntPtr window, int command);

    [STAThread]
    public static int Main(string[] args) {
        AppContext.SetSwitch("Switch.System.IO.UseLegacyPathHandling", false);
        AppContext.SetSwitch("Switch.System.IO.BlockLongPaths", false);
        bool headless = args.Contains("--verify-only");
        string report = null;
        try {
            var options = Options(args);
            options.TryGetValue("--report", out report);
            if (headless) {
                if (!options.ContainsKey("--cache-root") || report == null)
                    throw new InvalidOperationException("Verification requires an explicit cache and report.");
                var watch = Stopwatch.StartNew();
                Bundle bundle = ReadBundle();
                Prepared prepared = Prepare(options["--cache-root"], bundle);
                var start = StartInfo(prepared.directory);
                string config;
                options.TryGetValue("--config", out config);
                string[] loaded = config == null ? new string[0] : Configure(start, prepared.directory, config);
                WriteReport(report, new { status = "PASSED", cache_directory = prepared.directory,
                    reused = prepared.reused, files = bundle.files.Count, seconds = watch.Elapsed.TotalSeconds,
                    payload_sha256 = bundle.payload_sha256, configuration_keys_loaded = loaded,
                    cloud_enabled = start.EnvironmentVariables["SPACEDELETOR_ENABLE_CLOUD"] == "1",
                    cache_rejections = CacheRejections.ToArray(),
                    native_window_started = false, provider_requests = 0 });
                return 0;
            }
            if (args.Length != 0) throw new InvalidOperationException("Unsupported launch arguments.");
            bool first;
            using (var owner = new Mutex(true, @"Local\SpaceDeletor.SingleFile.Owner", out first)) {
                if (!first) { SignalExisting(); return 0; }
                using (var activate = new EventWaitHandle(false, EventResetMode.AutoReset,
                        @"Local\SpaceDeletor.SingleFile.Activate")) {
                    Application.EnableVisualStyles();
                    Application.SetCompatibleTextRenderingDefault(false);
                    using (var window = new LaunchWindow(activate)) Application.Run(window);
                }
                owner.ReleaseMutex();
            }
            return 0;
        } catch (Exception error) {
            // Never put provider configuration, exception bodies or credentials in reports/dialogs.
            if (headless) {
                if (report != null) WriteReport(report, new { status = "FAILED", error_type = error.GetType().Name,
                    cache_rejections = CacheRejections.ToArray() });
            } else MessageBox.Show("启动未完成。请确认文件完整、运行目录可写，稍后再试。\n错误类型：" +
                error.GetType().Name, "SpaceDeletor", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }

    static Dictionary<string, string> Options(string[] args) {
        var result = new Dictionary<string, string>();
        for (int i = 0; i < args.Length; i++) {
            string key = args[i];
            if (key == "--verify-only") { if (result.ContainsKey(key)) throw new ArgumentException(); result[key] = "1"; }
            else if ((key == "--cache-root" || key == "--report" || key == "--config") &&
                    i + 1 < args.Length && !result.ContainsKey(key)) result[key] = args[++i];
            else throw new ArgumentException();
        }
        if (args.Length > 0 && !result.ContainsKey("--verify-only")) throw new ArgumentException();
        return result;
    }

    static Bundle ReadBundle() {
        using (var input = Assembly.GetExecutingAssembly().GetManifestResourceStream("Bundle.json"))
        using (var reader = new StreamReader(input, Encoding.UTF8)) {
            Bundle bundle = Json.Deserialize<Bundle>(reader.ReadToEnd());
            if (bundle == null || bundle.files == null || bundle.files.Count > 5000 ||
                    bundle.payload_sha256 == null || !System.Text.RegularExpressions.Regex.IsMatch(
                        bundle.payload_sha256, "^[0-9a-f]{64}$")) throw new InvalidDataException();
            var names = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            long total = 0;
            foreach (BundleFile file in bundle.files) {
                ValidateName(file.path);
                if (!names.Add(file.path) || file.bytes < 0 || file.bytes > MaxExpanded ||
                    !System.Text.RegularExpressions.Regex.IsMatch(file.sha256, "^[0-9a-f]{64}$"))
                    throw new InvalidDataException();
                total = checked(total + file.bytes);
            }
            if (total > MaxExpanded || !names.Contains("SpaceDeletor.exe")) throw new InvalidDataException();
            return bundle;
        }
    }

    static string Hash(Stream stream) {
        using (var sha = SHA256.Create()) return BitConverter.ToString(sha.ComputeHash(stream)).Replace("-", "").ToLowerInvariant();
    }
    static string HashFile(string path) { using (var stream = File.OpenRead(path)) return Hash(stream); }

    static void ValidateName(string name) {
        if (String.IsNullOrEmpty(name) || name.Contains('\\') || name.StartsWith("/") || name.Contains(':'))
            throw new InvalidDataException();
        foreach (string part in name.Split('/')) {
            if (part.Length == 0 || part == "." || part == ".." || part.EndsWith(".") || part.EndsWith(" ") ||
                part.IndexOfAny(Path.GetInvalidFileNameChars()) >= 0) throw new InvalidDataException();
        }
    }

    static void NoLinkedAncestors(string path) {
        string at = ExtendedPath(path);
        while (!String.IsNullOrEmpty(at)) {
            if ((File.Exists(at) || Directory.Exists(at)) &&
                (File.GetAttributes(at) & FileAttributes.ReparsePoint) != 0) throw new InvalidDataException();
            if (at.TrimEnd('\\') == Path.GetPathRoot(at).TrimEnd('\\')) break;
            at = Path.GetDirectoryName(at);
        }
    }

    static string ExtendedPath(string path) {
        string full = Path.GetFullPath(path);
        if (full.StartsWith(@"\\?\")) return full;
        if (full.StartsWith(@"\\")) return @"\\?\UNC\" + full.Substring(2);
        return @"\\?\" + full;
    }
    static string DisplayPath(string path) {
        if (path.StartsWith(@"\\?\UNC\")) return @"\\" + path.Substring(8);
        return path.StartsWith(@"\\?\") ? path.Substring(4) : path;
    }

    static string Inside(string root, string relative) {
        ValidateName(relative);
        string full = Path.GetFullPath(Path.Combine(root, relative.Replace('/', Path.DirectorySeparatorChar)));
        if (!full.StartsWith(Path.GetFullPath(root).TrimEnd('\\') + "\\", StringComparison.OrdinalIgnoreCase))
            throw new InvalidDataException();
        NoLinkedAncestors(full);
        return full;
    }

    static bool Rejected(string reason) { CacheRejections.Add(reason); return false; }

    static bool ValidCache(string directory, Bundle bundle) {
        try {
            NoLinkedAncestors(directory);
            if (!Directory.Exists(directory)) return Rejected("not_present");
            string marker = Inside(directory, ".complete");
            if (!File.Exists(marker) || new FileInfo(marker).Length != 64 ||
                File.ReadAllText(marker) != bundle.payload_sha256) return Rejected("incomplete_marker");
            var expected = new HashSet<string>(bundle.files.Select(f => f.path), StringComparer.OrdinalIgnoreCase);
            expected.Add(".complete");
            var pending = new Stack<string>(); pending.Push(directory);
            int count = 0;
            while (pending.Count > 0) foreach (string entry in Directory.EnumerateFileSystemEntries(pending.Pop())) {
                FileAttributes attributes = File.GetAttributes(entry);
                if ((attributes & FileAttributes.ReparsePoint) != 0) return Rejected("reparse_point");
                if ((attributes & FileAttributes.Directory) != 0) pending.Push(entry);
                else {
                    string name = entry.Substring(directory.Length + 1).Replace('\\', '/');
                    if (!expected.Contains(name) || ++count > bundle.files.Count + 1) return Rejected("unexpected_file");
                }
            }
            if (count != bundle.files.Count + 1) return Rejected("file_count");
            foreach (BundleFile file in bundle.files) {
                string path = Inside(directory, file.path);
                if (new FileInfo(path).Length != file.bytes || HashFile(path) != file.sha256)
                    return Rejected("file_integrity");
            }
            return true;
        } catch (IOException error) { return Rejected(error.GetType().Name); }
          catch (UnauthorizedAccessException) { return Rejected("UnauthorizedAccessException"); }
          catch (InvalidDataException) { return Rejected("InvalidDataException"); }
    }

    static Prepared Prepare(string root, Bundle bundle) {
        root = ExtendedPath(root).TrimEnd('\\');
        NoLinkedAncestors(root); Directory.CreateDirectory(root); NoLinkedAncestors(root);
        string mutexName;
        using (var input = new MemoryStream(Encoding.UTF8.GetBytes(root.ToUpperInvariant())))
            mutexName = @"Local\SpaceDeletor.Extract." + Hash(input);
        using (var gate = new Mutex(false, mutexName)) {
            bool locked = false;
            try {
                try { locked = gate.WaitOne(TimeSpan.FromSeconds(120)); }
                catch (AbandonedMutexException) { locked = true; }
                if (!locked) throw new TimeoutException();
                // Short names avoid unnecessary Windows path pressure; the full hash still binds every file.
                string cacheKey = bundle.payload_sha256.Substring(0, 20);
                string primary = Path.Combine(root, cacheKey);
                if (ValidCache(primary, bundle)) return new Prepared { directory = DisplayPath(primary), reused = true };
                // Preserve damaged/older files, and reuse a previously repaired copy when available.
                foreach (string candidate in Directory.EnumerateDirectories(root, cacheKey + "-*")
                        .OrderByDescending(p => p).Take(8)) {
                    if (ValidCache(candidate, bundle)) return new Prepared { directory = DisplayPath(candidate), reused = true };
                }
                string stage = Path.Combine(root, ".prepare-" + Guid.NewGuid().ToString("N"));
                Directory.CreateDirectory(stage); NoLinkedAncestors(stage);
                using (var input = Assembly.GetExecutingAssembly().GetManifestResourceStream("Payload.zip")) {
                    if (Hash(input) != bundle.payload_sha256) throw new InvalidDataException();
                    input.Position = 0;
                    using (var zip = new ZipArchive(input, ZipArchiveMode.Read)) {
                        var expected = bundle.files.ToDictionary(f => f.path, StringComparer.OrdinalIgnoreCase);
                        var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                        foreach (ZipArchiveEntry entry in zip.Entries) {
                            BundleFile file;
                            if (!expected.TryGetValue(entry.FullName, out file) || !seen.Add(entry.FullName) ||
                                entry.Length != file.bytes || ((entry.ExternalAttributes >> 16) & 0xF000) == 0xA000)
                                throw new InvalidDataException();
                            string path = Inside(stage, file.path);
                            Directory.CreateDirectory(Path.GetDirectoryName(path)); NoLinkedAncestors(path);
                            using (var source = entry.Open())
                            using (var destination = new FileStream(path, FileMode.CreateNew)) source.CopyTo(destination);
                            if (new FileInfo(path).Length != file.bytes || HashFile(path) != file.sha256)
                                throw new InvalidDataException();
                        }
                        if (seen.Count != expected.Count) throw new InvalidDataException();
                    }
                }
                File.WriteAllText(Path.Combine(stage, ".complete"), bundle.payload_sha256, Encoding.ASCII);
                if (!ValidCache(stage, bundle)) throw new InvalidDataException();
                string final = Directory.Exists(primary) || File.Exists(primary)
                    ? primary + "-" + Guid.NewGuid().ToString("N") : primary;
                // Both absolute paths are within this owned cache; no recursive delete or replacement.
                NoLinkedAncestors(stage); NoLinkedAncestors(final);
                if (!final.StartsWith(root + "\\", StringComparison.OrdinalIgnoreCase)) throw new InvalidDataException();
                Directory.Move(stage, final);
                if (!ValidCache(final, bundle)) throw new InvalidDataException();
                return new Prepared { directory = DisplayPath(final), reused = false };
            } finally { if (locked) gate.ReleaseMutex(); }
        }
    }

    static string Quote(string value) {
        var output = new StringBuilder("\""); int slashes = 0;
        foreach (char c in value) {
            if (c == '\\') { slashes++; continue; }
            if (c == '"') { output.Append('\\', slashes * 2 + 1); output.Append(c); }
            else { output.Append('\\', slashes); output.Append(c); }
            slashes = 0;
        }
        output.Append('\\', slashes * 2); return output.Append('"').ToString();
    }

    static ProcessStartInfo StartInfo(string directory) {
        return new ProcessStartInfo(ExtendedPath(Path.Combine(directory, "SpaceDeletor.exe"))) {
            WorkingDirectory = ExtendedPath(directory), UseShellExecute = false, CreateNoWindow = true
        };
    }

    static string FindConfiguration() {
        string here = Path.GetDirectoryName(Assembly.GetExecutingAssembly().Location);
        string settings = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "SpaceDeletor", "settings.env");
        if (File.Exists(settings)) return settings;
        string sidecar = Path.Combine(here, "SpaceDeletor.env");
        if (File.Exists(sidecar)) return sidecar;
        foreach (string directory in new[] { here, Path.GetDirectoryName(here) }) {
            if (directory != null && File.Exists(Path.Combine(directory, "run_app.py")) &&
                File.Exists(Path.Combine(directory, "requirements-runtime.lock.txt")) && File.Exists(Path.Combine(directory, ".env")))
                return Path.Combine(directory, ".env");
        }
        return null;
    }

    static string[] Configure(ProcessStartInfo app, string directory, string config) {
        var loaded = new List<string>();
        if (config != null) {
            NoLinkedAncestors(config);
            if (!File.Exists(config) || new FileInfo(config).Length > 1048576) throw new InvalidDataException();
            string script = "import json,sys; from dotenv import dotenv_values; allowed=set(" +
                "'" + String.Join(" ", Keys) + "'.split()); " +
                "print(json.dumps({k:v for k,v in dotenv_values(sys.argv[1],interpolate=False).items() if k in allowed}))";
            var helper = new ProcessStartInfo(ExtendedPath(Path.Combine(directory, "desktop-runtime", "python", "python.exe")),
                "-B -c " + Quote(script) + " " + Quote(config)) {
                WorkingDirectory = ExtendedPath(Path.Combine(directory, "desktop-runtime")), UseShellExecute = false,
                CreateNoWindow = true, RedirectStandardOutput = true, RedirectStandardError = true,
                StandardOutputEncoding = Encoding.UTF8, StandardErrorEncoding = Encoding.UTF8
            };
            helper.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
            using (Process process = Process.Start(helper)) {
                Task<string> output = process.StandardOutput.ReadToEndAsync();
                Task<string> errors = process.StandardError.ReadToEndAsync();
                if (!process.WaitForExit(10000)) { process.Kill(); process.WaitForExit(); throw new TimeoutException(); }
                if (process.ExitCode != 0) throw new InvalidDataException();
                var values = Json.Deserialize<Dictionary<string, object>>(output.Result);
                foreach (string key in Keys) if (values.ContainsKey(key) && values[key] is string &&
                        String.IsNullOrEmpty(app.EnvironmentVariables[key])) {
                    app.EnvironmentVariables[key] = (string)values[key]; loaded.Add(key);
                }
                // Consume stderr but never expose its possibly sensitive contents.
                if (errors.Result.Length > 1048576) throw new InvalidDataException();
            }
        }
        if (String.IsNullOrEmpty(app.EnvironmentVariables["SPACEDELETOR_ENABLE_CLOUD"]))
            app.EnvironmentVariables["SPACEDELETOR_ENABLE_CLOUD"] = "1";
        // The backend additionally checks actual provider configuration; calls remain user initiated.
        return loaded.ToArray();
    }

    static void WriteReport(string path, object value) {
        File.WriteAllText(Path.GetFullPath(path), Json.Serialize(value), new UTF8Encoding(false));
    }

    static void SignalExisting() {
        for (int i = 0; i < 30; i++) {
            EventWaitHandle signal;
            if (EventWaitHandle.TryOpenExisting(@"Local\SpaceDeletor.SingleFile.Activate", out signal)) {
                using (signal) signal.Set(); return;
            }
            Thread.Sleep(100);
        }
    }

    sealed class LaunchWindow : Form {
        readonly EventWaitHandle activate;
        public LaunchWindow(EventWaitHandle activate) {
            this.activate = activate;
            Text = "SpaceDeletor"; ClientSize = new Size(410, 115); StartPosition = FormStartPosition.CenterScreen;
            FormBorderStyle = FormBorderStyle.FixedDialog; ControlBox = false;
            Controls.Add(new Label { Text = "正在启动，首次使用会准备运行文件…", AutoSize = true,
                Location = new Point(24, 25), Font = new Font("Microsoft YaHei UI", 10) });
            Controls.Add(new ProgressBar { Style = ProgressBarStyle.Marquee, Location = new Point(24, 68), Size = new Size(360, 16) });
            Shown += delegate { Task.Run((Action)RunChild); };
        }
        void RunChild() {
            try {
                string root = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "SpaceDeletor", "runtime");
                Prepared prepared = Prepare(root, ReadBundle());
                var start = StartInfo(prepared.directory);
                Configure(start, prepared.directory, FindConfiguration());
                using (Process child = Process.Start(start)) {
                    BeginInvoke((Action)delegate { Hide(); });
                    while (!child.WaitForExit(300)) if (activate.WaitOne(0)) {
                        child.Refresh(); IntPtr handle = child.MainWindowHandle;
                        if (handle != IntPtr.Zero) { ShowWindow(handle, 9); SetForegroundWindow(handle); }
                    }
                    if (child.ExitCode != 0) throw new InvalidOperationException();
                }
            } catch (Exception error) {
                Invoke((Action)delegate { MessageBox.Show("启动未完成，请稍后再试。\n错误类型：" +
                    error.GetType().Name, "SpaceDeletor", MessageBoxButtons.OK, MessageBoxIcon.Error); });
            } finally { BeginInvoke((Action)delegate { Close(); }); }
        }
    }
}
