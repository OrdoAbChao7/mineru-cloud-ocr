import json
import math
import os
import re
import shutil
import subprocess
import time
import zipfile
from pathlib import Path
import pymupdf as fitz

INPUT_ROOT = Path("/content/input")
WORK_ROOT = Path("/content/work")
TMP_PDF_DIR = WORK_ROOT / "tmp_pdfs"
MINERU_TMP_DIR = WORK_ROOT / "mineru_tmp"
STAGED_DIR = WORK_ROOT / "staged_chunks"
FINAL_MD_DIR = Path("/content/final_md")
FINAL_PDF_DIR = Path("/content/final_searchable_pdf")
ERROR_LOG_PATH = Path("/content/error.log")
OUTPUT_ZIP_PATH = Path("/content/all_textbooks_md.zip")

CHUNK_PAGES = 100
MINERU_TIER = os.environ.get("MINERU_TIER", "basic")
GENERATE_SEARCHABLE_PDF = os.environ.get("GENERATE_SEARCHABLE_PDF", "false").lower() == "true"


def log(msg: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def append_error(context: str, err: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(ERROR_LOG_PATH, "a", encoding="utf-8") as f:
        f.write(f"[{ts}] [{context}]\n{err}\n{'-' * 60}\n")


def sanitize_filename(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*]', "_", name).strip()


def load_manifest() -> dict[str, str]:
    mf = INPUT_ROOT / "manifest.json"
    if mf.exists():
        try:
            data = json.loads(mf.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items()}
        except Exception as exc:
            log(f"Warning: failed to read manifest.json: {exc}")
    return {}


def create_searchable_pdf(chunk_pdf_path: Path, mineru_out_dir: Path, dest_pdf_path: Path) -> None:
    middle_files = list(mineru_out_dir.rglob("*middle*.json"))
    doc = fitz.open(str(chunk_pdf_path))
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
                        text = "".join(span.get("content", "") for span in line.get("spans", [])).strip()
                        if bbox and text and len(bbox) == 4:
                            x0, y0, x1, y1 = bbox
                            fontsize = max(6, min(24, (y1 - y0) * 0.8))
                            page.insert_text(
                                (x0, max(y0 + fontsize, y1 - 2)),
                                text,
                                fontsize=fontsize,
                                render_mode=3,
                            )
        except Exception:
            pass
    dest_pdf_path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(dest_pdf_path), garbage=4, deflate=True)
    doc.close()


def process_pdf(pdf_path: Path, title: str) -> dict:
    t0 = time.time()
    stem = sanitize_filename(title)
    doc = fitz.open(str(pdf_path))
    total_pages = len(doc)

    if total_pages == 0:
        doc.close()
        return {"book": stem, "pages": 0, "elapsed": 0.0, "chars": 0, "status": "EMPTY"}

    num_chunks = max(1, math.ceil(total_pages / CHUNK_PAGES))
    pages_per_chunk = math.ceil(total_pages / num_chunks)

    book_staged_dir = STAGED_DIR / stem
    book_staged_dir.mkdir(parents=True, exist_ok=True)
    TMP_PDF_DIR.mkdir(parents=True, exist_ok=True)

    any_fail = False
    for c_idx in range(num_chunks):
        start_p = c_idx * pages_per_chunk
        end_p = min((c_idx + 1) * pages_per_chunk - 1, total_pages - 1)
        if start_p > end_p:
            continue

        chunk_pdf = TMP_PDF_DIR / f"{stem}_part_{c_idx:03d}.pdf"
        chunk_out = MINERU_TMP_DIR / f"{stem}_part_{c_idx:03d}"
        chunk_out.mkdir(parents=True, exist_ok=True)

        if num_chunks == 1:
            shutil.copy2(pdf_path, chunk_pdf)
        else:
            sub = fitz.open()
            sub.insert_pdf(doc, from_page=start_p, to_page=end_p)
            sub.save(str(chunk_pdf))
            sub.close()

        c_t0 = time.time()
        try:
            out_fmt = "zip" if GENERATE_SEARCHABLE_PDF else "markdown"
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
                out_fmt,
                "--ocr-mode",
                "ocr",
            ]
            log(f"Running: {stem} part {c_idx + 1}/{num_chunks} (pages {start_p + 1}-{end_p + 1})")
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            tail_lines: list[str] = []
            last_beat = time.time()
            assert proc.stdout is not None
            for line in proc.stdout:
                line_s = line.rstrip("\r\n")
                if line_s:
                    tail_lines.append(line_s)
                    if len(tail_lines) > 40:
                        tail_lines.pop(0)
                if time.time() - last_beat >= 10:
                    log(f"  [heartbeat] {stem} part {c_idx + 1}/{num_chunks}: {line_s[:100]}")
                    last_beat = time.time()
            ret = proc.wait()
            if ret != 0:
                raise RuntimeError(
                    f"mineru-kit exited {ret}\nOUTPUT:\n" + "\n".join(tail_lines)
                )

            if GENERATE_SEARCHABLE_PDF and out_target.exists():
                with zipfile.ZipFile(out_target, "r") as zf:
                    zf.extractall(chunk_out)

            md_files = sorted(chunk_out.rglob("*.md"))
            if not md_files:
                raise FileNotFoundError(f"No .md file produced in {chunk_out}")

            main_md = max(md_files, key=lambda p: p.stat().st_size)
            md_text = main_md.read_text(encoding="utf-8", errors="replace")
            (book_staged_dir / f"part_{c_idx:03d}.md").write_text(md_text, encoding="utf-8")

            if GENERATE_SEARCHABLE_PDF:
                create_searchable_pdf(chunk_pdf, chunk_out, book_staged_dir / f"part_{c_idx:03d}.pdf")

            log(f"Finished part {c_idx + 1}/{num_chunks} in {time.time() - c_t0:.1f}s ({len(md_text)} chars)")
        except Exception as exc:
            any_fail = True
            append_error(f"{stem} part {c_idx + 1}", str(exc))
            log(f"ERROR on {stem} part {c_idx + 1}: {str(exc)[:300]}")
        finally:
            chunk_pdf.unlink(missing_ok=True)
            shutil.rmtree(chunk_out, ignore_errors=True)

    doc.close()

    part_mds = sorted(book_staged_dir.glob("part_*.md"))
    if not part_mds:
        shutil.rmtree(book_staged_dir, ignore_errors=True)
        return {
            "book": stem,
            "pages": total_pages,
            "elapsed": time.time() - t0,
            "chars": 0,
            "status": "FAILED",
        }

    merged_text = "\n\n<!-- page-chunk-boundary -->\n\n".join(
        p.read_text(encoding="utf-8", errors="replace").strip() for p in part_mds
    ) + "\n"
    FINAL_MD_DIR.mkdir(parents=True, exist_ok=True)
    (FINAL_MD_DIR / f"{stem}.md").write_text(merged_text, encoding="utf-8")

    if GENERATE_SEARCHABLE_PDF:
        part_pdfs = sorted(book_staged_dir.glob("part_*.pdf"))
        if part_pdfs:
            FINAL_PDF_DIR.mkdir(parents=True, exist_ok=True)
            merged_pdf = fitz.open()
            for pp in part_pdfs:
                sub = fitz.open(str(pp))
                merged_pdf.insert_pdf(sub)
                sub.close()
            merged_pdf.save(str(FINAL_PDF_DIR / f"{stem}_searchable.pdf"), garbage=4, deflate=True)
            merged_pdf.close()

    shutil.rmtree(book_staged_dir, ignore_errors=True)
    return {
        "book": stem,
        "pages": total_pages,
        "elapsed": time.time() - t0,
        "chars": len(merged_text),
        "status": "PARTIAL_OK" if any_fail else "SUCCESS",
    }


