# mineru-cloud-ocr

An agent skill & toolkit for batch-converting scanned STEM textbooks and PDFs (with Chinese typography, LaTeX math formulas, and tables) into clean Markdown (and optional searchable PDFs) using **MinerU 4.x** on **Kaggle Dual T4** or **Google Colab GPUs** — with **zero local model downloads**.

## Features

- **Zero Local GPU/Weights**: All model downloads and inference run exclusively on Kaggle or Colab.
- **Privacy-First**: Enforces `isPrivate: true` / `is_private: true` on all Kaggle datasets and kernels.
- **Dual-T4 Load Balancing**: Automatically splits PDFs (>100 pages) into chunks and balances them across `CUDA_VISIBLE_DEVICES=0` and `1`.
- **20GB Disk Guard**: Extracts `.md` after every chunk and immediately deletes temporary PDFs and intermediate image caches.
- **Platform Workarounds Built-In**:
  - **Kaggle**: ASCII filename staging + BOM-free `manifest.json` so Kaggle doesn't strip Chinese filenames.
  - **Colab**: 35MB binary chunking for >50MB uploads/downloads + 10s heartbeat streaming to prevent 30s `colab exec` timeouts.
- **Optional Searchable PDF**: Set `GENERATE_SEARCHABLE_PDF=true` to overlay an invisible OCR text layer (`pymupdf` `render_mode=3`) using MinerU's `middle.json`.

## Installation as an Agent Skill

Clone into your cross-runtime skills directory (works with Antigravity, Claude Code, Codex, Gemini CLI):

```bash
git clone https://github.com/OrdoAbChao7/mineru-cloud-ocr.git ~/.agents/skills/mineru-cloud-ocr
```

## Quick Start

### 1. Kaggle Dual T4
1. Ensure `kaggle` CLI is installed and authenticated (`~/.kaggle/kaggle.json` or `~/.kaggle/access_token`).
2. Create a `config.json` (see `scripts/config.example.json`).
3. Run:
   ```powershell
   .\scripts\kaggle_pipeline.ps1 upload -ConfigPath .\config.json -Mode test
   .\scripts\kaggle_pipeline.ps1 run -ConfigPath .\config.json
   .\scripts\kaggle_pipeline.ps1 status -ConfigPath .\config.json
   .\scripts\kaggle_pipeline.ps1 pull -ConfigPath .\config.json
   ```

### 2. Google Colab
1. Provision a GPU session via `colab` CLI (`T4`, `L4`, or `A100`).
2. Upload large PDFs safely with `scripts/colab_chunked_sync.ps1`.
3. Execute `scripts/colab_ocr.py` with `colab exec --timeout 3600`.
4. Download `/content/all_textbooks_md.zip` and stop the session (`colab stop -s <name>`).

## License

MIT
