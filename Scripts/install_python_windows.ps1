param(
    [string]$Url = "https://www.python.org/ftp/python/3.14.6/python-3.14.6-amd64.exe",
    [string]$Mode = "install",
    [string]$SavePath = ""
)

$ErrorActionPreference = "Stop"

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
[System.Windows.Forms.Application]::EnableVisualStyles()

$form = New-Object System.Windows.Forms.Form
$form.Text = "Python"
$form.ClientSize = New-Object System.Drawing.Size(400, 130)
$form.StartPosition = [System.Windows.Forms.FormStartPosition]::CenterScreen
$form.FormBorderStyle = [System.Windows.Forms.FormBorderStyle]::FixedDialog
$form.MaximizeBox = $false
$form.MinimizeBox = $false
$form.ControlBox = $false
$form.TopMost = $true
$form.BackColor = [System.Drawing.Color]::White

$label = New-Object System.Windows.Forms.Label
$label.Text = "Downloading python..."
$label.Font = New-Object System.Drawing.Font("Segoe UI", 12, [System.Drawing.FontStyle]::Regular)
$label.TextAlign = [System.Drawing.ContentAlignment]::MiddleCenter
$label.Location = New-Object System.Drawing.Point(16, 28)
$label.Size = New-Object System.Drawing.Size(368, 30)
$form.Controls.Add($label)

$bar = New-Object System.Windows.Forms.ProgressBar
$bar.Location = New-Object System.Drawing.Point(30, 78)
$bar.Size = New-Object System.Drawing.Size(340, 20)
$bar.Style = [System.Windows.Forms.ProgressBarStyle]::Continuous
$bar.Minimum = 0
$bar.Maximum = 100
$bar.Value = 0
$form.Controls.Add($bar)

$form.Show()
$form.Activate()
[System.Windows.Forms.Application]::DoEvents()

$tmp = Join-Path ([System.IO.Path]::GetTempPath()) ("ocs-python-" + [Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $tmp -Force | Out-Null

$fileName = [System.IO.Path]::GetFileName(([Uri]$Url).AbsolutePath)
if ([string]::IsNullOrWhiteSpace($fileName)) { $fileName = "python-installer.exe" }
$file = Join-Path $tmp $fileName

function Close-BootstrapForm {
    param([int]$Code)
    try { $form.Close(); $form.Dispose() } catch {}
    try { Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue } catch {}
    exit $Code
}

$curl = $null
$systemCurl = Join-Path $env:SystemRoot "System32\curl.exe"
if (Test-Path -LiteralPath $systemCurl) {
    $curl = $systemCurl
} else {
    $cmd = Get-Command "curl.exe" -ErrorAction SilentlyContinue
    if ($cmd) { $curl = $cmd.Source }
}

$total = 0
if ($curl) {
    try {
        $headLines = & $curl "-fsIL" "--max-time" "25" $Url 2>$null
        foreach ($line in $headLines) {
            if ($line -match '^\s*content-length:\s*(\d+)') {
                $total = [int64]$Matches[1]
            }
        }
    } catch {
        $total = 0
    }
}

$downloaded = $false
if ($curl) {
    $argString = '-fL --silent --show-error --retry 2 --connect-timeout 20 -o "' + $file + '" "' + $Url + '"'
    $proc = $null
    try {
        $proc = Start-Process -FilePath $curl -ArgumentList $argString -PassThru -WindowStyle Hidden
    } catch {
        $proc = $null
    }
    if ($proc) {
        if ($total -le 0) {
            $bar.Style = [System.Windows.Forms.ProgressBarStyle]::Marquee
            $bar.MarqueeAnimationSpeed = 30
        }
        while (-not $proc.HasExited) {
            if ($total -gt 0 -and (Test-Path -LiteralPath $file)) {
                try {
                    $len = (Get-Item -LiteralPath $file).Length
                    $pct = [int][Math]::Floor(($len * 100.0) / $total)
                    if ($pct -gt 99) { $pct = 99 }
                    if ($pct -lt 0) { $pct = 0 }
                    $bar.Value = $pct
                } catch {}
            }
            [System.Windows.Forms.Application]::DoEvents()
            Start-Sleep -Milliseconds 80
        }
        $proc.WaitForExit()
        if ($proc.ExitCode -eq 0 -and (Test-Path -LiteralPath $file)) {
            $len = (Get-Item -LiteralPath $file).Length
            if ($len -gt 0 -and ($total -le 0 -or $len -eq $total)) {
                $downloaded = $true
            }
        }
    }
}

if (-not $downloaded -and -not $curl) {
    $bar.Style = [System.Windows.Forms.ProgressBarStyle]::Marquee
    $bar.MarqueeAnimationSpeed = 30
    $form.Refresh()
    [System.Windows.Forms.Application]::DoEvents()
    try {
        $client = New-Object System.Net.WebClient
        $client.DownloadFile($Url, $file)
        if ((Test-Path -LiteralPath $file) -and ((Get-Item -LiteralPath $file).Length -gt 0)) {
            $downloaded = $true
        }
    } catch {
        $downloaded = $false
    }
}

if (-not $downloaded) {
    [System.Windows.Forms.MessageBox]::Show($form, "No se pudo descargar Python. Comprueba tu conexion a internet e intentalo de nuevo.", "Python", [System.Windows.Forms.MessageBoxButtons]::OK, [System.Windows.Forms.MessageBoxIcon]::Warning) | Out-Null
    Close-BootstrapForm 1
}

if ($Mode -eq "download") {
    if ($SavePath) {
        if (Test-Path -LiteralPath $SavePath) { Remove-Item -LiteralPath $SavePath -Force }
        Copy-Item -LiteralPath $file -Destination $SavePath -Force
    }
    $bar.Value = 100
    [System.Windows.Forms.Application]::DoEvents()
    Close-BootstrapForm 0
}

$bar.Style = [System.Windows.Forms.ProgressBarStyle]::Continuous
$bar.Value = 100
$label.Text = "Installing python..."
[System.Windows.Forms.Application]::DoEvents()
$bar.Style = [System.Windows.Forms.ProgressBarStyle]::Marquee
$bar.MarqueeAnimationSpeed = 30

$installArgs = '/quiet InstallAllUsers=0 PrependPath=1 Include_test=0 Include_tcltk=1 Include_pip=1'
$installer = $null
try {
    $installer = Start-Process -FilePath $file -ArgumentList $installArgs -PassThru
} catch {
    $installer = $null
}
if (-not $installer) {
    [System.Windows.Forms.MessageBox]::Show($form, "No se pudo iniciar el instalador de Python.", "Python", [System.Windows.Forms.MessageBoxButtons]::OK, [System.Windows.Forms.MessageBoxIcon]::Warning) | Out-Null
    Close-BootstrapForm 1
}
while (-not $installer.HasExited) {
    [System.Windows.Forms.Application]::DoEvents()
    Start-Sleep -Milliseconds 80
}
$installer.WaitForExit()
$installCode = $installer.ExitCode
if ($installCode -ne 0 -and $installCode -ne 3010) {
    [System.Windows.Forms.MessageBox]::Show($form, "El instalador de Python termino con el codigo $installCode.", "Python", [System.Windows.Forms.MessageBoxButtons]::OK, [System.Windows.Forms.MessageBoxIcon]::Warning) | Out-Null
    Close-BootstrapForm 1
}
Close-BootstrapForm 0
