"""Ghostscript-based iterative PDF compression engine."""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

try:
    import pikepdf  # type: ignore
except ImportError:  # pragma: no cover - optional dependency
    pikepdf = None

try:
    from PIL import Image  # type: ignore
except ImportError:  # pragma: no cover - optional dependency
    Image = None


@dataclass(frozen=True)
class CompressionStep:
    """Represents a single Ghostscript compression attempt."""

    name: str
    pdf_settings: Optional[str] = None
    dpi: Optional[int] = None
    q_factor: Optional[float] = None
    grayscale: bool = False


@dataclass
class CompressionResult:
    """Outcome of compressing a single PDF."""

    status: str  # "Done" | "Target not reached" | "Failed" | "Cancelled"
    original_size: int
    compressed_size: int
    output_path: Path
    used_original: bool = False
    error: Optional[str] = None
    strategy_used: Optional[str] = None


def find_ghostscript() -> str:
    """Return the Ghostscript executable path or raise RuntimeError."""
    for candidate in ("gs", "gswin64c", "gswin32c"):
        found = shutil.which(candidate)
        if found:
            return found

    if os.name == "nt":
        for base in (
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "gs",
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "gs",
        ):
            if base.exists():
                for exe_name in ("gswin64c.exe", "gswin32c.exe"):
                    matches = sorted(base.glob(f"*/bin/{exe_name}"), reverse=True)
                    if matches:
                        return str(matches[0])

    raise RuntimeError(
        "Ghostscript ('gs') is not installed or not on PATH. "
        "Install Ghostscript to compress PDFs."
    )


def validate_pdf(pdf_path: Path) -> None:
    """Validate that the file is a readable, unencrypted PDF."""
    if not pdf_path.exists() or pdf_path.stat().st_size == 0:
        raise ValueError("File is empty or missing.")

    with pdf_path.open("rb") as f:
        header = f.read(8)
    if not header.startswith(b"%PDF-"):
        raise ValueError("File does not have a valid PDF header.")

    if pikepdf is not None:
        try:
            with pikepdf.open(pdf_path) as pdf:
                if len(pdf.pages) == 0:
                    raise ValueError("PDF contains zero pages.")
        except pikepdf.PasswordError as exc:
            raise ValueError("PDF is encrypted or password-protected.") from exc
        except pikepdf.PdfError as exc:
            raise ValueError(f"PDF appears corrupted: {exc}") from exc


