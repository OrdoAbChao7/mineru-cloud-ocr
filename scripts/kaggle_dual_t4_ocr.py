import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

# ==============================================================================
# Configuration
# ==============================================================================
INPUT_ROOT = Path("/kaggle/input")
WORK_ROOT = Path("/kaggle/working")
TMP_PDF_DIR = WORK_ROOT / "tmp_pdfs"
MINERU_TMP_DIR = WORK_ROOT / "mineru_tmp"
STAGED_DIR = WORK_ROOT / "staged_chunks"
FINAL_MD_DIR = WORK_ROOT / "final_md"
FINAL_PDF_DIR = WORK_ROOT / "final_searchable_pdf"
ERROR_LOG_PATH = WORK_ROOT / "error.log"
OUTPUT_ZIP_PATH = WORK_ROOT / "all_textbooks_md.zip"

SPLIT_THRESHOLD_PAGES = 100
MINERU_TIER = os.environ.get("MINERU_TIER", "basic")
GENERATE_SEARCHABLE_PDF = os.environ.get("GENERATE_SEARCHABLE_PDF", "false").lower() == "true"


def log(msg: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def append_error(context: str, err: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(ERROR_LOG_PATH, "a", encoding="utf-8") as f:
        f.write(f"[{ts}] [{context}]\n{err}\n{'-' * 60}\n")


def install_dependencies() -> None:
    log("Checking GPU hardware...")
    try:
        subprocess.run(["nvidia-smi"], check=False)
    except FileNotFoundError:
        log("WARNING: nvidia-smi not found (CPU runtime?)")

    log("Installing latest MinerU and PyMuPDF...")
    cmd = [
        sys.executable,
        "-m",
        "pip",
        "install",
        "-q",
        "-U",
        "mineru[core]",
        "pymupdf",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        log("mineru[core] install failed, falling back to mineru + pymupdf...")
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "-q", "-U", "mineru", "pymupdf"],
            check=True,
        )

    ver = subprocess.run(["mineru", "--version"], capture_output=True, text=True)
    log(f"MinerU version output: {ver.stdout.strip() or ver.stderr.strip()}")
    kit_help = subprocess.run(["mineru-kit", "parse", "--help"], capture_output=True, text=True)
    log(f"mineru-kit parse --help:\n{kit_help.stdout.strip() or kit_help.stderr.strip()}")


def warmup_mineru_models() -> None:
    """Download/cache pipeline models once before spawning dual-GPU workers to avoid race conditions."""
    log("Warming up MinerU pipeline models (single-process pre-download)...")
    try:
        import pymupdf as fitz

        dummy_dir = WORK_ROOT / "warmup_tmp"
        dummy_dir.mkdir(parents=True, exist_ok=True)
        dummy_pdf = dummy_dir / "warmup.pdf"
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((72, 72), "Warmup test 1 + 1 = 2")
        doc.save(str(dummy_pdf))
        doc.close()

        out_md = dummy_dir / "warmup.md"
        subprocess.run(
            ["mineru-kit", "parse", str(dummy_pdf), "-o", str(out_md), "--tier", "standard", "--format", "markdown"],
            capture_output=True,
            text=True,
            timeout=600,
        )
        shutil.rmtree(dummy_dir, ignore_errors=True)
        log("MinerU model warmup completed.")
    except Exception as exc:
        log(f"Warmup warning (non-fatal): {exc}")


def load_manifest() -> dict[str, str]:
    manifest: dict[str, str] = {}
    for mf in INPUT_ROOT.rglob("manifest.json"):
        try:
            data = json.loads(mf.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                manifest.update({str(k): str(v) for k, v in data.items()})
        except Exception as exc:
            log(f"Warning: failed to parse {mf}: {exc}")
    return manifest


def discover_pdfs() -> list[Path]:
    pdfs = sorted(INPUT_ROOT.rglob("*.pdf"))
    log(f"Discovered {len(pdfs)} PDF file(s) under {INPUT_ROOT}:")
    for p in pdfs:
        log(f"  - {p} ({p.stat().st_size / (1024 * 1024):.1f} MB)")
    return pdfs


def build_task_chunks(pdfs: list[Path], manifest: dict[str, str]) -> tuple[dict[str, dict], list[dict]]:
    import pymupdf as fitz

    books_meta: dict[str, dict] = {}
    all_chunks: list[dict] = []

    TMP_PDF_DIR.mkdir(parents=True, exist_ok=True)

    single_small_book = len(pdfs) == 1
    for book_idx, pdf_path in enumerate(pdfs):
        book_id = f"book_{book_idx:03d}"
        book_stem = manifest.get(pdf_path.name, pdf_path.stem)
        try:
            doc = fitz.open(str(pdf_path))
            total_pages = len(doc)
        except Exception as exc:
            append_error(book_stem, f"Failed to open PDF {pdf_path}: {exc}")
            books_meta[book_id] = {
                "stem": book_stem,
                "pages": 0,
                "num_chunks": 0,
                "status": "FAILED_OPEN",
            }
            continue

        if total_pages == 0:
            doc.close()
            books_meta[book_id] = {
                "stem": book_stem,
                "pages": 0,
                "num_chunks": 0,
                "status": "EMPTY",
            }
            continue

        if total_pages > SPLIT_THRESHOLD_PAGES:
            num_chunks = math.ceil(total_pages / SPLIT_THRESHOLD_PAGES)
        elif single_small_book and total_pages >= 4:
            # Even for a single small test PDF, split into 2 parts to exercise both T4 GPUs
            num_chunks = 2
        else:
            num_chunks = 1

        books_meta[book_id] = {
            "stem": book_stem,
            "pages": total_pages,
            "num_chunks": num_chunks,
            "status": "PENDING",
        }

        if num_chunks == 1:
            chunk_pdf = TMP_PDF_DIR / f"{book_id}_part_000.pdf"
            shutil.copy2(pdf_path, chunk_pdf)
            all_chunks.append(
                {
                    "book_id": book_id,
                    "book_stem": book_stem,
                    "chunk_idx": 0,
                    "start_page": 0,
                    "end_page": total_pages - 1,
                    "pages": total_pages,
                    "pdf_path": str(chunk_pdf),
                }
            )
            doc.close()
        else:
            pages_per_chunk = math.ceil(total_pages / num_chunks)
            for c_idx in range(num_chunks):
                start_p = c_idx * pages_per_chunk
                end_p = min((c_idx + 1) * pages_per_chunk - 1, total_pages - 1)
                if start_p > end_p:
                    continue
                chunk_pdf = TMP_PDF_DIR / f"{book_id}_part_{c_idx:03d}.pdf"
                sub_doc = fitz.open()
                sub_doc.insert_pdf(doc, from_page=start_p, to_page=end_p)
                sub_doc.save(str(chunk_pdf))
                sub_doc.close()
                all_chunks.append(
                    {
                        "book_id": book_id,
                        "book_stem": book_stem,
                        "chunk_idx": c_idx,
                        "start_page": start_p,
                        "end_page": end_p,
                        "pages": end_p - start_p + 1,
                        "pdf_path": str(chunk_pdf),
                    }
                )
            doc.close()
            books_meta[book_id]["num_chunks"] = sum(
                1 for ch in all_chunks if ch["book_id"] == book_id
            )

    return books_meta, all_chunks


def balance_chunks_dual_gpu(chunks: list[dict], num_gpus: int = 2) -> list[list[dict]]:
    queues: list[list[dict]] = [[] for _ in range(num_gpus)]
    loads = [0] * num_gpus
    for chunk in sorted(chunks, key=lambda x: x["pages"], reverse=True):
        target_gpu = min(range(num_gpus), key=lambda g: loads[g])
        queues[target_gpu].append(chunk)
        loads[target_gpu] += chunk["pages"]
    for g in range(num_gpus):
        log(f"GPU {g} queue: {len(queues[g])} chunk(s), total {loads[g]} page(s)")
    return queues


def _create_searchable_pdf_from_mineru(
    chunk_pdf_path: Path, mineru_out_dir: Path, dest_pdf_path: Path
) -> bool:
    """Overlay invisible OCR text from MinerU middle.json/content_list.json onto the scanned PDF."""
    import fitz

    middle_files = list(mineru_out_dir.rglob("*_middle.json"))
    content_files = list(mineru_out_dir.rglob("*_content_list.json"))

    doc = fitz.open(str(chunk_pdf_path))
    inserted = False

    if middle_files:
        try:
            data = json.loads(middle_files[0].read_text(encoding="utf-8"))
            pdf_info = data.get("pdf_info", [])
            for page_idx, page_data in enumerate(pdf_info):
                if page_idx >= len(doc):
                    break
                page = doc[page_idx]
                for block in page_data.get("preproc_blocks", []) + page_data.get("para_blocks", []):
                    for line in block.get("lines", []):
                        bbox = line.get("bbox")
                        text = "".join(
                            span.get("content", "") for span in line.get("spans", [])
                        ).strip()
                        if bbox and text and len(bbox) == 4:
                            x0, y0, x1, y1 = bbox
                            fontsize = max(6, min(24, (y1 - y0) * 0.8))
                            page.insert_text(
                                (x0, max(y0 + fontsize, y1 - 2)),
                                text,
                                fontsize=fontsize,
                                render_mode=3,  # Invisible searchable text layer
                            )
                            inserted = True
        except Exception:
            inserted = False

    if not inserted and content_files:
        try:
            items = json.loads(content_files[0].read_text(encoding="utf-8"))
            for item in items:
                p_idx = item.get("page_idx", 0)
                text = (item.get("text") or "").strip()
                if text and 0 <= p_idx < len(doc):
                    doc[p_idx].insert_text((10, 20), text, fontsize=8, render_mode=3)
                    inserted = True
        except Exception:
            pass

    dest_pdf_path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(dest_pdf_path), garbage=4, deflate=True)
    doc.close()
    return True


def run_gpu_worker(gpu_id: int, tasks: list[dict]) -> list[dict]:
    env = os.environ.copy()
    env["CUDA_VISIBLE_DEVICES"] = str(gpu_id)
    results = []

    for task in tasks:
        book_id = task["book_id"]
        chunk_idx = task["chunk_idx"]
        chunk_pdf = Path(task["pdf_path"])
        chunk_out = MINERU_TMP_DIR / f"{book_id}_part_{chunk_idx:03d}"
        staged_book_dir = STAGED_DIR / book_id
        staged_book_dir.mkdir(parents=True, exist_ok=True)

        t0 = time.time()
        status = "OK"
        err_msg = ""

        try:
            chunk_out.mkdir(parents=True, exist_ok=True)
            out_format = "zip" if GENERATE_SEARCHABLE_PDF else "markdown"
            out_target = chunk_out / ("result.zip" if GENERATE_SEARCHABLE_PDF else "result.md")
            cmd = [
                "mineru-kit",
                "parse",
                str(chunk_pdf),
                "-o",
                str(out_target),
                "--tier",
                MINERU_TIER,
                "--format",
                out_format,
                "--ocr-mode",
                "ocr",
            ]
            log(f"[GPU {gpu_id}] Start {task['book_stem']} part {chunk_idx} ({task['pages']}p)")
            proc = subprocess.run(cmd, env=env, capture_output=True, text=True)
            if proc.returncode != 0:
                raise RuntimeError(
                    f"mineru-kit exited with {proc.returncode}\nSTDERR:\n{proc.stderr[-2000:]}"
                )

            if GENERATE_SEARCHABLE_PDF and out_target.exists():
                with zipfile.ZipFile(out_target, "r") as zf:
                    zf.extractall(chunk_out)

            md_files = sorted(chunk_out.rglob("*.md"))
            if not md_files:
                raise FileNotFoundError(f"No .md output found in {chunk_out}")

            # Pick the main markdown file (largest if multiple)
            main_md = max(md_files, key=lambda p: p.stat().st_size)
            staged_md = staged_book_dir / f"part_{chunk_idx:03d}.md"
            md_text = main_md.read_text(encoding="utf-8", errors="replace")
            staged_md.write_text(md_text, encoding="utf-8")

            if GENERATE_SEARCHABLE_PDF:
                staged_pdf = staged_book_dir / f"part_{chunk_idx:03d}.pdf"
                _create_searchable_pdf_from_mineru(chunk_pdf, chunk_out, staged_pdf)

        except Exception as exc:
            status = "FAILED"
            err_msg = str(exc)
            append_error(f"{task['book_stem']} part_{chunk_idx:03d} (GPU {gpu_id})", err_msg)
            log(f"[GPU {gpu_id}] ERROR on {task['book_stem']} part {chunk_idx}: {err_msg[:300]}")
        finally:
            # Critical: immediately free temp PDF and MinerU intermediate images/artifacts
            if chunk_pdf.exists():
                chunk_pdf.unlink(missing_ok=True)
            shutil.rmtree(chunk_out, ignore_errors=True)

        elapsed = time.time() - t0
        log(
            f"[GPU {gpu_id}] Done {task['book_stem']} part {chunk_idx} "
            f"[{status}] in {elapsed:.1f}s"
        )
        results.append(
            {
                "book_id": book_id,
                "chunk_idx": chunk_idx,
                "pages": task["pages"],
                "elapsed": elapsed,
                "status": status,
            }
        )

    return results


def sanitize_filename(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*]', "_", name).strip()


def merge_and_package(books_meta: dict[str, dict], chunk_results: list[dict]) -> None:
    import fitz

    FINAL_MD_DIR.mkdir(parents=True, exist_ok=True)
    if GENERATE_SEARCHABLE_PDF:
        FINAL_PDF_DIR.mkdir(parents=True, exist_ok=True)

    summary_rows = []

    for book_id, meta in books_meta.items():
        stem = sanitize_filename(meta["stem"])
        book_chunks = [r for r in chunk_results if r["book_id"] == book_id]
        total_elapsed = sum(r["elapsed"] for r in book_chunks)
        staged_book_dir = STAGED_DIR / book_id

        part_mds = sorted(staged_book_dir.glob("part_*.md")) if staged_book_dir.exists() else []
        if not part_mds:
            summary_rows.append(
                {
                    "book": stem,
                    "pages": meta["pages"],
                    "elapsed": total_elapsed,
                    "chars": 0,
                    "status": meta.get("status", "FAILED"),
                }
            )
            shutil.rmtree(staged_book_dir, ignore_errors=True)
            continue

        merged_parts = []
        for p_md in part_mds:
            merged_parts.append(p_md.read_text(encoding="utf-8", errors="replace").strip())
        merged_text = "\n\n<!-- page-chunk-boundary -->\n\n".join(merged_parts) + "\n"

        out_md_path = FINAL_MD_DIR / f"{stem}.md"
        out_md_path.write_text(merged_text, encoding="utf-8")

        if GENERATE_SEARCHABLE_PDF:
            part_pdfs = sorted(staged_book_dir.glob("part_*.pdf"))
            if part_pdfs:
                merged_pdf = fitz.open()
                for p_pdf in part_pdfs:
                    sub = fitz.open(str(p_pdf))
                    merged_pdf.insert_pdf(sub)
                    sub.close()
                merged_pdf.save(str(FINAL_PDF_DIR / f"{stem}_searchable.pdf"), garbage=4, deflate=True)
                merged_pdf.close()

        shutil.rmtree(staged_book_dir, ignore_errors=True)

        any_fail = any(r["status"] != "OK" for r in book_chunks)
        status = "PARTIAL_OK" if any_fail else "SUCCESS"
        summary_rows.append(
            {
                "book": stem,
                "pages": meta["pages"],
                "elapsed": total_elapsed,
                "chars": len(merged_text),
                "status": status,
            }
        )

    shutil.rmtree(TMP_PDF_DIR, ignore_errors=True)
    shutil.rmtree(MINERU_TMP_DIR, ignore_errors=True)
    shutil.rmtree(STAGED_DIR, ignore_errors=True)

    with zipfile.ZipFile(OUTPUT_ZIP_PATH, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for md_file in sorted(FINAL_MD_DIR.glob("*.md")):
            zf.write(md_file, arcname=f"markdown/{md_file.name}")
        if GENERATE_SEARCHABLE_PDF and FINAL_PDF_DIR.exists():
            for pdf_file in sorted(FINAL_PDF_DIR.glob("*.pdf")):
                zf.write(pdf_file, arcname=f"searchable_pdf/{pdf_file.name}")
        if ERROR_LOG_PATH.exists():
            zf.write(ERROR_LOG_PATH, arcname="error.log")

    log("=" * 80)
    log("OCR PIPELINE SUMMARY REPORT")
    log("=" * 80)
    for row in summary_rows:
        log(
            f"{row['status']:10s} | {row['pages']:4d}p | {row['elapsed']:7.1f}s | "
            f"{row['chars']:8d} chars | {row['book']}"
        )
    log("=" * 80)
    if OUTPUT_ZIP_PATH.exists():
        log(f"Packaged output: {OUTPUT_ZIP_PATH} ({OUTPUT_ZIP_PATH.stat().st_size / (1024 * 1024):.2f} MB)")


def main() -> None:
    t_start = time.time()
    install_dependencies()
    warmup_mineru_models()

    manifest = load_manifest()
    pdfs = discover_pdfs()
    if not pdfs:
        log("No PDF files found in /kaggle/input. Exiting.")
        return

    books_meta, all_chunks = build_task_chunks(pdfs, manifest)
    if not all_chunks:
        log("No valid pages to process. Exiting.")
        return

    import torch

    gpu_count = torch.cuda.device_count() if torch.cuda.is_available() else 1
    log(f"Detected {gpu_count} CUDA device(s).")
    worker_count = min(2, max(1, gpu_count))
    queues = balance_chunks_dual_gpu(all_chunks, num_gpus=worker_count)

    all_results: list[dict] = []
    with ProcessPoolExecutor(max_workers=worker_count) as executor:
        futures = [
            executor.submit(run_gpu_worker, gpu_id, queues[gpu_id])
            for gpu_id in range(worker_count)
            if queues[gpu_id]
        ]
        for fut in as_completed(futures):
            all_results.extend(fut.result())

    merge_and_package(books_meta, all_results)
    log(f"All done in {time.time() - t_start:.1f}s.")


if __name__ == "__main__":
    main()
