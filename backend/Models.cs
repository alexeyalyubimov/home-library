using System;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Net.Http;
using System.Net.Http.Json;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;

internal sealed partial class HomeLibrary
{
    private const long GiB = 1024L * 1024 * 1024;
    private const int ModelContext = 4096;
    private static readonly string[] ModelCatalog = {
        "qwen2.5:0.5b", "qwen2.5:1.5b", "qwen2.5:3b", "qwen2.5:7b",
        "qwen3:4b", "qwen3:8b", DefaultModel,
    };

    [StructLayout(LayoutKind.Sequential)]
    private struct MemoryStatus
    {
        public uint Size, Load;
        public ulong Total, Available, TotalPageFile, AvailablePageFile,
            TotalVirtual, AvailableVirtual, AvailableExtendedVirtual;
    }

    [DllImport("kernel32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool GlobalMemoryStatusEx(ref MemoryStatus status);

    private static long? AvailableMemory()
    {
        if (!OperatingSystem.IsWindows()) return null;
        var value = new MemoryStatus { Size = (uint)Marshal.SizeOf<MemoryStatus>() };
        return GlobalMemoryStatusEx(ref value) ? (long)value.Available : null;
    }

    private static async Task<long?> AvailableVideoMemory()
    {
        string tool = FindTool("nvidia-smi");
        if (tool == null && OperatingSystem.IsWindows())
            tool = Existing(Path.Combine(Environment.SystemDirectory, "nvidia-smi.exe"));
        if (tool == null) return null;
        using var process = Process.Start(StartInfo(tool, "--query-gpu=memory.free", "--format=csv,noheader,nounits"));
        Task<string> output = process.StandardOutput.ReadToEndAsync();
        using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(4));
        try { await process.WaitForExitAsync(timeout.Token); }
        catch (OperationCanceledException)
        {
            if (!process.HasExited) process.Kill();
            return null;
        }
        if (process.ExitCode != 0) return null;
        long highest = (await output).Split('\n').Select(value => long.TryParse(value.Trim(), out long mib) ? mib : 0).Max();
        return highest > 0 ? highest * 1024 * 1024 : null;
    }

    private static (string path, long? available) ModelStorage()
    {
        string path = Environment.GetEnvironmentVariable("OLLAMA_MODELS");
        if (string.IsNullOrWhiteSpace(path))
            path = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), ".ollama", "models");
        if (!Path.IsPathFullyQualified(path)) return (path, null);
        try { return (path, new DriveInfo(Path.GetPathRoot(path)).AvailableFreeSpace); }
        catch (IOException) { return (path, null); }
        catch (UnauthorizedAccessException) { return (path, null); }
    }

    private static string[] OfficialTag(string model)
    {
        if (!Regex.IsMatch(model, @"\A[a-z0-9][a-z0-9._-]{0,80}:[a-z0-9][a-z0-9._-]{0,80}\z",
                           RegexOptions.CultureInvariant))
            throw new InvalidOperationException("Введите тег из каталога Ollama в виде модель:вариант.");
        return model.Split(':');
    }

    private static async Task<long?> DownloadSize(string model)
    {
        string[] tag = OfficialTag(model);
        using var registry = new HttpClient(new HttpClientHandler { AllowAutoRedirect = false })
        { Timeout = TimeSpan.FromSeconds(12) };
        try
        {
            using var response = await registry.GetAsync($"https://registry.ollama.ai/v2/library/{tag[0]}/manifests/{tag[1]}");
            if (response.StatusCode == System.Net.HttpStatusCode.NotFound)
                throw new InvalidOperationException("Такой тег в официальном каталоге Ollama не найден.");
            if (!response.IsSuccessStatusCode) return null;
            using var manifest = JsonDocument.Parse(await response.Content.ReadAsStringAsync());
            return manifest.RootElement.GetProperty("layers").EnumerateArray()
                .Sum(layer => layer.GetProperty("size").GetInt64());
        }
        catch (HttpRequestException) { return null; }
        catch (OperationCanceledException) { return null; }
    }

    private static string Size(long? bytes) => bytes.HasValue
        ? (bytes.Value / (double)GiB).ToString("0.0", CultureInfo.GetCultureInfo("ru-RU")) + " ГиБ"
        : "не удалось определить";

    private static async Task DiagnoseModel(string model)
    {
        await DiagnoseSize(await DownloadSize(model));
    }

    private static async Task DiagnoseSize(long? download)
    {
        var (storage, free) = ModelStorage();
        long? ram = AvailableMemory();
        long? video = await AvailableVideoMemory();
        long? estimated = download + GiB + download / 4;
        string advice;
        if (download.HasValue && free.HasValue && download.Value > free.Value)
            advice = "Свободного места меньше полного размера модели. Освободите место или выберите меньший вариант. При обновлении Ollama может использовать уже загруженные слои.";
        else if (estimated.HasValue && video >= estimated)
            advice = "Видеопамяти предварительно достаточно. Подтвердите результат пробным заданием.";
        else if (estimated.HasValue && ram >= estimated)
            advice = "Модель может запуститься с участием процессора. Если обработка медленная, выберите меньший вариант.";
        else if (estimated.HasValue && ram.HasValue && video.HasValue && ram + video < estimated)
            advice = "Памяти, вероятно, недостаточно. Выберите более компактный вариант.";
        else
            advice = "Нужен пробный запуск. По доступным данным скорость и возможность загрузки в память оценить нельзя.";
        Emit("model-diagnosis", $"Полный размер загрузки: {Size(download)}. Свободно: {Size(free)}. " +
            $"Предполагаемое хранилище Ollama: {storage}. Свободная ОЗУ: {Size(ram)}. " +
            $"Свободная видеопамять: {Size(video)}. Оценка памяти при контексте {ModelContext}: {Size(estimated)}. {advice}");
    }

    private async Task<string> PullModel(string model, long? size = null)
    {
        if (model.StartsWith("hf.co/", StringComparison.Ordinal)) HuggingFaceReference(model);
        else OfficialTag(model);
        Emit("model-progress", new { model, size = Size(size), percent = (int?)null });
        string executable = FindOllama() ?? throw new InvalidOperationException("Установите Ollama для Windows, затем повторите загрузку.");
        await EnsureOllama();
        var start = StartInfo(executable, "pull", model);
        start.Environment["OLLAMA_HOST"] = OllamaAddress.Authority;
        using var process = Process.Start(start);
        async Task<string> ReadProgress(StreamReader reader)
        {
            string last = "";
            string lastStage = "";
            long lastUpdate = 0;
            while (await reader.ReadLineAsync() is string line)
            {
                string text = Regex.Replace(line, @"\x1B(?:\[[0-?]*[ -/]*[@-~]|[@-Z\\-_])", "").Trim();
                if (text.Length == 0) continue;
                last = text;
                var match = Regex.Match(text, @"(\d{1,3})%");
                string stage = match.Success ? "Загрузка модели: " + match.Groups[1].Value + "%." : text;
                long now = Environment.TickCount64;
                if (stage != lastStage && (now - lastUpdate >= 1800 || !match.Success))
                {
                    if (match.Success && int.TryParse(match.Groups[1].Value, out int percent))
                        Emit("model-progress", new { model, size = Size(size), percent = Math.Clamp(percent, 0, 100) });
                    else Emit("model-status", stage);
                    lastStage = stage;
                    lastUpdate = now;
                }
            }
            return last;
        }
        var output = ReadProgress(process.StandardOutput);
        var error = ReadProgress(process.StandardError);
        await process.WaitForExitAsync();
        await output;
        string details = await error;
        if (process.ExitCode != 0)
            throw new InvalidOperationException("Ollama не загрузила модель. " + details);
        string installed = (await GetModels()).FirstOrDefault(name => name.Equals(model, StringComparison.OrdinalIgnoreCase));
        if (installed == null)
            throw new InvalidOperationException("Загрузка завершилась, но модель ещё не появилась в списке Ollama.");
        Emit("model-progress", new { model = installed, size = Size(size), percent = 100 });
        return installed;
    }

    private async Task<(double seconds, double rate, bool formatted)> BenchmarkRequest(string model, string text)
    {
        var timer = Stopwatch.StartNew();
        using var request = await http.PostAsJsonAsync("api/generate", new
        {
            model, stream = false, format = "json", think = false,
            prompt = "Верни JSON с полями author, title, type. Определи автора, название и вид документа.\n" + text,
            options = new { num_ctx = ModelContext, num_predict = 160, temperature = 0 },
        });
        if (!request.IsSuccessStatusCode)
            throw new InvalidOperationException($"Ollama вернула {(int)request.StatusCode}: " +
                await request.Content.ReadAsStringAsync());
        using var response = JsonDocument.Parse(await request.Content.ReadAsStringAsync());
        JsonElement value = response.RootElement;
        bool formatted = false;
        try
        {
            using var card = JsonDocument.Parse(value.GetProperty("response").GetString() ?? "");
            formatted = card.RootElement.ValueKind == JsonValueKind.Object &&
                new[] { "author", "title", "type" }.All(key => card.RootElement.TryGetProperty(key, out var field)
                    && field.ValueKind == JsonValueKind.String && !string.IsNullOrWhiteSpace(field.GetString()));
        }
        catch (JsonException) { }
        double rate = value.TryGetProperty("eval_count", out var count) &&
            value.TryGetProperty("eval_duration", out var duration) && duration.GetInt64() > 0
            ? count.GetInt64() / (duration.GetInt64() / 1e9) : 0;
        return (timer.Elapsed.TotalSeconds, rate, formatted);
    }

    private async Task TestModel(string model)
    {
        if (!(await EnsureOllama()).Contains(model))
            throw new InvalidOperationException("Модель отсутствует в списке установленных.");
        const string sample = "Автор: Иван Иванов. Название: Как вести домашнюю библиотеку. Вид: учебное пособие.";
        var first = await BenchmarkRequest(model, sample);
        Emit("model-status", "Первый ответ получен. Проверяю фрагмент обычной длины.");
        const string paragraph = "В каталоге домашней библиотеки записывают название книги, автора и год издания. " +
            "При повторном вводе сначала проверяют, есть ли запись об этом издании. ";
        var repeat = await BenchmarkRequest(model, sample + "\n" + string.Concat(Enumerable.Repeat(paragraph,
            (SectionSize - sample.Length) / paragraph.Length)));
        if (!first.formatted || !repeat.formatted)
            throw new InvalidOperationException("Модель ответила, но не вернула полную карточку JSON. Выберите другой вариант.");
        string advice = repeat.seconds > 60 || (repeat.rate > 0 && repeat.rate < 4)
            ? "Обработка медленная. Попробуйте меньший вариант модели." : "Модель справилась с пробным заданием HL.";
        Emit("model-benchmark", $"{advice} Первый запрос: {first.seconds:0.0} с. " +
            $"Повторный запрос с типовым фрагментом: {repeat.seconds:0.0} с. " +
            (repeat.rate > 0 ? $"Генерация: {repeat.rate:0.0} токенов/с." : ""));
    }
}
