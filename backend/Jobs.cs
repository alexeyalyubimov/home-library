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
    private string job;
    private string batchToken;
    private bool batchHasItems;
    private bool stopped;
    private long pauseMs, inputTokens, outputTokens, lastInput, lastOutput;
    private double tokenRate;
    private int requests, transferErrors, pendingItems, movedItems;
    private readonly Dictionary<string, (int count, long bytes, long milliseconds)> fileTypes = new();
    private readonly Dictionary<string, (int count, long bytes)> queuedTypes = new();
    private readonly List<long> books = new();
    private readonly Stopwatch jobClock = new();
    private sealed class JobStopped : Exception { }

    private void SetJob(string id)
    {
        if (!Guid.TryParseExact(id, "N", out _))
            throw new InvalidOperationException("Неверный номер задачи.");
        job = id.ToLowerInvariant();
    }

    private string JobCommandPath => Path.Combine(Data, "work", "controls", job + ".txt");

    private void SetJobCommand(string command)
    {
        if (command is not ("pause" or "resume" or "stop"))
            throw new InvalidOperationException("Неизвестная команда задачи.");
        CheckPath(JobCommandPath, Data);
        Directory.CreateDirectory(Path.GetDirectoryName(JobCommandPath));
        AtomicText(JobCommandPath, command);
    }

    private async Task Checkpoint()
    {
        if (job == null) return;
        CheckPath(JobCommandPath, Data);
        string Command()
        {
            try { return File.ReadAllText(JobCommandPath); }
            catch (IOException) { return ""; }
        }
        string state = Command();
        if (state == "pause")
        {
            long start = jobClock.ElapsedMilliseconds;
            Emit("job-state", "paused");
            do { await Task.Delay(250); state = Command(); } while (state == "pause");
            pauseMs += jobClock.ElapsedMilliseconds - start;
            if (state != "stop") Emit("job-state", "running");
        }
        if (state == "stop") throw new JobStopped();
    }

    private static void AtomicText(string path, string value)
    {
        string temporary = path + "." + Guid.NewGuid().ToString("N") + ".tmp";
        try
        {
            File.WriteAllText(temporary, value, new UTF8Encoding(false));
            File.Move(temporary, path, true);
        }
        finally { File.Delete(temporary); }
    }

    private void PersistManifests(string report)
    {
        AtomicText(report + ".files.json", JsonSerializer.Serialize(reportFiles));
        if (archiveMembers.Count != 0)
            AtomicText(report + ".members.json", JsonSerializer.Serialize(archiveMembers));
    }

    private async Task ApplyBatchItem(string folder, string report, string file, string sha, string answer, string model, string instruction)
    {
        string payload = Path.Combine(Data, "work", batchToken + ".json");
        CheckPath(payload, Data);
        Directory.CreateDirectory(Path.GetDirectoryName(payload));
        try
        {
            AtomicText(payload, JsonSerializer.Serialize(new { root = folder, path = file, sha, answer, model, instruction }));
            var outcome = await CallReview("batch-item", batchToken, report, payload);
            batchHasItems = true;
            transferErrors += outcome.GetProperty("failed").GetInt32();
            movedItems += outcome.GetProperty("moved").GetInt32();
            pendingItems += outcome.GetProperty("pending").GetInt32();
        }
        finally { File.Delete(payload); }
    }

    private async Task<bool> FinishBatch(bool completed)
    {
        if (batchHasItems)
        {
            Emit("status", "Загружаю итоговые решения…");
            Emit("review", await CallReview("report", batchToken));
        }
        Emit("job-state", stopped ? "stopped" : "completed");
        return completed && !stopped && transferErrors == 0;
    }

    private void RecordRequest(JsonElement response, long start)
    {
        if (job == null) return;
        requests++;
        long Read(string name) => response.TryGetProperty(name, out var value) && value.TryGetInt64(out long n) ? n : 0;
        lastInput = Read("prompt_eval_count");
        lastOutput = Read("eval_count");
        inputTokens += lastInput;
        outputTokens += lastOutput;
        modelMs += Environment.TickCount64 - start;
        long ns = Read("eval_duration");
        tokenRate = ns > 0 ? lastOutput * 1e9 / ns : 0;
        Emit("tokens", new { inputTokens, outputTokens, lastInput, lastOutput, tokenRate, requests });
    }

    private long extractMs, modelMs, sortingMs;
    private static string HistoryFolder => Path.Combine(Data, "work", "task-history");

    private void SaveTask(string folder, string report, string model, DateTimeOffset started, string state,
        int total, int passed, int failed, int skipped, int copies, Dictionary<string, int> remaining)
    {
        if (job == null) return;
        long elapsedMs = jobClock.ElapsedMilliseconds;
        int done = passed + failed + skipped + copies;
        int left = Math.Max(0, total - done);
        double? forecastSeconds = null;
        if (done >= 5 && remaining.All(pair => pair.Value == 0 ||
            fileTypes.TryGetValue(pair.Key, out var item) && item.count >= 2))
            forecastSeconds = remaining.Sum(pair => pair.Value == 0 ? 0 :
                pair.Value * fileTypes[pair.Key].milliseconds / (double)fileTypes[pair.Key].count / 1000);
        var stats = new {
            id = job, folder = ReportPath(folder), report = ReportPath(report), model, started,
            updated = DateTimeOffset.Now, state, total, done, left, passed, failed, skipped, copies,
            pending = pendingItems, moved = movedItems, transferErrors, elapsedMs, activeMs = elapsedMs - pauseMs, pauseMs,
            extractMs, modelMs, sortingMs, requests, inputTokens, outputTokens, forecastSeconds,
            archiveMembers = archiveMembers.Values.Sum(archive => archive.members.Count),
            books = new { count = books.Count, minMs = books.Count > 0 ? books.Min() : (long?)null,
                maxMs = books.Count > 0 ? books.Max() : (long?)null,
                meanMs = books.Count > 0 ? books.Average() : (double?)null },
            totalBytes = queuedTypes.Values.Sum(pair => pair.bytes),
            queuedTypes = queuedTypes.ToDictionary(pair => pair.Key, pair => new { pair.Value.count, pair.Value.bytes }),
            types = fileTypes.ToDictionary(pair => pair.Key, pair => new {
                pair.Value.count, pair.Value.bytes, pair.Value.milliseconds }),
        };
        CheckPath(Path.Combine(HistoryFolder, job + ".json"), Data);
        Directory.CreateDirectory(HistoryFolder);
        AtomicText(Path.Combine(HistoryFolder, job + ".json"), JsonSerializer.Serialize(stats));
        Emit("task-progress", stats);
    }

    private static JsonElement[] ReadTaskHistory()
    {
        CheckPath(Path.Combine(HistoryFolder, ".check"), Data);
        if (!Directory.Exists(HistoryFolder)) return Array.Empty<JsonElement>();
        return Directory.EnumerateFiles(HistoryFolder, "*.json").OrderByDescending(File.GetLastWriteTimeUtc)
            .Select(path => {
                CheckPath(path, Data);
                return JsonSerializer.Deserialize<JsonElement>(File.ReadAllText(path));
            }).ToArray();
    }
}