def build_steps(quality_mode: str) -> list[CompressionStep]:
    """
    Build compression steps ordered from highest quality to highest compression.

    Higher-DPI / higher-quality steps are tried before /screen (72 DPI) so the
    output lands as close as possible to (and not above) the target KB without
    unnecessarily degrading PDF quality.
    """
    mode = (quality_mode or "balanced").lower()

    if mode == "best":
        return [
            CompressionStep("preset:/printer", pdf_settings="/printer"),
            CompressionStep("custom:240dpi-q0.15", dpi=240, q_factor=0.15),
            CompressionStep("custom:180dpi-q0.25", dpi=180, q_factor=0.25),
            CompressionStep("preset:/ebook", pdf_settings="/ebook"),
            CompressionStep("custom:150dpi-q0.30", dpi=150, q_factor=0.30),
            CompressionStep("custom:120dpi-q0.35", dpi=120, q_factor=0.35),
            CompressionStep("custom:120dpi-q0.55", dpi=120, q_factor=0.55),
            CompressionStep("custom:96dpi-q0.45", dpi=96, q_factor=0.45),
            CompressionStep("custom:96dpi-q0.70", dpi=96, q_factor=0.70),
            CompressionStep("preset:/screen", pdf_settings="/screen"),
            CompressionStep("custom:72dpi-q0.95", dpi=72, q_factor=0.95),
            CompressionStep("custom:60dpi-q1.15", dpi=60, q_factor=1.15),
            CompressionStep("custom:50dpi-q1.35", dpi=50, q_factor=1.35),
            CompressionStep("gray:50dpi-q1.45", dpi=50, q_factor=1.45, grayscale=True),
        ]

    if mode == "max":
        return [
            CompressionStep("preset:/ebook", pdf_settings="/ebook"),
            CompressionStep("custom:120dpi-q0.55", dpi=120, q_factor=0.55),
            CompressionStep("custom:96dpi-q0.70", dpi=96, q_factor=0.70),
            CompressionStep("preset:/screen", pdf_settings="/screen"),
            CompressionStep("custom:72dpi-q1.05", dpi=72, q_factor=1.05),
            CompressionStep("custom:60dpi-q1.30", dpi=60, q_factor=1.30),
            CompressionStep("custom:50dpi-q1.55", dpi=50, q_factor=1.55),
            CompressionStep("gray:50dpi-q1.65", dpi=50, q_factor=1.65, grayscale=True),
        ]

    # Default: "balanced"
    return [
        CompressionStep("preset:/printer", pdf_settings="/printer"),
        CompressionStep("custom:240dpi-q0.20", dpi=240, q_factor=0.20),
        CompressionStep("custom:180dpi-q0.30", dpi=180, q_factor=0.30),
        CompressionStep("preset:/ebook", pdf_settings="/ebook"),
        CompressionStep("custom:150dpi-q0.35", dpi=150, q_factor=0.35),
        CompressionStep("custom:120dpi-q0.45", dpi=120, q_factor=0.45),
        CompressionStep("custom:120dpi-q0.65", dpi=120, q_factor=0.65),
        CompressionStep("custom:96dpi-q0.55", dpi=96, q_factor=0.55),
        CompressionStep("custom:96dpi-q0.80", dpi=96, q_factor=0.80),
        CompressionStep("preset:/screen", pdf_settings="/screen"),
        CompressionStep("custom:72dpi-q1.05", dpi=72, q_factor=1.05),
        CompressionStep("custom:60dpi-q1.25", dpi=60, q_factor=1.25),
        CompressionStep("custom:50dpi-q1.45", dpi=50, q_factor=1.45),
        CompressionStep("gray:50dpi-q1.55", dpi=50, q_factor=1.55, grayscale=True),
    ]


def _build_gs_command(
    gs_bin: str,
    input_path: Path,
    output_path: Path,
    step: CompressionStep,
) -> list[str]:
    cmd = [
        gs_bin,
        "-sDEVICE=pdfwrite",
        "-dCompatibilityLevel=1.4",
        "-dNOPAUSE",
        "-dQUIET",
        "-dBATCH",
        "-dSAFER",
        "-dDetectDuplicateImages=true",
        "-dCompressFonts=true",
        "-dSubsetFonts=true",
        "-dEmbedAllFonts=true",
    ]

    if step.pdf_settings:
        cmd.append(f"-dPDFSETTINGS={step.pdf_settings}")
    else:
        dpi = step.dpi or 72
        mono_dpi = max(dpi * 2, 150) if dpi >= 96 else dpi
        cmd.extend(
            [
                "-dPDFSETTINGS=/screen",
                "-dDownsampleColorImages=true",
                "-dColorImageDownsampleType=/Bicubic",
                f"-dColorImageResolution={dpi}",
                "-dColorImageDownsampleThreshold=1.0",
                "-dDownsampleGrayImages=true",
                "-dGrayImageDownsampleType=/Bicubic",
                f"-dGrayImageResolution={dpi}",
                "-dGrayImageDownsampleThreshold=1.0",
                "-dDownsampleMonoImages=true",
                "-dMonoImageDownsampleType=/Subsample",
                f"-dMonoImageResolution={mono_dpi}",
                "-dMonoImageDownsampleThreshold=1.0",
                "-dAutoFilterColorImages=false",
                "-dColorImageFilter=/DCTEncode",
                "-dAutoFilterGrayImages=false",
                "-dGrayImageFilter=/DCTEncode",
            ]
        )

        if step.grayscale:
            cmd.extend(
                [
                    "-sColorConversionStrategy=Gray",
                    "-dProcessColorModel=/DeviceGray",
                ]
            )

    # -sOutputFile must come BEFORE -c, because -c consumes arguments until -f.
    cmd.append(f"-sOutputFile={output_path}")

    if not step.pdf_settings and step.q_factor is not None:
        q = step.q_factor
        distiller = (
            f"<< /ColorImageDict << /QFactor {q} /Blend 1 /HSamples [2 1 1 2] /VSamples [2 1 1 2] >> "
            f"/GrayImageDict << /QFactor {q} /Blend 1 /HSamples [2 1 1 2] /VSamples [2 1 1 2] >> >> setdistillerparams"
        )
        cmd.extend(["-c", distiller])

    cmd.extend(["-f", str(input_path)])
    return cmd


