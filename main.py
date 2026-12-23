"""FastAPI backend for Bulk PDF Compressor."""

from __future__ import annotations

import asyncio
import json
import os
import posixpath
import shutil
import tempfile
import threading
import time
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from compressor import CompressionResult, compress_pdf, fast_compress_pdf_bytes

MAX_FILES_PER_BATCH = int(os.getenv("MAX_FILES_PER_BATCH", "10"))
MAX_FILE_SIZE_MB = int(os.getenv("MAX_FILE_SIZE_MB", "50"))
MAX_FILE_SIZE_BYTES = MAX_FILE_SIZE_MB * 1024 * 1024
MAX_WORKERS = int(os.getenv("MAX_WORKERS", "4"))
JOB_TTL_SECONDS = int(os.getenv("JOB_TTL_SECONDS", "900"))  # 15 minutes

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
JOBS_ROOT = Path(tempfile.gettempdir()) / "bulk_pdf_compressor_jobs"
JOBS_ROOT.mkdir(parents=True, exist_ok=True)


def sanitize_relative_path(raw_path: str, fallback_name: str) -> str:
    """Normalize a client-supplied relative path and prevent path traversal."""
    cleaned = (raw_path or fallback_name or "document.pdf").replace("\\", "/").strip()
    parts = [p for p in cleaned.split("/") if p not in ("", ".", "..")]
    if not parts:
        parts = ["document.pdf"]
    normalized = posixpath.join(*parts)
    if not normalized.lower().endswith(".pdf"):
        normalized = f"{normalized}.pdf"
    return normalized


def format_bytes(num_bytes: int) -> str:
    """Format byte counts into human-readable KB/MB strings."""
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.2f} MB"


@dataclass
class FileEntry:
    file_id: str
    relative_path: str
    input_path: Path
    original_size: int
    status: str = "Waiting"  # Waiting | Compressing | Done | Target not reached | Failed | Cancelled
    compressed_size: Optional[int] = None
    output_path: Optional[Path] = None
    error: Optional[str] = None
    used_original: bool = False

    def to_dict(self) -> dict[str, Any]:
        saved_pct = 0.0
        if self.compressed_size is not None and self.original_size > 0:
            saved_pct = round(
                max(0.0, (self.original_size - self.compressed_size) / self.original_size * 100),
                1,
            )
        return {
            "file_id": self.file_id,
            "name": self.relative_path,
            "original_size": self.original_size,
            "compressed_size": self.compressed_size,
            "saved_pct": saved_pct,
            "status": self.status,
            "error": self.error,
            "used_original": self.used_original,
        }


@dataclass
class JobState:
    job_id: str
    job_dir: Path
    created_at: float = field(default_factory=time.time)
    status: str = "uploading"  # uploading | running | completed | cancelled | failed
    files: list[FileEntry] = field(default_factory=list)
    used_zip_paths: set[str] = field(default_factory=set)
    zip_path: Optional[Path] = None
    target_kb: int = 55
    quality_mode: str = "balanced"
    include_failed_originals: bool = True
    cancel_event: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)
    subscribers: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = field(default_factory=list)

    def deduplicate_path(self, rel_path: str) -> str:
        """Ensure every file in the ZIP has a unique archive path."""
        if rel_path not in self.used_zip_paths:
            self.used_zip_paths.add(rel_path)
            return rel_path
        stem, ext = posixpath.splitext(rel_path)
        counter = 2
        while True:
            candidate = f"{stem}_{counter}{ext}"
            if candidate not in self.used_zip_paths:
                self.used_zip_paths.add(candidate)
                return candidate
            counter += 1

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            total = len(self.files)
            completed = sum(
                1
                for f in self.files
                if f.status in ("Done", "Target not reached", "Failed", "Cancelled")
            )
            total_original = sum(f.original_size for f in self.files)
            total_compressed = sum(
                f.compressed_size if f.compressed_size is not None else f.original_size
                for f in self.files
            )
            return {
                "job_id": self.job_id,
                "status": self.status,
                "total": total,
                "completed": completed,
                "total_original": total_original,
                "total_compressed": total_compressed,
                "zip_ready": self.zip_path is not None and self.zip_path.exists(),
                "files": [f.to_dict() for f in self.files],
            }

    def publish(self, event_type: str, payload: dict[str, Any]) -> None:
        message = {"type": event_type, "data": payload}
        with self.lock:
            subs = list(self.subscribers)
        for loop, queue in subs:
            if not loop.is_closed():
                loop.call_soon_threadsafe(queue.put_nowait, message)


