---
name: mineru-cloud-ocr
description: Use when batch-converting scanned STEM or Chinese PDFs with math formulas and tables to Markdown or searchable PDFs on Kaggle T4 x2 or Google Colab GPUs without downloading OCR models locally.
---

# MinerU Cloud OCR Pipeline

Batch-convert scanned PDFs (Chinese/English text, LaTeX math formulas, tables) to Markdown (and optional searchable PDFs) using **MinerU 4.x** on **Kaggle Dual T4** or **Google Colab GPUs** with zero local model downloads.

## Hard Rules

1. **Zero local weights**: Never download or run OCR models locally; local scripts only stage, upload, trigger, and pull.
2. **Strict privacy**: All Kaggle datasets (`isPrivate: true`) and kernels (`is_private: true`) MUST be private. Never commit PDFs, `.md` outputs, or API tokens.
3. **Always stop Colab VMs** (`colab stop -s <name>`) immediately after pulling outputs.

## MinerU 4.x CLI & Tier Selection

MinerU 4.x deprecated `magic-pdf` and `mineru -p`. Use the stateless `mineru-kit parse` CLI:

```bash
mineru-kit parse <input.pdf> -o <output.md> --tier <tier> --format markdown --ocr-mode ocr
```

| Tier | Speed (L4/A100) | Formula Output | When to Use |
| :--- | :--- | :--- | :--- |
| `flash` | ~5.5s/page | Embeds Base64 images (no LaTeX) | Avoid for math/NotebookLM |
| `basic` | **~1.7–4.8s/page** | Full LaTeX formulas + Markdown tables | **Default for bulk textbooks** |
| `standard` | ~35–110s/page | Highest precision (even CJK inside LaTeX) | Short notes or final polish |

## Platform Pitfalls & Built-in Fixes

1. **Kaggle strips non-ASCII filenames**: Uploading `物理光学.pdf` directly turns it into `.pdf`.
   - **Fix**: Stage files with ASCII names (`01_book.pdf`) + UTF-8 (no BOM) `manifest.json` mapping ASCII → original title; restore titles on merge.
2. **Kaggle `/kaggle/working` 20GB disk cap**: Intermediate page images fill disk across multi-book runs.
   - **Fix**: Split PDFs >100 pages into chunks, balance across `CUDA_VISIBLE_DEVICES=0` and `1`, extract `.md` per chunk, and immediately `unlink`/`rmtree` chunk PDFs and MinerU temp dirs.
3. **Kaggle P100 retired (Sep 2026)**: Use `"machine_shape": "NvidiaTeslaT4"` and pass `--accelerator NvidiaTeslaT4` on `kaggle kernels push`. Accounts without phone verification silently fall back to CPU (`nvidia-smi` missing).
4. **Colab 50MB API proxy limit**: `colab upload` / `download` returns `500` above ~50MB.
   - **Fix**: Use `scripts/colab_chunked_sync.ps1` to split into 35MB binary `.partN` chunks and reassemble on the VM.
5. **Colab 30s idle-output timeout**: `colab exec` disconnects if a subprocess buffers stdout for >30s.
   - **Fix**: Wrap `mineru-kit parse` with `subprocess.Popen` printing a 10s heartbeat, and pass `--timeout 3600` to `colab exec`.
6. **PowerShell `[...]` wildcard bug**: `Test-Path` / `Copy-Item` treats `[et al]` in filenames as glob patterns; always use `-LiteralPath`.

## Workflow

### Option A: Kaggle Dual T4 (Free, 30h/week)
1. Copy `scripts/kaggle_dual_t4_ocr.py` and `scripts/kaggle_pipeline.ps1` into a working folder.
2. Create `config.json` with your `kaggle_username`, `dataset_slug`, `kernel_slug`, `source_pdf_dir`, and `target_pdfs`.
3. Run:
   ```powershell
   .\kaggle_pipeline.ps1 upload -Mode test   # Stage 1 small PDF first
   .\kaggle_pipeline.ps1 run
   .\kaggle_pipeline.ps1 status
   .\kaggle_pipeline.ps1 pull
   ```
4. After verifying test output, run `.\kaggle_pipeline.ps1 upload -Mode full` and `.\kaggle_pipeline.ps1 run`.

### Option B: Google Colab GPU (No Queue / Fast A100 or L4)
1. Provision VM: `wsl -d Ubuntu -- ~/.local/bin/colab2 new -s mineru-ocr --gpu L4` (or `A100`).
2. Install MinerU on VM: `pip install -q -U "mineru[core]" pymupdf`.
3. Upload PDFs (auto-chunked >35MB):
   ```powershell
   .\scripts\colab_chunked_sync.ps1 -Action upload -Session mineru-ocr -LocalPath ".\book.pdf" -RemotePath "/content/input/01_book.pdf"
   ```
4. Execute `scripts/colab_ocr.py` with `--timeout 3600`, download `/content/all_textbooks_md.zip` (chunked if >35MB), and stop VM: `colab2 stop -s mineru-ocr`.