def compress_pdf(
    input_path: Path,
    work_dir: Path,
    target_kb: int,
    quality_mode: str = "balanced",
    cancel_event: Optional[threading.Event] = None,
    timeout_seconds: int = 120,
    gs_runner: Optional[Callable[[list[str], int], subprocess.CompletedProcess]] = None,
) -> CompressionResult:
    """
    Iteratively compress `input_path` to be <= `target_kb` KB using Ghostscript.

    Never returns a file larger than the original; if no step reduces the size,
    keeps the original file.
    """
    original_size = input_path.stat().st_size
    target_bytes = max(1, target_kb) * 1024

    try:
        validate_pdf(input_path)
    except ValueError as exc:
        return CompressionResult(
            status="Failed",
            original_size=original_size,
            compressed_size=original_size,
            output_path=input_path,
            used_original=True,
            error=str(exc),
        )

    # Already at or below target size: no need to degrade quality further.
    if original_size <= target_bytes:
        work_dir.mkdir(parents=True, exist_ok=True)
        final_path = work_dir / "final.pdf"
        shutil.copy2(input_path, final_path)
        return CompressionResult(
            status="Done",
            original_size=original_size,
            compressed_size=original_size,
            output_path=final_path,
            used_original=True,
            strategy_used="already-under-target",
        )

    try:
        gs_bin = find_ghostscript() if gs_runner is None else "gs"
    except RuntimeError as exc:
        return CompressionResult(
            status="Failed",
            original_size=original_size,
            compressed_size=original_size,
            output_path=input_path,
            used_original=True,
            error=str(exc),
        )

    steps = build_steps(quality_mode)
    best_path: Optional[Path] = None
    best_size = original_size
    best_strategy: Optional[str] = None
    last_error: Optional[str] = None
    last_over_step: Optional[CompressionStep] = None
    hit_step: Optional[CompressionStep] = None

    work_dir.mkdir(parents=True, exist_ok=True)

    def _run_step(step: CompressionStep, tag: str) -> Optional[tuple[Path, int]]:
        nonlocal last_error
        candidate_path = work_dir / f"candidate_{tag}.pdf"
        cmd = _build_gs_command(gs_bin, input_path, candidate_path, step)
        try:
            if gs_runner is not None:
                proc = gs_runner(cmd, timeout_seconds)
            else:
                proc = subprocess.run(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=timeout_seconds,
                    check=False,
                )
        except subprocess.TimeoutExpired:
            last_error = f"Ghostscript timed out on step {step.name}."
            candidate_path.unlink(missing_ok=True)
            return None
        except OSError as exc:
            last_error = f"Ghostscript execution error: {exc}"
            candidate_path.unlink(missing_ok=True)
            return None

        if proc.returncode != 0 or not candidate_path.exists():
            stderr_msg = (
                proc.stderr.decode("utf-8", errors="replace").strip()
                if isinstance(proc.stderr, (bytes, bytearray))
                else str(proc.stderr or "")
            )
            last_error = stderr_msg or f"Ghostscript exited with code {proc.returncode}"
            candidate_path.unlink(missing_ok=True)
            return None

        candidate_size = candidate_path.stat().st_size
        if candidate_size == 0:
            last_error = "Ghostscript produced an empty output file."
            candidate_path.unlink(missing_ok=True)
            return None

        return candidate_path, candidate_size

    def _step_params(step: CompressionStep) -> tuple[int, float]:
        if step.pdf_settings == "/printer":
            return (300, 0.15)
        if step.pdf_settings == "/ebook":
            return (150, 0.35)
        if step.pdf_settings == "/screen":
            return (72, 0.90)
        return (step.dpi or 96, step.q_factor if step.q_factor is not None else 0.50)

    for idx, step in enumerate(steps):
        if cancel_event is not None and cancel_event.is_set():
            return CompressionResult(
                status="Cancelled",
                original_size=original_size,
                compressed_size=original_size,
                output_path=input_path,
                used_original=True,
                error="Cancelled by user.",
            )

        res = _run_step(step, str(idx))
        if res is None:
            continue
        candidate_path, candidate_size = res

        # Keep track of the smallest valid output strictly smaller than original
        if candidate_size < best_size:
            if best_path is not None and best_path.exists():
                best_path.unlink(missing_ok=True)
            best_path = candidate_path
            best_size = candidate_size
            best_strategy = step.name
        else:
            candidate_path.unlink(missing_ok=True)

        # Stop immediately once we hit or beat the target size
        if best_size <= target_bytes:
            hit_step = step
            break

        last_over_step = step

    # If the first hit undershot target_bytes (below 85% of target or below 55 KB
    # when target >= 60 KB), refine between last_over_step and hit_step so the
    # output stays in the 55-65 KB range with maximum quality.
    min_desired_bytes = (
        max(int(target_bytes * 0.85), 55 * 1024)
        if target_kb >= 60
        else int(target_bytes * 0.85)
    )
    if (
        best_path is not None
        and best_size <= target_bytes
        and best_size < min_desired_bytes
        and last_over_step is not None
        and hit_step is not None
        and not hit_step.grayscale
    ):
        hi_dpi, hi_q = _step_params(last_over_step)
        lo_dpi, lo_q = _step_params(hit_step)
        for ref_idx in range(3):
            if cancel_event is not None and cancel_event.is_set():
                break
            mid_dpi = max(36, round((hi_dpi + lo_dpi) / 2))
            mid_q = round((hi_q + lo_q) / 2, 2)
            if mid_dpi == lo_dpi and mid_q == lo_q:
                break
            ref_step = CompressionStep(
                f"refine:{mid_dpi}dpi-q{mid_q}",
                dpi=mid_dpi,
                q_factor=mid_q,
            )
            res = _run_step(ref_step, f"ref_{ref_idx}")
            if res is None:
                break
            ref_path, ref_size = res
            if ref_size <= target_bytes and ref_size > best_size:
                if best_path is not None and best_path.exists():
                    best_path.unlink(missing_ok=True)
                best_path = ref_path
                best_size = ref_size
                best_strategy = ref_step.name
                lo_dpi, lo_q = mid_dpi, mid_q
                if best_size >= int(target_bytes * 0.90):
                    break
            else:
                ref_path.unlink(missing_ok=True)
                if ref_size > target_bytes:
                    hi_dpi, hi_q = mid_dpi, mid_q
                else:
                    lo_dpi, lo_q = mid_dpi, mid_q

    final_path = work_dir / "final.pdf"
    if best_path is not None and best_path.exists() and best_size < original_size:
        os.replace(best_path, final_path)
        status = "Done" if best_size <= target_bytes else "Target not reached"
        return CompressionResult(
            status=status,
            original_size=original_size,
            compressed_size=best_size,
            output_path=final_path,
            used_original=False,
            strategy_used=best_strategy,
        )

    # No candidate was smaller than original (or all failed)
    if best_path is None and last_error is not None:
        return CompressionResult(
            status="Failed",
            original_size=original_size,
            compressed_size=original_size,
            output_path=input_path,
            used_original=True,
            error=last_error,
        )

    shutil.copy2(input_path, final_path)
    status = "Done" if original_size <= target_bytes else "Target not reached"
    return CompressionResult(
        status=status,
        original_size=original_size,
        compressed_size=original_size,
        output_path=final_path,
        used_original=True,
        strategy_used="original-kept",
    )