def main() -> None:
    t0 = time.time()
    manifest = load_manifest()
    pdfs = sorted(INPUT_ROOT.glob("*.pdf"))
    if not pdfs:
        log(f"No PDFs found in {INPUT_ROOT}")
        return

    log(f"Found {len(pdfs)} PDF(s) to process (tier={MINERU_TIER}).")
    rows = []
    for pdf_path in pdfs:
        title = manifest.get(pdf_path.name, pdf_path.stem)
        stem = sanitize_filename(title)
        existing_md = FINAL_MD_DIR / f"{stem}.md"
        if existing_md.exists() and existing_md.stat().st_size > 0:
            log(f"Skipping already completed: {stem}")
            rows.append({
                "book": stem,
                "pages": 0,
                "elapsed": 0.0,
                "chars": existing_md.stat().st_size,
                "status": "SKIPPED_OK",
            })
            continue
        try:
            row = process_pdf(pdf_path, title)
        except Exception as exc:
            append_error(title, str(exc))
            row = {"book": stem, "pages": 0, "elapsed": 0.0, "chars": 0, "status": "FAILED"}
        rows.append(row)

    shutil.rmtree(WORK_ROOT, ignore_errors=True)

    with zipfile.ZipFile(OUTPUT_ZIP_PATH, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        if FINAL_MD_DIR.exists():
            for md_file in sorted(FINAL_MD_DIR.glob("*.md")):
                zf.write(md_file, arcname=f"markdown/{md_file.name}")
        if GENERATE_SEARCHABLE_PDF and FINAL_PDF_DIR.exists():
            for pdf_file in sorted(FINAL_PDF_DIR.glob("*.pdf")):
                zf.write(pdf_file, arcname=f"searchable_pdf/{pdf_file.name}")
        if ERROR_LOG_PATH.exists():
            zf.write(ERROR_LOG_PATH, arcname="error.log")

    log("=" * 80)
    log("COLAB MINERU OCR SUMMARY REPORT")
    log("=" * 80)
    for r in rows:
        log(f"{r['status']:10s} | {r['pages']:4d}p | {r['elapsed']:7.1f}s | {r['chars']:8d} chars | {r['book']}")
    log("=" * 80)
    if OUTPUT_ZIP_PATH.exists():
        log(f"Packaged: {OUTPUT_ZIP_PATH} ({OUTPUT_ZIP_PATH.stat().st_size / (1024 * 1024):.2f} MB)")
    log(f"Total elapsed: {time.time() - t0:.1f}s")


if __name__ == "__main__":
    main()
