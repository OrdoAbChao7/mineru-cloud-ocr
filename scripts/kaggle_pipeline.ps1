param(
    [Parameter(Mandatory=$true, Position=0)]
    [ValidateSet("upload", "run", "status", "pull")]
    [string]$Action,

    [string]$ConfigPath = ".\config.json",

    [ValidateSet("test", "full")]
    [string]$Mode = "test",

    [string]$TokenFile = "",

    [switch]$Yes
)

$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$WorkDir = Split-Path -Parent (Resolve-Path $ConfigPath).Path
$Config = Get-Content -Raw -Encoding UTF8 (Resolve-Path $ConfigPath).Path | ConvertFrom-Json

$DatasetDir = Join-Path $WorkDir "dataset"
$KernelDir = Join-Path $WorkDir "kernel"
$OutputDir = Join-Path $WorkDir "output"
New-Item -ItemType Directory -Force -Path $DatasetDir, $KernelDir, $OutputDir | Out-Null

if ($TokenFile -ne "") {
    if (Test-Path -LiteralPath $TokenFile) {
        $env:KAGGLE_API_TOKEN = (Resolve-Path $TokenFile).Path
        Write-Host "[Info] Using Kaggle token file: $env:KAGGLE_API_TOKEN" -ForegroundColor Cyan
    } else {
        throw "Token file not found: $TokenFile"
    }
}

function Write-JsonNoBom {
    param([string]$Path, $Obj)
    $text = $Obj | ConvertTo-Json -Depth 6
    [System.IO.File]::WriteAllText($Path, $text, [System.Text.UTF8Encoding]::new($false))
}

function Ensure-Metadata {
    $dsMeta = @{
        title = "Scanned PDFs OCR Input"
        id = $Config.dataset_slug
        licenses = @(@{ name = "other" })
        isPrivate = $true
    }
    Write-JsonNoBom -Path (Join-Path $DatasetDir "dataset-metadata.json") -Obj $dsMeta

    $knMeta = @{
        id = $Config.kernel_slug
        title = "MinerU Dual T4 OCR"
        code_file = "kaggle_dual_t4_ocr.py"
        language = "python"
        kernel_type = "script"
        is_private = $true
        enable_gpu = $true
        enable_internet = $true
        machine_shape = "NvidiaTeslaT4"
        dataset_sources = @($Config.dataset_slug)
        competition_sources = @()
        kernel_sources = @()
        model_sources = @()
    }
    Write-JsonNoBom -Path (Join-Path $KernelDir "kernel-metadata.json") -Obj $knMeta
    Copy-Item -LiteralPath (Join-Path $ScriptDir "kaggle_dual_t4_ocr.py") -Destination (Join-Path $KernelDir "kaggle_dual_t4_ocr.py") -Force
}

function Stage-DatasetPdfs {
    param([string]$StageMode)

    Get-ChildItem -Path $DatasetDir -Filter "*.pdf" | Remove-Item -Force
    $manifest = @{}

    if ($StageMode -eq "test") {
        $item = $Config.target_pdfs | Where-Object { $_.ascii -eq $Config.test_ascii } | Select-Object -First 1
        if ($null -eq $item) { $item = $Config.target_pdfs | Select-Object -First 1 }
        $src = Join-Path $Config.source_pdf_dir $item.original
        if (!(Test-Path -LiteralPath $src)) { throw "Test PDF not found: $src" }
        Copy-Item -LiteralPath $src -Destination (Join-Path $DatasetDir $item.ascii) -Force
        $manifest[$item.ascii] = $item.title
        Write-Host "[Stage] Test mode: $($item.ascii) -> $($item.title)" -ForegroundColor Yellow
    } else {
        foreach ($item in $Config.target_pdfs) {
            $src = Join-Path $Config.source_pdf_dir $item.original
            if (!(Test-Path -LiteralPath $src)) { throw "Target PDF not found: $src" }
            Copy-Item -LiteralPath $src -Destination (Join-Path $DatasetDir $item.ascii) -Force
            $manifest[$item.ascii] = $item.title
            Write-Host "[Stage] Full mode: $($item.ascii) -> $($item.title)" -ForegroundColor Green
        }
    }

    Write-JsonNoBom -Path (Join-Path $DatasetDir "manifest.json") -Obj $manifest
}

Ensure-Metadata

switch ($Action) {
    "upload" {
        Stage-DatasetPdfs -StageMode $Mode
        $dsSlug = $Config.dataset_slug
        $exists = $false
        try {
            $null = kaggle datasets status $dsSlug 2>&1
            if ($LASTEXITCODE -eq 0) { $exists = $true }
        } catch { $exists = $false }

        if ($exists) {
            kaggle datasets version -p $DatasetDir -m "Update PDFs ($Mode mode)" --dir-mode zip
        } else {
            kaggle datasets create -p $DatasetDir --dir-mode zip
        }
        if ($LASTEXITCODE -ne 0) { throw "Dataset upload failed ($LASTEXITCODE)" }
        Write-Host "[Done] Private dataset uploaded: $dsSlug" -ForegroundColor Green
    }

    "run" {
        $stagedPdfs = Get-ChildItem -Path $DatasetDir -Filter "*.pdf"
        Write-Host "Kernel: $($Config.kernel_slug) | Dataset: $($Config.dataset_slug) (Private) | Staged PDFs: $($stagedPdfs.Count)" -ForegroundColor Yellow
        if (-not $Yes) {
            $confirm = Read-Host "Push and run on Kaggle T4 x2? (y/N)"
            if ($confirm -notin @("y", "Y", "yes", "YES")) { exit 0 }
        }
        kaggle kernels push -p $KernelDir --accelerator NvidiaTeslaT4
        if ($LASTEXITCODE -ne 0) { throw "Kernel push failed ($LASTEXITCODE)" }
        Write-Host "[Done] Kernel pushed and queued on Kaggle T4 x2!" -ForegroundColor Green
    }

    "status" {
        kaggle kernels status $Config.kernel_slug
    }

    "pull" {
        kaggle kernels status $Config.kernel_slug
        kaggle kernels output $Config.kernel_slug -p $OutputDir
        if ($LASTEXITCODE -ne 0) { throw "Failed to pull kernel output." }
        $zipPath = Join-Path $OutputDir "all_textbooks_md.zip"
        if (Test-Path -LiteralPath $zipPath) {
            $extractDir = Join-Path $OutputDir "extracted"
            New-Item -ItemType Directory -Force -Path $extractDir | Out-Null
            Expand-Archive -Path $zipPath -DestinationPath $extractDir -Force
            Write-Host "[Done] Extracted to: $extractDir" -ForegroundColor Green
            Get-ChildItem -Path $extractDir -Recurse -File | Select-Object FullName, Length | Format-Table -AutoSize
        }
    }
}