# ============================================================================
# ULTRA-FAST IN-MEMORY IMAGE-ONLY COMPRESSOR FOR HIGH-CONCURRENCY PANEL API
# Tuned for Indian Visa Application Form PDFs (vector text + barcodes + photo)
# ============================================================================
_FAST_IMAGE_PROFILES: list[tuple[int, int]] = [
    (600, 78),   # 0: High clarity (~70 KB for large, <65 KB for smaller PDFs)
    (540, 75),   # 1: Sweet spot — hits ~61 KB on 250-350 KB visa PDFs in 1 pass!
    (440, 68),   # 2: Crisp compact (~50 KB)
    (340, 58),   # 3: Stronger reduction
    (260, 46),   # 4: Aggressive
    (180, 32),   # 5: Ultra-compact
]


def _is_barcode_image(pil_img: "Image.Image") -> bool:
    """
    Detect 1D barcodes and PDF417 2D barcodes (wide horizontal strips, aspect >= 2.2)
    so we NEVER apply lossy JPEG compression to them (keeps barcodes 100% scannable),
    while ALLOWING both the applicant color photo AND the top-left emblem icon to compress.
    """
    w, h = pil_img.size
    if w <= 0 or h <= 0:
        return True
    aspect = max(w / float(h), h / float(w))
    # 1D & PDF417 barcodes on visa forms are wide horizontal strips (aspect >= 2.2)
    if aspect >= 2.2:
        return True
    return False