JOBS: dict[str, JobState] = {}
JOBS_LOCK = threading.Lock()


def delete_job_resources(job_id: str) -> None:
    """Remove a job from memory and delete its temporary directory."""
    with JOBS_LOCK:
        job = JOBS.pop(job_id, None)
    if job is not None:
        job.cancel_event.set()
        shutil.rmtree(job.job_dir, ignore_errors=True)
    else:
        candidate = JOBS_ROOT / job_id
        if candidate.exists():
            shutil.rmtree(candidate, ignore_errors=True)


def _cleanup_expired_jobs_loop() -> None:
    """Background daemon that purges jobs older than JOB_TTL_SECONDS."""
    while True:
        time.sleep(60)
        now = time.time()
        with JOBS_LOCK:
            expired = [
                jid
                for jid, job in JOBS.items()
                if now - job.created_at > JOB_TTL_SECONDS
            ]
        for jid in expired:
            delete_job_resources(jid)


threading.Thread(target=_cleanup_expired_jobs_loop, daemon=True).start()


class CompressRequest(BaseModel):
    target_kb: int = Field(default=65, ge=5, le=10240)
    quality_mode: str = Field(default="best")
    include_failed_originals: bool = Field(default=True)


app = FastAPI(title="Techbro Bulk PDF Compressor")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=[
        "X-Original-Size",
        "X-Compressed-Size",
        "X-Compress-Status",
        "X-Saved-Pct",
        "X-Strategy-Used",
        "Content-Disposition",
    ],
)
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/", response_class=HTMLResponse)
async def index() -> FileResponse:
    index_file = STATIC_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="Frontend not found.")
    return FileResponse(index_file)


@app.get("/api/config")
async def get_config() -> dict[str, Any]:
    return {
        "max_files_per_batch": MAX_FILES_PER_BATCH,
        "max_file_size_mb": MAX_FILE_SIZE_MB,
        "default_target_kb": 65,
        "max_workers": MAX_WORKERS,
        "ttl_minutes": max(1, JOB_TTL_SECONDS // 60),
    }


@app.post("/api/jobs")
async def create_job() -> dict[str, Any]:
    job_id = uuid.uuid4().hex
    job_dir = JOBS_ROOT / job_id
    (job_dir / "input").mkdir(parents=True, exist_ok=True)
    (job_dir / "work").mkdir(parents=True, exist_ok=True)
    job = JobState(job_id=job_id, job_dir=job_dir)
    with JOBS_LOCK:
        JOBS[job_id] = job
    return {
        "job_id": job_id,
        "max_files_per_batch": MAX_FILES_PER_BATCH,
        "max_file_size_mb": MAX_FILE_SIZE_MB,
    }


@app.post("/api/jobs/{job_id}/upload")
async def upload_batch(
    job_id: str,
    files: list[UploadFile] = File(...),
    relative_paths: Optional[list[str]] = Form(default=None),
) -> dict[str, Any]:
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found.")

    with job.lock:
        if job.status != "uploading":
            raise HTTPException(status_code=400, detail="Job is no longer accepting uploads.")
        existing_count = len(job.files)

    if existing_count + len(files) > MAX_FILES_PER_BATCH:
        raise HTTPException(
            status_code=400,
            detail=f"Batch exceeds maximum of {MAX_FILES_PER_BATCH} files.",
        )

    added: list[dict[str, Any]] = []
    for idx, upload in enumerate(files):
        raw_rel = (
            relative_paths[idx]
            if relative_paths and idx < len(relative_paths)
            else (upload.filename or f"file_{idx}.pdf")
        )
        if not raw_rel.lower().endswith(".pdf"):
            await upload.close()
            continue

        content = await upload.read()
        await upload.close()

        size = len(content)
        if size > MAX_FILE_SIZE_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"'{raw_rel}' exceeds the {MAX_FILE_SIZE_MB} MB per-file limit.",
            )

        file_id = uuid.uuid4().hex[:12]
        input_path = job.job_dir / "input" / f"{file_id}.pdf"
        input_path.write_bytes(content)

        with job.lock:
            rel_path = job.deduplicate_path(sanitize_relative_path(raw_rel, upload.filename or "file.pdf"))
            entry = FileEntry(
                file_id=file_id,
                relative_path=rel_path,
                input_path=input_path,
                original_size=size,
            )
            job.files.append(entry)
            added.append(entry.to_dict())

    return {"added": len(added), "total_files": len(job.files), "files": added}


