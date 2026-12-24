using System;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Text;
using System.Text.Json;
using System.Threading.Tasks;

internal sealed partial class HomeLibrary
{
    private static string Library => Environment.GetEnvironmentVariable("HL_LIBRARY");
    private static string Data => Environment.GetEnvironmentVariable("HL_DATA");
    private static string Settings => Path.Combine(Data, "config", "model.txt");
    private static string WordPowerShell => Path.Combine(Environment.SystemDirectory, @"WindowsPowerShell\v1.0\powershell.exe");
    private string lastReport;
    private readonly Status status = new Status();

    private sealed class Status
    {
        public string Text { set => Emit("status", value); }
    }

    private sealed class OcrUnavailable : Exception
    {
        public OcrUnavailable(string message) : base(message) { }
    }

    private static void Emit(string kind, object value)
        => Console.WriteLine(JsonSerializer.Serialize(new { kind, value }));

    private void AppendLive(string text) => Emit("append", text);

    private static string Script(string file) => Path.Combine(AppContext.BaseDirectory, file);

    private static string FindTool(params string[] names)
    {
        var directories = (Environment.GetEnvironmentVariable("PATH") ?? "").Split(Path.PathSeparator).AsEnumerable();
        if (OperatingSystem.IsMacOS())
            directories = new[] { "/opt/homebrew/bin", "/usr/local/bin" }.Concat(directories);
        foreach (string directory in directories)
        foreach (string name in names)
        {
            if (!Path.IsPathFullyQualified(directory)) continue;
            string path = Path.Combine(directory, name + (OperatingSystem.IsWindows() ? ".exe" : ""));
            if (File.Exists(path)) return path;
        }
        return null;
    }