def _extract_compressible_images(pdf: "pikepdf.Pdf") -> list[tuple[tuple[int, int], "Image.Image", bool]]:
    """
    Collect unique embedded photo & icon/emblem XObjects suitable for fast JPEG recompression.
    Skips image masks, soft-mask targets, wide barcode strips, and tiny images (< 4 KB).
    """
    smask_objgens: set[tuple[int, int]] = set()
    for obj in pdf.objects:
        if isinstance(obj, pikepdf.Stream):
            smask = obj.get("/SMask")
            if isinstance(smask, pikepdf.Stream) and smask.objgen != (0, 0):
                smask_objgens.add(smask.objgen)

    seen: set[tuple[int, int]] = set()
    extracted: list[tuple[tuple[int, int], "Image.Image", bool]] = []

    for obj in pdf.objects:
        if not isinstance(obj, pikepdf.Stream):
            continue
        if obj.get("/Subtype") != pikepdf.Name("/Image"):
            continue
        if bool(obj.get("/ImageMask", False)):
            continue
        if obj.objgen == (0, 0) or obj.objgen in seen or obj.objgen in smask_objgens:
            continue
        seen.add(obj.objgen)

        try:
            raw_len = len(obj.read_raw_bytes())
        except Exception:
            raw_len = 0
        if raw_len < 4096:
            continue

        try:
            pdf_img = pikepdf.PdfImage(obj)
            pil_img = pdf_img.as_pil_image()
            if pil_img.width * pil_img.height < 2500:
                continue

            # Protect 1D & PDF417 barcodes from JPEG blur (allow photo + top-left emblem)
            if _is_barcode_image(pil_img):
                continue

            is_gray = pil_img.mode in ("L", "1")
            if pil_img.mode in ("RGBA", "LA") or (pil_img.mode == "P" and "transparency" in pil_img.info):
                bg = Image.new("RGB", pil_img.size, (255, 255, 255))
                rgba = pil_img.convert("RGBA")
                bg.paste(rgba, mask=rgba.split()[-1])
                pil_img = bg
                is_gray = False
            elif pil_img.mode == "1":
                pil_img = pil_img.convert("L")
                is_gray = True
            elif pil_img.mode not in ("RGB", "L"):
                pil_img = pil_img.convert("RGB")
                is_gray = False

            extracted.append((obj.objgen, pil_img, is_gray))
        except Exception:
            continue

    return extracted