def _build_zip_archive(job: JobState) -> Path:
    """Create compressed-pdfs.zip with preserved folder structure and report.txt."""
    zip_path = job.job_dir / "compressed-pdfs.zip"
    report_lines = [
        "Techbro Bulk PDF Compressor - Compression Report",
        f"Target size: {job.target_kb} KB | Quality mode: {job.quality_mode}",
        "=" * 78,
        f"{'File':<40} {'Before':>10} {'After':>10} {'Saved':>8}  Status",
        "-" * 78,
    ]

    total_before = 0
    total_after = 0

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for entry in job.files:
            total_before += entry.original_size
            after_size = entry.compressed_size if entry.compressed_size is not None else entry.original_size
            total_after += after_size

            saved_pct = (
                max(0.0, (entry.original_size - after_size) / entry.original_size * 100)
                if entry.original_size > 0
                else 0.0
            )
            report_lines.append(
                f"{entry.relative_path:<40} "
                f"{format_bytes(entry.original_size):>10} "
                f"{format_bytes(after_size):>10} "
                f"{saved_pct:>7.1f}%  {entry.status}"
                + (f" ({entry.error})" if entry.error else "")
            )

            source_for_zip: Optional[Path] = None
            if entry.status in ("Done", "Target not reached") and entry.output_path and entry.output_path.exists():
                source_for_zip = entry.output_path
            elif entry.status == "Failed" and job.include_failed_originals and entry.input_path.exists():
                source_for_zip = entry.input_path

            if source_for_zip is not None:
                zf.write(source_for_zip, arcname=entry.relative_path)

        total_saved = max(0, total_before - total_after)
        total_pct = (total_saved / total_before * 100) if total_before > 0 else 0.0
        report_lines.extend(
            [
                "-" * 78,
                f"Total original size:   {format_bytes(total_before)}",
                f"Total compressed size: {format_bytes(total_after)}",
                f"Total saved:           {format_bytes(total_saved)} ({total_pct:.1f}%)",
            ]
        )
        zf.writestr("report.txt", "\n".join(report_lines) + "\n")

    return zip_path


def _run_compression_job(job: JobState) -> None:
    """Execute compression across a worker pool and build the final ZIP."""
    def process_one(entry: FileEntry) -> None:
        if job.cancel_event.is_set():
            with job.lock:
                entry.status = "Cancelled"
                entry.compressed_size = entry.original_size
            job.publish("file_update", entry.to_dict())
            return

        with job.lock:
            entry.status = "Compressing"
        job.publish("file_update", entry.to_dict())

        work_dir = job.job_dir / "work" / entry.file_id
        result: CompressionResult = compress_pdf(
            input_path=entry.input_path,
            work_dir=work_dir,
            target_kb=job.target_kb,
            quality_mode=job.quality_mode,
            cancel_event=job.cancel_event,
        )

        with job.lock:
            entry.status = result.status
            entry.compressed_size = result.compressed_size
            entry.output_path = result.output_path
            entry.used_original = result.used_original
            entry.error = result.error

        job.publish("file_update", entry.to_dict())

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = [executor.submit(process_one, entry) for entry in job.files]
        for fut in futures:
            fut.result()

    if job.cancel_event.is_set():
        with job.lock:
            job.status = "cancelled"
        job.publish("job_cancelled", job.snapshot())
        return

    zip_path = _build_zip_archive(job)
    with job.lock:
        job.zip_path = zip_path
        job.status = "completed"
    job.publish("job_complete", job.snapshot())