    private static string FindOllama()
    {
        string onPath = FindTool("ollama");
        if (onPath != null) return onPath;
        string[] candidates = OperatingSystem.IsWindows()
            ? new[] {
                Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Programs", "Ollama", "ollama.exe"),
                Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles), "Ollama", "ollama.exe")
            }
            : new[] { "/usr/local/bin/ollama", "/opt/homebrew/bin/ollama", "/Applications/Ollama.app/Contents/Resources/ollama" };
        return candidates.FirstOrDefault(File.Exists);
    }

    private static string FindSevenZip()
    {
        string legacy = Path.Combine(Data, "runtime", "7zip", "7z.exe");
        return OperatingSystem.IsWindows() && File.Exists(legacy) ? legacy
            : FindTool("7zz", "7z") ?? (OperatingSystem.IsWindows()
                ? Existing(Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles), "7-Zip", "7z.exe")) : null);
    }

    private static string Existing(string path) => File.Exists(path) ? path : null;

    private static ProcessStartInfo StartInfo(string executable, params string[] arguments)
    {
        var info = new ProcessStartInfo(executable) {
            UseShellExecute = false, CreateNoWindow = true,
            RedirectStandardOutput = true, RedirectStandardError = true,
            StandardOutputEncoding = Encoding.UTF8, StandardErrorEncoding = Encoding.UTF8
        };
        foreach (string argument in arguments) info.ArgumentList.Add(argument);
        return info;
    }

    private static ProcessStartInfo PythonStart(string script, params string[] arguments)
    {
        string packaged = Path.Combine(AppContext.BaseDirectory, "hl-python",
            OperatingSystem.IsWindows() ? "hl-python.exe" : "hl-python");
        if (File.Exists(packaged))
        {
            var bundled = StartInfo(packaged, new[] { script }.Concat(arguments).ToArray());
            bundled.Environment["HL_7ZIP"] = FindSevenZip() ?? "";
            return bundled;
        }

        string legacy = Path.Combine(Data, "runtime", "python", "python.exe");
        string python = OperatingSystem.IsWindows() && File.Exists(legacy) ? legacy
            : (OperatingSystem.IsWindows() ? FindTool("python", "python3") : FindTool("python3", "python"))
              ?? throw new InvalidOperationException("Установите Python 3.10 или новее.");
        var info = StartInfo(python, new[] { "-I", "-B", "-X", "utf8", Script(script) }.Concat(arguments).ToArray());
        info.Environment["HL_7ZIP"] = FindSevenZip() ?? "";
        return info;
    }

    private async Task<JsonElement> CallReview(params string[] arguments)
    {
        using var process = Process.Start(PythonStart("review.py", arguments));
        Task<string> output = process.StandardOutput.ReadToEndAsync();
        Task<string> errors = process.StandardError.ReadToEndAsync();
        await process.WaitForExitAsync();
        if (process.ExitCode != 0) throw new InvalidOperationException((await errors).Trim());
        using var response = JsonDocument.Parse(await output);
        return response.RootElement.Clone();
    }

    private async Task Run(string path, string instruction, string model)
    {
        if (string.IsNullOrWhiteSpace(instruction)) throw new InvalidOperationException("Введите задание.");
        status.Text = "Проверяю модель и готовлю запрос…";
        if (!(await EnsureOllama()).Contains(model))
            throw new InvalidOperationException("Модель " + model + " недоступна. Повторите проверку Ollama.");
        CheckPath(Settings, Data);
        Directory.CreateDirectory(Path.GetDirectoryName(Settings));
        File.WriteAllText(Settings, model, Encoding.UTF8);
        string report = null;
        bool completed = true;
        if (Directory.Exists(path))
        {
            CheckPath(Path.Combine(path, ".probe"), Library);
            completed = await RunBatch(path, instruction.Trim(), model);
            report = lastReport;
        }
        else
        {
            if (path.Length > 0) CheckPath(path, Library);
            status.Text = "Выполняется запрос к " + model + "…";
            try
            {
                string answer = await Analyze(path, instruction.Trim(), model);
                AppendLive(answer);
                if (path.Length > 0) report = WriteSingleReport(path, answer);
                status.Text = "Готово.";
            }
            catch (OcrUnavailable missing)
            {
                AppendLive(missing.Message);
                status.Text = missing.Message;
                report = WriteSingleReport(path, missing.Message);
            }
            catch (Exception error) when (File.Exists(path))
            {
                Emit("error", error.Message);
                report = WriteSingleReport(path, "ОШИБКА: " + error.Message);
                completed = false;
            }
        }
        Emit("finished", completed);
        if (report != null)
        {
            Emit("status", "Готовлю рекомендации по файлам…");
            Emit("review", await CallReview("prepare", path, report));
        }
    }

    private async Task Dispatch(JsonElement request)
    {
        string Arg(string key) => request.TryGetProperty(key, out var item) && item.ValueKind == JsonValueKind.String
            ? item.GetString() : "";
        switch (Arg("operation"))
        {
            case "connect":
                status.Text = "Проверяю локальную Ollama…";
                string[] installed = await EnsureOllama();
                CheckPath(Settings, Data);
                string preferred = File.Exists(Settings) ? File.ReadAllText(Settings).Trim() : DefaultModel;
                Emit("models", new { installed, preferred });
                break;
            case "run":
                await Run(Arg("path"), Arg("instruction"), Arg("model"));
                break;
            case "pick":
                string path = Arg("path");
                CheckPath(Directory.Exists(path) ? Path.Combine(path, ".probe") : path, Library);
                Emit("selected", path);
                break;
            case "latest":
                Emit("review", await CallReview("latest"));
                break;
            case "apply":
                string action = Arg("action");
                string session = Arg("session");
                if (!new[] { "library", "trash", "review" }.Contains(action) || !Guid.TryParseExact(session, "N", out _))
                    throw new InvalidOperationException("Недопустимое решение.");
                Emit("review", await CallReview("apply", session, Arg("item"), action));
                break;
            case "save":
                File.WriteAllText(Arg("path"), Arg("text"), Encoding.UTF8);
                Emit("status", "Результат сохранён.");
                break;
            default:
                throw new InvalidOperationException("Неизвестная операция.");
        }
    }

    private static async Task<int> Main(string[] args)
    {
        Console.InputEncoding = new UTF8Encoding(false);
        Console.OutputEncoding = new UTF8Encoding(false);
        Encoding.RegisterProvider(CodePagesEncodingProvider.Instance);
        try
        {
            var app = new HomeLibrary();
            if (args.Length == 2 && args[0] == "--check-extract")
            {
                Emit("append", ReadDocument(args[1]));
                return 0;
            }
            if (args.Length >= 2 && args[0] == "--batch")
            {
                CheckPath(Path.Combine(args[1], ".probe"), Library);
                if (!(await app.EnsureOllama()).Contains(DefaultModel))
                    throw new InvalidOperationException("Не найдена модель " + DefaultModel);
                return await app.RunBatch(args[1], app.templates[0], DefaultModel,
                    args.Length > 2 ? args.Skip(2) : null) ? 0 : 2;
            }
            using var request = JsonDocument.Parse(await Console.In.ReadLineAsync() ?? "{}");
            await app.Dispatch(request.RootElement);
            return 0;
        }
        catch (Exception error)
        {
            Emit("error", error.Message);
            return 1;
        }
    }
}