def _apply_image_profile(
    pdf_bytes: bytes,
    decoded_images: list[tuple[tuple[int, int], "Image.Image", bool]],
    max_dim: int,
    quality: int,
) -> bytes:
    """Re-encode only the extracted images with (max_dim, quality) and save PDF in memory."""
    with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
        by_gen = {gen: (img, is_gray) for gen, img, is_gray in decoded_images}
        for obj in pdf.objects:
            if not isinstance(obj, pikepdf.Stream) or obj.objgen not in by_gen:
                continue
            pil_img, is_gray = by_gen[obj.objgen]
            work_img = pil_img
            w, h = work_img.size
            longest = max(w, h)
            if longest > max_dim:
                scale = max_dim / float(longest)
                new_w = max(1, int(round(w * scale)))
                new_h = max(1, int(round(h * scale)))
                work_img = work_img.resize((new_w, new_h), Image.Resampling.LANCZOS)

            buf = io.BytesIO()
            work_img.save(buf, format="JPEG", quality=quality, optimize=True)
            jpeg_bytes = buf.getvalue()

            try:
                old_len = len(obj.read_raw_bytes())
            except Exception:
                old_len = len(jpeg_bytes) + 1

            # Only replace if strictly smaller than existing stream
            if len(jpeg_bytes) < old_len:
                obj.write(jpeg_bytes, filter=pikepdf.Name("/DCTDecode"))
                obj[pikepdf.Name("/Width")] = work_img.width
                obj[pikepdf.Name("/Height")] = work_img.height
                obj[pikepdf.Name("/ColorSpace")] = pikepdf.Name("/DeviceGray" if is_gray else "/DeviceRGB")
                obj[pikepdf.Name("/BitsPerComponent")] = 8
                if "/DecodeParms" in obj:
                    del obj["/DecodeParms"]
                if "/SMask" in obj:
                    del obj["/SMask"]

        out = io.BytesIO()
        pdf.save(
            out,
            compress_streams=True,
            recompress_flate=True,
            object_stream_mode=pikepdf.ObjectStreamMode.disable,
        )
        return out.getvalue()