@app.post("/api/jobs/{job_id}/compress")
async def start_compression(job_id: str, body: CompressRequest) -> dict[str, Any]:
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found.")

    with job.lock:
        if not job.files:
            raise HTTPException(status_code=400, detail="No PDF files uploaded for this job.")
        if job.status != "uploading":
            raise HTTPException(status_code=400, detail=f"Job already in state '{job.status}'.")
        job.target_kb = body.target_kb
        job.quality_mode = body.quality_mode
        job.include_failed_originals = body.include_failed_originals
        job.status = "running"

    threading.Thread(target=_run_compression_job, args=(job,), daemon=True).start()
    return {"job_id": job_id, "status": "running", "total": len(job.files)}


@app.get("/api/jobs/{job_id}/events")
async def stream_events(job_id: str) -> StreamingResponse:
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found.")

    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()

    with job.lock:
        job.subscribers.append((loop, queue))

    async def event_generator():
        try:
            initial = job.snapshot()
            yield f"event: snapshot\ndata: {json.dumps(initial)}\n\n"
            if initial["status"] in ("completed", "cancelled", "failed"):
                return

            while True:
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"event: {msg['type']}\ndata: {json.dumps(msg['data'])}\n\n"
                    if msg["type"] in ("job_complete", "job_cancelled"):
                        break
                except asyncio.TimeoutError:
                    yield ": heartbeat\n\n"
        finally:
            with job.lock:
                job.subscribers = [
                    (l, q) for (l, q) in job.subscribers if q is not queue
                ]

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/api/jobs/{job_id}/status")
async def get_status(job_id: str) -> dict[str, Any]:
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found.")
    return job.snapshot()


@app.post("/api/jobs/{job_id}/cancel")
async def cancel_job(job_id: str) -> dict[str, Any]:
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found.")
    job.cancel_event.set()
    with job.lock:
        if job.status == "uploading":
            job.status = "cancelled"
    return {"job_id": job_id, "status": "cancelling"}


@app.get("/api/jobs/{job_id}/download")
async def download_zip(
    job_id: str,
    background_tasks: BackgroundTasks,
    inline: bool = False,
) -> FileResponse:
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found or already cleaned up.")

    if job.zip_path is None or not job.zip_path.exists():
        raise HTTPException(status_code=400, detail="ZIP archive is not ready yet.")

    # Schedule cleanup shortly after download so multi-connection downloaders don't 404.
    threading.Timer(30.0, delete_job_resources, args=(job_id,)).start()
    if inline:
        return FileResponse(
            path=job.zip_path,
            media_type="application/octet-stream",
        )
    return FileResponse(
        path=job.zip_path,
        media_type="application/zip",
        filename="compressed-pdfs.zip",
    )


@app.post("/api/jobs/{job_id}/cleanup")
async def cleanup_job(job_id: str) -> dict[str, str]:
    delete_job_resources(job_id)
    return {"status": "cleaned"}


# ============================================================================
# EXTRA DIRECT API FOR AUTO / MANUAL BROWSER PANEL (https://pdfgenpro.xyz/)
# ============================================================================
PANEL_DEFAULT_TARGET_KB = int(os.getenv("PANEL_DEFAULT_TARGET_KB", "65"))
PANEL_DEFAULT_MIN_KB = int(os.getenv("PANEL_DEFAULT_MIN_KB", "55"))
PANEL_SKIP_MAX_KB = int(os.getenv("PANEL_SKIP_MAX_KB", "80"))
PANEL_MAX_WORKERS = int(os.getenv("PANEL_MAX_WORKERS", str(max(4, (os.cpu_count() or 2) * 2))))
PANEL_EXECUTOR = ThreadPoolExecutor(max_workers=PANEL_MAX_WORKERS, thread_name_prefix="panel_comp")
PANEL_SEMAPHORE = asyncio.Semaphore(PANEL_MAX_WORKERS * 2)


