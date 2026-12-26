param(
    [Parameter(Mandatory)][string]$Source,
    [Parameter(Mandatory)][string]$Output,
    [Parameter(Mandatory)][ValidateSet('.xls', '.ppt')][string]$Format
)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object Text.UTF8Encoding($false)
$app = $null
$document = $null
$previousSecurity = $null
$program = if ($Format -eq '.xls') { 'Excel' } else { 'PowerPoint' }
$processName = if ($Format -eq '.xls') { 'EXCEL' } else { 'POWERPNT' }
if (Get-Process -Name $processName -ErrorAction SilentlyContinue) {
    throw "Закройте $program либо установите LibreOffice для фонового чтения $Format."
}
try {
    $app = New-Object -ComObject "$program.Application"
    $previousSecurity = $app.AutomationSecurity
    $app.AutomationSecurity = 3
    if ($Format -eq '.xls') {
        $app.Visible = $false
        $app.DisplayAlerts = $false
        $app.EnableEvents = $false
        $missing = [Type]::Missing
        $document = $app.Workbooks.Open($Source, 0, $true, $missing, '', '', $true,
            $missing, $missing, $false, $false, $missing, $false)
        $document.SaveAs($Output, 51)
    } else {
        $app.DisplayAlerts = 1
        $document = $app.Presentations.Open($Source, -1, 0, 0)
        $document.SaveCopyAs($Output, 24, 0)
    }
} finally {
    if ($document) {
        try {
            if ($Format -eq '.xls') { $document.Close($false) }
            else { $document.Close() }
        } catch { }
    }
    if ($app) {
        if ($null -ne $previousSecurity) { try { $app.AutomationSecurity = $previousSecurity } catch { } }
        try { $app.Quit() } catch { }
    }
}
