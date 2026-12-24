param([string]$Source, [string]$Output)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
$rtf = New-Object System.Windows.Forms.RichTextBox
try {
    $rtf.LoadFile($Source, [System.Windows.Forms.RichTextBoxStreamType]::RichText)
    [IO.File]::WriteAllText($Output, $rtf.Text, [Text.UTF8Encoding]::new($false))
} finally {
    $rtf.Dispose()
}
