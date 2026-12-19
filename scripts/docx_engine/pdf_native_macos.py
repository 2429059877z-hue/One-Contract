"""macOS native PDFKit page inspector and 120-DPI PNG rasterizer fallback.

Used only when Poppler (`pdfinfo` / `pdftoppm`) is absent on macOS PATH and
`/usr/bin/swift` is discovered by `render_tools.diagnose_rendering_tools()`.
"""
from __future__ import annotations

from pathlib import Path
import subprocess
from typing import Any


_SWIFT_BATCH_PDFKIT_SCRIPT = r"""
import AppKit
import Foundation
import PDFKit

let args = CommandLine.arguments
guard args.count >= 4 else {
    FileHandle.standardError.write(Data("usage: swift -e <script> <dpi> <pdf1> <prefix1> [<pdf2> <prefix2> ...]\n".utf8))
    exit(2)
}
let dpi = Double(args[1]) ?? 120.0
let scale = CGFloat(dpi / 72.0)
var jobIndex = 0
var idx = 2
var hadFailure = false

while idx + 1 < args.count {
    let pdfPath = args[idx]
    let outPrefix = args[idx + 1]
    idx += 2
    let currentJob = jobIndex
    jobIndex += 1

    let pdfURL = URL(fileURLWithPath: pdfPath)
    guard let doc = PDFDocument(url: pdfURL) else {
        print("JOB\t\(currentJob)\tERROR\t无法通过 macOS PDFKit 打开 PDF")
        hadFailure = true
        continue
    }
    let count = doc.pageCount
    print("JOB\t\(currentJob)\tPAGES\t\(count)")
    if count < 1 {
        continue
    }
    let digits = String(count).count
    if outPrefix != "-" {
        for pageIdx in 0..<count {
            guard let page = doc.page(at: pageIdx) else {
                print("JOB\t\(currentJob)\tERROR\t无法读取第 \(pageIdx + 1) 页")
                hadFailure = true
                break
            }
            let bounds = page.bounds(for: .mediaBox)
            let width = max(1, Int((bounds.width * scale).rounded()))
            let height = max(1, Int((bounds.height * scale).rounded()))
            guard let rep = NSBitmapImageRep(
                bitmapDataPlanes: nil,
                pixelsWide: width,
                pixelsHigh: height,
                bitsPerSample: 8,
                samplesPerPixel: 4,
                hasAlpha: true,
                isPlanar: false,
                colorSpaceName: .deviceRGB,
                bytesPerRow: 0,
                bitsPerPixel: 0
            ) else {
                print("JOB\t\(currentJob)\tERROR\t无法分配位图缓存")
                hadFailure = true
                break
            }
            NSGraphicsContext.saveGraphicsState()
            guard let ctx = NSGraphicsContext(bitmapImageRep: rep) else {
                NSGraphicsContext.restoreGraphicsState()
                print("JOB\t\(currentJob)\tERROR\t无法创建图形上下文")
                hadFailure = true
                break
            }
            NSGraphicsContext.current = ctx
            NSColor.white.setFill()
            NSRect(x: 0, y: 0, width: width, height: height).fill()
            let cg = ctx.cgContext
            cg.saveGState()
            cg.scaleBy(x: scale, y: scale)
            page.draw(with: .mediaBox, to: cg)
            cg.restoreGState()
            NSGraphicsContext.restoreGraphicsState()

            guard let pngData = rep.representation(using: .png, properties: [:]) else {
                print("JOB\t\(currentJob)\tERROR\tPNG 编码失败")
                hadFailure = true
                break
            }
            let padded = String(format: "%0*d", digits, pageIdx + 1)
            let outURL = URL(fileURLWithPath: "\(outPrefix)-\(padded).png")
            do {
                try pngData.write(to: outURL)
            } catch {
                print("JOB\t\(currentJob)\tERROR\t写入 PNG 失败: \(error.localizedDescription)")
                hadFailure = true
                break
            }
        }
    }
}

if hadFailure {
    exit(1)
}
"""


def is_macos_pdfkit_tool(rendering: dict[str, Any], tool_name: str) -> bool:
    return (
        rendering.get("tools", {}).get(tool_name, {}).get("source")
        == "macos_pdfkit"
    )


def rasterize_pdfs_macos_pdfkit(
    swift_path: str,
    jobs: list[tuple[Path, Path | None]],
    *,
    dpi: int = 120,
    timeout: int = 90,
) -> list[dict[str, Any]]:
    """Inspect PDF page counts and optionally rasterize PNGs in a single Swift call."""
    if not jobs:
        return []
    cmd = [str(swift_path), "-e", _SWIFT_BATCH_PDFKIT_SCRIPT, str(dpi)]
    for pdf_path, output_prefix in jobs:
        cmd.append(str(pdf_path))
        cmd.append(str(output_prefix) if output_prefix is not None else "-")

    results: list[dict[str, Any]] = [
        {"pages": 0, "pdfinfo": "", "errors": []} for _ in jobs
    ]
    try:
        completed = subprocess.run(
            cmd,
            text=True,
            capture_output=True,
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        for item in results:
            item["errors"].append(f"macOS PDFKit 渲染失败: {exc}")
        return results

    seen_jobs: set[int] = set()
    for raw_line in completed.stdout.splitlines():
        parts = raw_line.split("\t", 3)
        if len(parts) < 4 or parts[0] != "JOB":
            continue
        try:
            job_idx = int(parts[1])
        except ValueError:
            continue
        if not (0 <= job_idx < len(results)):
            continue
        seen_jobs.add(job_idx)
        kind, payload = parts[2], parts[3]
        if kind == "PAGES":
            try:
                count = int(payload.strip())
            except ValueError:
                results[job_idx]["errors"].append("无法读取渲染 PDF 页数")
                continue
            results[job_idx]["pages"] = count
            results[job_idx]["pdfinfo"] = f"Pages: {count}\nProducer: macOS PDFKit\n"
            if count < 1:
                results[job_idx]["errors"].append("渲染 PDF 页数为 0")
        elif kind == "ERROR":
            results[job_idx]["errors"].append(payload.strip())

    stderr_msg = completed.stderr.strip()
    for idx, item in enumerate(results):
        if idx not in seen_jobs and not item["errors"]:
            detail = stderr_msg or f"exit={completed.returncode}"
            item["errors"].append(f"macOS PDFKit 渲染失败: {detail}")
    return results
