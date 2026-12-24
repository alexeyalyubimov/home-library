param([Parameter(Mandatory)][string]$Source,[Parameter(Mandatory)][string]$Output)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object Text.UTF8Encoding($false)
$app = $null
$doc = $null
$options = $null
try {
    $app = New-Object -ComObject Word.Application
    $app.Visible = $false
    $app.DisplayAlerts = 0
    $app.AutomationSecurity = 3
    $options = $app.Options
    $previous = $options.UpdateLinksAtOpen
    $options.UpdateLinksAtOpen = $false
    $doc = $app.Documents.OpenNoRepairDialog($Source, $false, $true, $false)
    $text = $doc.Content.Text
    if ([string]::IsNullOrWhiteSpace($text)) { throw 'Старый DOC не содержит читаемого текста' }
    [IO.File]::WriteAllText($Output, $text, (New-Object Text.UTF8Encoding($false)))
} finally {
    if ($doc) { try { $doc.Close(0) } catch {} }
    if ($options) { try { $options.UpdateLinksAtOpen = $previous } catch {} }
    if ($app) { try { $app.Quit(0) } catch {} }
}
