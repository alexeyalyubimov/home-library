using System;
using System.Linq;
using System.Net.Http;
using System.Text.Json;
using System.Text.RegularExpressions;
using System.Threading.Tasks;

internal sealed partial class HomeLibrary
{
    private static readonly HttpClient hub = new(new HttpClientHandler { AllowAutoRedirect = false })
    { BaseAddress = new Uri("https://huggingface.co/"), Timeout = TimeSpan.FromSeconds(20) };
    private const string HubRepo = @"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}/[A-Za-z0-9][A-Za-z0-9_.-]{0,95}";
    private const string HubFile = @"[A-Za-z0-9][A-Za-z0-9_.-]{0,150}\.gguf";
    private static Match HuggingFaceReference(string model)
    {
        var parsed = Regex.Match(model, @"\Ahf\.co/(" + HubRepo + "):(" + HubFile + @")\z", RegexOptions.IgnoreCase);
        if (!parsed.Success) throw new InvalidOperationException("Выберите вариант GGUF из каталога Hugging Face.");
        return parsed;
    }

    private static async Task<JsonElement> HubJson(string path)
    {
        using var response = await hub.GetAsync(path);
        if (!response.IsSuccessStatusCode)
            throw new InvalidOperationException("Каталог Hugging Face вернул HTTP " + (int)response.StatusCode + ".");
        return JsonSerializer.Deserialize<JsonElement>(await response.Content.ReadAsStringAsync());
    }

    private static async Task SearchHuggingFace(string query)
    {
        query = query.Trim();
        if (query.Length < 2 || query.Length > 120)
            throw new InvalidOperationException("Введите от 2 до 120 символов для поиска.");
        var results = await HubJson("api/models?filter=gguf&pipeline_tag=text-generation&limit=35&search=" + Uri.EscapeDataString(query));
        Emit("hf-results", results.EnumerateArray().Where(item =>
            (!item.TryGetProperty("gated", out var gated) || gated.ValueKind == JsonValueKind.False) &&
            (!item.TryGetProperty("private", out var hidden) || hidden.ValueKind == JsonValueKind.False))
            .Select(item => item.GetProperty("id").GetString()).Where(id => Regex.IsMatch(id, @"\A" + HubRepo + @"\z")).ToArray());
    }

    private sealed record HubVariant(string model, string name, long? bytes);
    private static async Task<HubVariant[]> HubVariants(string repository)
    {
        if (!Regex.IsMatch(repository, @"\A" + HubRepo + @"\z"))
            throw new InvalidOperationException("Неизвестный репозиторий Hugging Face.");
        var info = await HubJson("api/models/" + repository + "?blobs=true");
        if (!info.TryGetProperty("siblings", out var files)) return Array.Empty<HubVariant>();
        return files.EnumerateArray().Select(file =>
        {
            string name = file.GetProperty("rfilename").GetString();
            long? bytes = file.TryGetProperty("size", out var size) && size.TryGetInt64(out long n) ? n : null;
            return new HubVariant("hf.co/" + repository + ":" + name, name, bytes);
        }).Where(file => Regex.IsMatch(file.name, @"\A" + HubFile + @"\z", RegexOptions.IgnoreCase)
            && !Regex.IsMatch(file.name, @"-\d{5}-of-\d{5}\.", RegexOptions.IgnoreCase)
            && !file.name.StartsWith("mmproj", StringComparison.OrdinalIgnoreCase)).ToArray();
    }

    private static async Task HuggingFaceFiles(string repository) =>
        Emit("hf-variants", (await HubVariants(repository)).Select(v => new { v.model, v.name, size = Size(v.bytes) }));

    private static async Task<long?> HuggingFaceSize(string model)
    {
        Match parsed = HuggingFaceReference(model);
        var selected = (await HubVariants(parsed.Groups[1].Value)).FirstOrDefault(v => v.model == model)
            ?? throw new InvalidOperationException("Выбранный вариант GGUF недоступен.");
        return selected.bytes;
    }

    private static async Task DiagnoseHuggingFace(string model)
    {
        var reference = HuggingFaceReference(model);
        long? size = await HuggingFaceSize(model);
        var info = await HubJson("api/models/" + reference.Groups[1].Value);
        bool hasRussian = info.TryGetProperty("tags", out var tags) && tags.ValueKind == JsonValueKind.Array &&
            tags.EnumerateArray().Any(tag => tag.ValueKind == JsonValueKind.String && tag.GetString() == "ru");
        string language = hasRussian ? "В карточке заявлен русский язык." : "В карточке нет отметки о русском языке.";
        bool tuned = Regex.IsMatch(reference.Groups[1].Value, "instruct|chat", RegexOptions.IgnoreCase);
        string task = tuned ? "Название указывает на модель для инструкций или диалога."
                            : "По названию подготовку к инструкциям определить нельзя.";
        Emit("hf-suitability", language + " " + task +
            " Качество классификации и заполнения карточек HL проверим русским пробным заданием после загрузки. Совместимость GGUF проверит установленная Ollama.");
        await DiagnoseSize(size);
    }

    private async Task PullAndConnect(string model, long? size = null)
    {
        string installed = await PullModel(model, size);
        Emit("model-installed", await GetModels());
        await TestModel(installed);
        Emit("model-connected", installed);
    }
}
