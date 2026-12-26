using System;
using System.Collections.Generic;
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
    private static bool Portable => Environment.GetEnvironmentVariable("HL_WORKSPACE") == "1";
    private static string Inbox => Portable ? Path.Combine(Library, "К обработке") : Library;
    private static string Reports => Portable ? Path.Combine(Library, "Отчёт") : Path.Combine(Data, "reports");
    private static string Settings => Path.Combine(Data, "config", "model.txt");
    private static string WordPowerShell => Path.Combine(Environment.SystemDirectory, @"WindowsPowerShell\v1.0\powershell.exe");
    private sealed record ArchiveMembers(string sha, Dictionary<string, string> members, int unreadable);
    private Dictionary<string, Dictionary<string, string[]>> historicalCards = new();
    private readonly Dictionary<string, string> documentCards = new(StringComparer.Ordinal);
    private readonly Dictionary<string, ArchiveMembers> archiveMembers = new();
    private readonly Dictionary<string, string> reportFiles = new();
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

    private async Task Run(string path, string instruction, string model, string reprocess = "")
    {
        if (string.IsNullOrWhiteSpace(instruction)) throw new InvalidOperationException("Введите задание.");
        await CallReview("recover");
        if (instruction.Trim() == templates[0] || instruction.Trim() == templates[2])
            historicalCards = (await CallReview("historical-conflicts"))
                .Deserialize<Dictionary<string, Dictionary<string, string[]>>>();
        status.Text = "Проверяю модель и готовлю запрос…";
        if (!(await EnsureOllama()).Contains(model))
            throw new InvalidOperationException("Модель " + model + " недоступна. Повторите проверку Ollama.");
        CheckPath(Settings, Data);
        Directory.CreateDirectory(Path.GetDirectoryName(Settings));
        File.WriteAllText(Settings, model, Encoding.UTF8);
        bool completed;
        if (reprocess.Length > 0)
        {
            string trash = Path.Combine(Library, Portable ? "Корзина" : "К удалению");
            string review = Path.Combine(Library, Portable ? "Ручная проверка" : "На ручную проверку");
            string[] roots = reprocess switch
            {
                "trash" => new[] { trash },
                "review" => new[] { review },
                "all" => new[] { trash, review },
                _ => throw new InvalidOperationException("Неизвестный раздел повторной обработки."),
            };
            JsonElement current = await CallReview("companions");
            var companions = new HashSet<string>(current.EnumerateArray().Select(value => value.GetString()),
                OperatingSystem.IsWindows() ? StringComparer.OrdinalIgnoreCase : StringComparer.Ordinal);
            completed = await RunBatch(Library, instruction.Trim(), model, reprocessRoots: roots.Where(Directory.Exists),
                companions: companions);
        }
        else if (Directory.Exists(path))
        {
            CheckPath(Path.Combine(path, ".probe"), Inbox);
            completed = await RunBatch(path, instruction.Trim(), model);
        }
        else if (path.Length > 0)
        {
            CheckPath(path, Inbox);
            completed = await RunBatch(Path.GetDirectoryName(path), instruction.Trim(), model, new[] { path });
        }
        else
        {
            AppendLive(await Analyze("", instruction.Trim(), model));
            completed = true;
        }
        completed = await FinishBatch(completed);
        Emit("finished", completed);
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
            case "model-catalog":
                Emit("model-catalog", ModelCatalog);
                break;
            case "model-diagnose":
                await DiagnoseModel(Arg("model"));
                break;
            case "model-test":
                await TestModel(Arg("model"));
                break;
            case "model-pull":
                await PullAndConnect(Arg("model"));
                break;
            case "hf-search":
                await SearchHuggingFace(Arg("query"));
                break;
            case "hf-files":
                await HuggingFaceFiles(Arg("repository"));
                break;
            case "hf-diagnose":
                await DiagnoseHuggingFace(Arg("model"));
                break;
            case "hf-pull":
                await PullAndConnect(Arg("model"), await HuggingFaceSize(Arg("model")));
                break;
            case "run":
                SetJob(Arg("job").Length > 0 ? Arg("job") : Guid.NewGuid().ToString("N"));
                await Run(Arg("path"), Arg("instruction"), Arg("model"));
                break;
            case "reprocess":
                string scope = Arg("scope");
                if (!new[] { "all", "trash", "review" }.Contains(scope))
                    throw new InvalidOperationException("Неизвестный раздел повторной обработки.");
                SetJob(Arg("job").Length > 0 ? Arg("job") : Guid.NewGuid().ToString("N"));
                await Run("", Arg("instruction"), Arg("model"), scope);
                break;
            case "job-control":
                SetJob(Arg("job"));
                SetJobCommand(Arg("command"));
                break;
            case "history":
                Emit("history", ReadTaskHistory());
                break;
            case "pick":
                string path = Arg("path");
                CheckPath(Directory.Exists(path) ? Path.Combine(path, ".probe") : path, Inbox);
                Emit("selected", path);
                break;
            case "workspace":
                Emit("workspace", await CallReview("workspace", Arg("action"), Arg("previousLibrary"),
                    Environment.GetEnvironmentVariable("HL_PREVIOUS_DATA") ?? "", Arg("preferences")));
                break;
            case "latest":
                Emit("review", await CallReview("latest"));
                break;
            case "report":
                Emit("review", await CallReview("report", Arg("session")));
                break;
            case "reclassify-preview":
                Emit("reclassification", await CallReview("reclassify-preview"));
                break;
            case "reclassify-identity":
                Emit("identity-updated", await CallReview("reclassify-identity", Arg("document"), Arg("previous"), Arg("author")));
                break;
            case "reclassify-apply":
                Emit("reclassification-complete", await CallReview("reclassify-apply", Arg("token")));
                break;
            case "catalog":
                Emit("catalog", await CallReview("catalog"));
                break;
            case "catalog-open":
                string itemPath = (await CallReview("catalog-path", Arg("path"))).GetString();
                if (!new[] { ".doc", ".docx", ".rtf", ".pdf", ".odt", ".txt", ".md", ".epub", ".fb2",
                    ".docm", ".dotx", ".dotm", ".csv", ".xlsx", ".xlsm", ".ods", ".odp", ".pptx", ".pptm",
                    ".html", ".htm", ".xml", ".tsv", ".markdown", ".rst" }.Contains(Path.GetExtension(itemPath).ToLowerInvariant()))
                    throw new InvalidOperationException("Откройте файл этого формата из проводника по пути в карточке.");
                using (Process.Start(new ProcessStartInfo(itemPath) { UseShellExecute = true })) { }
                break;
            case "apply":
                string action = Arg("action");
                string session = Arg("session");
                if (!new[] { "library", "trash", "review" }.Contains(action) || !Guid.TryParseExact(session, "N", out _))
                    throw new InvalidOperationException("Недопустимое решение.");
                Emit("review", await CallReview("apply", session, Arg("item"), action, Arg("target")));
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