@app.get("/api/panel-health")
async def panel_health() -> dict[str, Any]:
    """Lightweight health check for Auto/Manual Panel integration."""
    return {
        "ok": True,
        "service": "Techbro Bulk PDF Compressor",
        "mode": "fast-image-only",
        "default_target_kb": PANEL_DEFAULT_TARGET_KB,
        "skip_max_kb": PANEL_SKIP_MAX_KB,
        "max_workers": PANEL_MAX_WORKERS,
        "max_file_size_mb": MAX_FILE_SIZE_MB,
    }


@app.post("/api/panel-compress")
async def panel_compress_single(
    file: UploadFile = File(...),
    target_kb: int = Form(default=PANEL_DEFAULT_TARGET_KB),
    skip_max_kb: int = Form(default=PANEL_SKIP_MAX_KB),
    quality_mode: str = Form(default="fast"),
) -> Response:
    """
    High-concurrency, ultra-fast single-PDF compression endpoint for browser panels.

    - If the uploaded PDF is already <= `skip_max_kb` KB (default 80 KB),
      returns immediately with X-Compress-Status: already_compressed.
    - Compresses ONLY embedded images in memory (pikepdf + Pillow, ~30-120ms)
      targeting 55-65 KB, with a short Ghostscript fallback only if needed.
    - Bounded thread pool + semaphore prevents CPU/RAM overload when many users
      compress simultaneously.
    """
    raw_name = file.filename or "document.pdf"
    if not raw_name.lower().endswith(".pdf"):
        await file.close()
        raise HTTPException(status_code=400, detail="Only PDF files are supported.")

    content = await file.read()
    await file.close()

    original_size = len(content)
    if original_size == 0:
        raise HTTPException(status_code=400, detail="Uploaded PDF is empty.")
    if original_size > MAX_FILE_SIZE_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"File exceeds the {MAX_FILE_SIZE_MB} MB per-file limit.",
        )

    safe_target_kb = max(5, min(10240, int(target_kb)))
    safe_skip_kb = max(0, min(10240, int(skip_max_kb)))
    safe_filename = posixpath.basename(sanitize_relative_path(raw_name, "document.pdf"))

    # Fast-path: already within 55-80 KB (<= skip_max_kb) -> skip re-compression
    if safe_skip_kb > 0 and original_size <= safe_skip_kb * 1024:
        return Response(
            content=content,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f'attachment; filename="{safe_filename}"',
                "X-Original-Size": str(original_size),
                "X-Compressed-Size": str(original_size),
                "X-Compress-Status": "already_compressed",
                "X-Saved-Pct": "0.0",
                "X-Strategy-Used": "already-in-range",
            },
        )

    loop = asyncio.get_running_loop()
    async with PANEL_SEMAPHORE:
        try:
            out_bytes, compress_status, strategy_used = await loop.run_in_executor(
                PANEL_EXECUTOR,
                fast_compress_pdf_bytes,
                content,
                safe_target_kb,
                PANEL_DEFAULT_MIN_KB,
                safe_skip_kb,
                JOBS_ROOT,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Compression failed: {exc}") from exc

    compressed_size = len(out_bytes)
    saved_pct = (
        round(max(0.0, (original_size - compressed_size) / original_size * 100), 1)
        if original_size > 0
        else 0.0
    )

    return Response(
        content=out_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{safe_filename}"',
            "X-Original-Size": str(original_size),
            "X-Compressed-Size": str(compressed_size),
            "X-Compress-Status": compress_status,
            "X-Saved-Pct": str(saved_pct),
            "X-Strategy-Used": strategy_used,
        },
    )