def _fast_gs_fallback(pdf_bytes: bytes, target_kb: int, work_root: Optional[Path] = None) -> tuple[Optional[bytes], Optional[str]]:
    """Short 3-step Ghostscript fallback only used when image-only compression is insufficient."""
    try:
        gs_bin = find_ghostscript()
    except RuntimeError:
        return None, None

    target_bytes = max(1, target_kb) * 1024
    fast_steps = [
        CompressionStep("fast-gs:96dpi-q0.65", dpi=96, q_factor=0.65),
        CompressionStep("fast-gs:72dpi-q0.95", dpi=72, q_factor=0.95),
        CompressionStep("fast-gs:60dpi-q1.25", dpi=60, q_factor=1.25),
    ]

    temp_dir = Path(tempfile.mkdtemp(prefix="fast_gs_", dir=str(work_root) if work_root else None))
    try:
        in_path = temp_dir / "in.pdf"
        in_path.write_bytes(pdf_bytes)
        best_bytes: Optional[bytes] = None
        best_name: Optional[str] = None
        best_size = len(pdf_bytes)

        for idx, step in enumerate(fast_steps):
            out_path = temp_dir / f"out_{idx}.pdf"
            cmd = _build_gs_command(gs_bin, in_path, out_path, step)
            try:
                proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, check=False)
            except Exception:
                continue
            if proc.returncode != 0 or not out_path.exists():
                continue
            cand = out_path.read_bytes()
            if 0 < len(cand) < best_size:
                best_bytes = cand
                best_size = len(cand)
                best_name = step.name
                if best_size <= target_bytes:
                    break
        return best_bytes, best_name
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def fast_compress_pdf_bytes(
    pdf_bytes: bytes,
    target_kb: int = 65,
    min_kb: int = 55,
    skip_max_kb: int = 80,
    work_root: Optional[Path] = None,
) -> tuple[bytes, str, str]:
    """
    Ultra-fast in-memory PDF compressor optimized for high concurrency.

    1. Skips files already <= skip_max_kb (55-80 KB).
    2. Compresses ONLY embedded images in memory via pikepdf + Pillow (~30-120ms,
       zero subprocess overhead), targeting the 55-65 KB band.
    3. Falls back to a short 3-step Ghostscript pass only if image-only could not
       reach target_kb.

    Returns: (output_bytes, status, strategy_used)
    """
    original_size = len(pdf_bytes)
    if original_size == 0 or not pdf_bytes[:8].startswith(b"%PDF-"):
        raise ValueError("Invalid or empty PDF file.")

    if skip_max_kb > 0 and original_size <= skip_max_kb * 1024:
        return pdf_bytes, "already_compressed", "already-in-range"

    target_bytes = max(5, target_kb) * 1024
    min_bytes = min(target_bytes, max(5, min_kb) * 1024)

    best_bytes = pdf_bytes
    best_strategy = "original-kept"

    # Fast in-memory image-only path (pikepdf + Pillow)
    if pikepdf is not None and Image is not None:
        try:
            with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
                if len(pdf.pages) == 0:
                    raise ValueError("PDF contains zero pages.")
                decoded_images = _extract_compressible_images(pdf)
        except pikepdf.PasswordError as exc:
            raise ValueError("PDF is encrypted or password-protected.") from exc
        except pikepdf.PdfError as exc:
            raise ValueError(f"PDF appears corrupted: {exc}") from exc

        if decoded_images:
            # Smart starting profile for typical 250-350 KB PDFs -> 55-65 KB
            if original_size <= 160 * 1024:
                start_idx = 0
            elif original_size <= 450 * 1024:
                start_idx = 1
            else:
                start_idx = 2

            def try_profile(idx: int) -> bytes:
                max_dim, q = _FAST_IMAGE_PROFILES[idx]
                return _apply_image_profile(pdf_bytes, decoded_images, max_dim, q)

            cand = try_profile(start_idx)
            max_dim, q = _FAST_IMAGE_PROFILES[start_idx]
            if len(cand) < len(best_bytes):
                best_bytes = cand
                best_strategy = f"img-only:{max_dim}px-q{q}"

            if len(best_bytes) <= target_bytes:
                # If we undershot 55 KB on the first jump, try 1 step higher quality for readability
                if len(best_bytes) < min_bytes and start_idx > 0:
                    higher = try_profile(start_idx - 1)
                    if len(higher) <= target_bytes and len(higher) > len(best_bytes):
                        hd, hq = _FAST_IMAGE_PROFILES[start_idx - 1]
                        best_bytes = higher
                        best_strategy = f"img-only:{hd}px-q{hq}"
            else:
                # Step down to stronger image compression profiles
                for idx in range(start_idx + 1, len(_FAST_IMAGE_PROFILES)):
                    cand = try_profile(idx)
                    md, mq = _FAST_IMAGE_PROFILES[idx]
                    if len(cand) < len(best_bytes):
                        best_bytes = cand
                        best_strategy = f"img-only:{md}px-q{mq}"
                    if len(best_bytes) <= target_bytes:
                        break
        else:
            # No large images, still try lossless stream recompression in memory
            try:
                with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
                    out = io.BytesIO()
                    pdf.save(
                        out,
                        compress_streams=True,
                        recompress_flate=True,
                        object_stream_mode=pikepdf.ObjectStreamMode.disable,
                    )
                    cand = out.getvalue()
                    if len(cand) < len(best_bytes):
                        best_bytes = cand
                        best_strategy = "pikepdf-streams"
            except Exception:
                pass

    # If image-only already hit <= target_kb, return immediately (~40-120ms total!)
    if len(best_bytes) <= target_bytes and len(best_bytes) < original_size:
        return best_bytes, "compressed", best_strategy

    # Otherwise run short 3-step Ghostscript fallback (on best_bytes or original)
    gs_cand, gs_name = _fast_gs_fallback(best_bytes, target_kb, work_root=work_root)
    if gs_cand is not None and len(gs_cand) < len(best_bytes):
        best_bytes = gs_cand
        best_strategy = gs_name or "fast-gs"

    if len(best_bytes) < original_size:
        status = "compressed" if len(best_bytes) <= target_bytes else "target_not_reached"
        return best_bytes, status, best_strategy

    return pdf_bytes, "kept_original", "original-kept"
