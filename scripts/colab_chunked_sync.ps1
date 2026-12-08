param(
    [Parameter(Mandatory=$true)]
    [ValidateSet("upload", "download")]
    [string]$Action,

    [Parameter(Mandatory=$true)]
    [string]$Session,

    [Parameter(Mandatory=$true)]
    [string]$LocalPath,

    [Parameter(Mandatory=$true)]
    [string]$RemotePath,

    [string]$ColabBin = "~/.local/bin/colab2",

    [int]$ChunkMB = 35
)

$ErrorActionPreference = "Stop"
$chunkBytes = $ChunkMB * 1MB

function To-WslPath {
    param([string]$WinPath)
    $full = [System.IO.Path]::GetFullPath($WinPath)
    $drive = $full.Substring(0, 1).ToLower()
    $rest = $full.Substring(2).Replace("\", "/")
    return "/mnt/$drive$rest"
}

if ($Action -eq "upload") {
    $fileLen = (Get-Item -LiteralPath $LocalPath).Length
    if ($fileLen -le $chunkBytes) {
        $wslSrc = To-WslPath $LocalPath
        wsl -d Ubuntu -- $ColabBin upload $wslSrc $RemotePath -s $Session
        if ($LASTEXITCODE -ne 0) { exit 1 }
        return
    }

    $tmpDir = Join-Path ([System.IO.Path]::GetDirectoryName($LocalPath)) "_colab_chunks"
    New-Item -ItemType Directory -Force -Path $tmpDir | Out-Null
    $baseName = [System.IO.Path]::GetFileName($LocalPath)
    $fs = [System.IO.File]::OpenRead($LocalPath)
    $buf = New-Object byte[] $chunkBytes
    $idx = 0
    try {
        while (($read = $fs.Read($buf, 0, $buf.Length)) -gt 0) {
            $partPath = Join-Path $tmpDir "$baseName.part$idx"
            $outFs = [System.IO.File]::Create($partPath)
            $outFs.Write($buf, 0, $read)
            $outFs.Close()
            $wslPart = To-WslPath $partPath
            Write-Host "Uploading $baseName.part$idx ($([math]::Round($read/1MB, 1)) MB)..." -ForegroundColor Cyan
            wsl -d Ubuntu -- $ColabBin upload $wslPart "$RemotePath.part$idx" -s $Session
            if ($LASTEXITCODE -ne 0) { exit 1 }
            Remove-Item -LiteralPath $partPath -Force
            $idx++
        }
    } finally {
        $fs.Close()
        Remove-Item -LiteralPath $tmpDir -Recurse -Force -ErrorAction SilentlyContinue
    }

    $pyScript = Join-Path ([System.IO.Path]::GetTempPath()) "colab_reassemble_$(Get-Random).py"
    $pyCode = @"
from pathlib import Path
dst = Path('$RemotePath')
dst.parent.mkdir(parents=True, exist_ok=True)
with open(dst, 'wb') as out:
    for i in range($idx):
        p = Path(f'$RemotePath.part{i}')
        out.write(p.read_bytes())
        p.unlink()
print('Reassembled:', dst, dst.stat().st_size)
"@
    [System.IO.File]::WriteAllText($pyScript, $pyCode, [System.Text.UTF8Encoding]::new($false))
    $wslPy = To-WslPath $pyScript
    wsl -d Ubuntu -- $ColabBin exec -s $Session -f $wslPy
    Remove-Item -LiteralPath $pyScript -Force -ErrorAction SilentlyContinue
    if ($LASTEXITCODE -ne 0) { exit 1 }
}

if ($Action -eq "download") {
    $pySplit = Join-Path ([System.IO.Path]::GetTempPath()) "colab_split_$(Get-Random).py"
    $pyCode = @"
from pathlib import Path
src = Path('$RemotePath')
data = src.read_bytes()
chunk = $chunkBytes
if len(data) <= chunk:
    print('PARTS=0')
else:
    parts = 0
    for i in range(0, len(data), chunk):
        Path(f'$RemotePath.part{parts}').write_bytes(data[i:i+chunk])
        parts += 1
    print(f'PARTS={parts}')
"@
    [System.IO.File]::WriteAllText($pySplit, $pyCode, [System.Text.UTF8Encoding]::new($false))
    $wslSplit = To-WslPath $pySplit
    $out = wsl -d Ubuntu -- $ColabBin exec -s $Session -f $wslSplit 2>&1
    Remove-Item -LiteralPath $pySplit -Force -ErrorAction SilentlyContinue
    if ($LASTEXITCODE -ne 0) { throw "Remote split failed: $out" }

    $partsLine = ($out | Select-String "PARTS=(\d+)").Matches.Groups[1].Value
    $parts = [int]$partsLine
    $wslDst = To-WslPath $LocalPath
    if ($parts -eq 0) {
        wsl -d Ubuntu -- $ColabBin download $RemotePath $wslDst -s $Session
        if ($LASTEXITCODE -ne 0) { exit 1 }
    } else {
        $fs = [System.IO.File]::Create($LocalPath)
        try {
            for ($i = 0; $i -lt $parts; $i++) {
                $localPart = "$LocalPath.part$i"
                $wslPart = To-WslPath $localPart
                wsl -d Ubuntu -- $ColabBin download "$RemotePath.part$i" $wslPart -s $Session
                if ($LASTEXITCODE -ne 0) { exit 1 }
                $bytes = [System.IO.File]::ReadAllBytes($localPart)
                $fs.Write($bytes, 0, $bytes.Length)
                Remove-Item -LiteralPath $localPart -Force
            }
        } finally {
            $fs.Close()
        }
    }
    Write-Host "[Done] Downloaded to $LocalPath" -ForegroundColor Green
}
