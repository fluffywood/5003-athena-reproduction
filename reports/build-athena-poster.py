"""Build the A1 portrait poster from the checked-in Windows comparison.

Run `python reports/build-athena-poster.py` with ReportLab installed.
"""

import json
from pathlib import Path

import reportlab
from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A1
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

REPORTS = Path(__file__).resolve().parent
COMPARISON = REPORTS.parent / "experiments/windows-explicit-join/comparison.json"
OUTPUT = REPORTS / "athena-poster-a1-portrait.pdf"
WIDTH, HEIGHT = 840, 1188
GUTTER = 46
INK, NAVY, MUTED = "#112A37", "#0E2935", "#3D5661"
PAPER, WHITE, BORDER = "#F4F7F6", "#FFFFFF", "#D4E1E1"
MAC, WINDOWS, LIGHT = "#375975", "#00786B", "#A7E6D6"
RUST = "#A44036"
REGULAR, BOLD = "PosterRegular", "PosterBold"


def main():
    rows = json.loads(COMPARISON.read_text(encoding="utf-8"))
    metrics = {(row["suite"], row["arm"]): row["platforms"] for row in rows}
    explicit = metrics["full-job", "explicit_join_policy"]
    all_plans = metrics["training-gate", "all_explicit"]
    gated = metrics["training-gate", "training_gated"]
    fresh = metrics["fresh-imdb", "training_gated"]
    win_fresh, mac_fresh = fresh["Windows"]["all"], fresh["Mac"]["all"]

    fonts = Path(reportlab.__file__).resolve().parent / "fonts"
    pdfmetrics.registerFont(TTFont(REGULAR, str(fonts / "Vera.ttf")))
    pdfmetrics.registerFont(TTFont(BOLD, str(fonts / "VeraBd.ttf")))
    pdf = canvas.Canvas(str(OUTPUT), pagesize=A1, pageCompression=1, initialFontName=REGULAR)
    pdf.setTitle("Reproducing Athena | COMP5003 A1 poster")
    pdf.setAuthor("COMP5003 Athena Reproduction Group")
    pdf.scale(A1[0] / WIDTH, A1[1] / HEIGHT)

    def rect(x, y, width, height, fill, stroke=None, radius=0):
        pdf.setFillColor(HexColor(fill))
        if stroke:
            pdf.setStrokeColor(HexColor(stroke))
            pdf.setLineWidth(0.8)
        if radius:
            pdf.roundRect(x, HEIGHT - y - height, width, height, radius, stroke=bool(stroke), fill=1)
        else:
            pdf.rect(x, HEIGHT - y - height, width, height, stroke=bool(stroke), fill=1)

    def line(x, y, right, bottom, color=BORDER, weight=0.8):
        pdf.setStrokeColor(HexColor(color))
        pdf.setLineWidth(weight)
        pdf.line(x, HEIGHT - y, right, HEIGHT - bottom)

    def text(x, y, content, size=13, color=INK, bold=False, align="left"):
        pdf.setFillColor(HexColor(color))
        pdf.setFont(BOLD if bold else REGULAR, size)
        draw = {"left": pdf.drawString, "right": pdf.drawRightString, "center": pdf.drawCentredString}
        draw[align](x, HEIGHT - y, content)

    def paragraph(x, y, content, width, size=13, leading=18):
        current = ""
        for word in content.split():
            candidate = f"{current} {word}".strip()
            if pdf.stringWidth(candidate, REGULAR, size) > width and current:
                text(x, y, current, size, MUTED)
                y += leading
                current = word
            else:
                current = candidate
        text(x, y, current, size, MUTED)
        return y + leading

    def link(x, y, label, url):
        text(x, y, label, 10.5, WINDOWS, True)
        width = pdf.stringWidth(label, BOLD, 10.5)
        pdf.linkURL(url, (x, HEIGHT - y - 3, x + width, HEIGHT - y + 11), relative=1)

    def signed(value):
        return f"{value:+.1f}%"

    rect(0, 0, WIDTH, HEIGHT, PAPER)
    rect(0, 0, WIDTH, 220, NAVY)
    rect(GUTTER, 39, 32, 3, LIGHT)
    text(88, 44, "COMP5003  /  RESEARCH PAPER REPLICATION", 11.5, LIGHT, True)
    text(WIDTH - GUTTER, 44, "DECEMBER 2026", 11, LIGHT, True, "right")
    text(GUTTER, 106, "Reproducing Athena", 57, WHITE, True)
    text(GUTTER, 148, "Join planning overhead and cross-platform transfer", 26, WHITE)
    text(GUTTER, 178, "PostgreSQL 16.1  /  IMDb Join Order Benchmark", 14, LIGHT)
    text(GUTTER, 202, "Tiankuo Zhang, Quanlin Meng, Shihong Wang, Zeyuan Zu, Fengqiong Liu, Liangpu Zhou", 12, WHITE)

    stats = [
        ("1.75x", "Published Athena speedup", "End-to-end on the paper's JOB setup", INK),
        ("3.09-3.18x", "Local Athena / PostgreSQL", "End-to-end latency ratio, three trials", RUST),
        (f'{gated["Windows"]["all"]["total_reduction_pct"]:.1f}%', "Windows time saved", "Gated explicit JOIN on 983 queries", WINDOWS),
    ]
    for i, (value, label, description, accent) in enumerate(stats):
        at = GUTTER + i * 253
        rect(at, 242, 242, 100, WHITE, BORDER, radius=10)
        text(at + 15, 281, value, 33, accent, True)
        text(at + 15, 305, label, 14, INK, True)
        text(at + 15, 324, description, 11.5, MUTED)

    text(GUTTER, 378, "Where the time went", 23, INK, True)
    text(434, 378, "What we replayed", 23, INK, True)
    paragraph(GUTTER, 401,
              "Tree-Mamba picked plans that ran 1.18-1.19x faster locally. Replanning candidates took about 2,032 s in round 1. With two extra candidates, total latency was close to parity (908.5 s vs. 906.8 s in a separate run).",
              351, 14, 19)
    paragraph(434, 401,
              "We replayed the same join trees, SQL and execution order on Windows. The gated policy rewrites SQL for 12 of 33 templates. Each query ran once per strategy. Timings include routing, rewriting and result fetch.",
              359, 14, 19)
    line(417, 361, 417, 483)
    text(GUTTER, 510, "3 replay groups  /  5,707 query executions on Windows  /  zero timeouts or result mismatches", 13.5, WINDOWS, True)

    rect(GUTTER, 535, 748, 296, WHITE, BORDER, radius=11)
    text(64, 570, "Total latency fell on both platforms", 24, INK, True)
    text(65, 592, "Percent less time than each platform's PostgreSQL baseline in the same run", 12, MUTED)
    for x, name, color in [(581, "Mac ARM64", MAC), (674, "Windows x86-64", WINDOWS)]:
        rect(x, 603, 9, 9, color, radius=1)
        text(x + 13, 611, name, 10, MUTED)

    origin, extent = 293, 420
    for tick in range(0, 31, 5):
        x = origin + tick * extent / 30
        line(x, 623, x, 793, BORDER, 1.0 if tick == 0 else 0.6)
        text(x, 810, f"{tick}%", 10, MUTED, align="center")
    for index, (label, data) in enumerate([
        ("983 / first all-explicit", explicit),
        ("983 / three-arm all-explicit", all_plans),
        ("983 / three-arm gated", gated),
        ("396 / new parameters, gated", fresh),
    ]):
        y = 631 + index * 42
        text(65, y + 16, label, 13, INK, index in (2, 3))
        for offset, platform, color in [(0, "Mac", MAC), (15, "Windows", WINDOWS)]:
            value = data[platform]["all"]["total_reduction_pct"]
            bar_width = extent * value / 30
            rect(origin, y + offset, bar_width, 10, color, radius=1)
            text(origin + bar_width + 6, y + offset + 9, f"{value:.1f}%", 10.7, color, True)

    rect(GUTTER, 851, 361, 207, "#E8F3F0", radius=10)
    rect(423, 851, 371, 207, WHITE, BORDER, radius=10)
    text(63, 882, "Tail latency diverged", 21, INK, True)
    text(63, 903, "396 new parameter sets from the same 33 templates", 11.5, MUTED)
    text(63, 934, f'{signed(-mac_fresh["p95_reduction_pct"])} Mac', 17, MAC, True)
    text(214, 934, f'{signed(-win_fresh["p95_reduction_pct"])} Windows', 17, RUST, True)
    paragraph(63, 958,
              f'P95 is the 95th-percentile query latency. On Windows it rose from {win_fresh["baseline_p95_seconds"]:.2f} s to {win_fresh["strategy_p95_seconds"]:.2f} s even as total latency fell. Among the 144 rewritten queries, Windows P95 fell by {fresh["Windows"]["rewritten_only"]["p95_reduction_pct"]:.1f}%.',
              321, 13, 17)

    text(440, 882, "Sensitivity to template mix", 20, INK, True)
    mac_without = gated["Mac"]["without_template_26"]["total_reduction_pct"]
    win_without = gated["Windows"]["without_template_26"]["total_reduction_pct"]
    template_22 = fresh["Windows"]["per_template"]["22"]["saving_seconds"]
    y = paragraph(440, 907,
                  f'Without template 26, savings in the gated 983-query run fell to {mac_without:.1f}% on Mac and {win_without:.1f}% on Windows.',
                  333, 13, 17)
    paragraph(440, y + 12,
              f'Template 22 ran identical SQL in both Windows arms but differed by {template_22:.1f} s. With one pass per query per strategy and different PostgreSQL builds, the measurements cannot isolate the effect of the operating system.',
              333, 13, 17)

    line(GUTTER, 1080, 794, 1080, "#A9BFC2", 1)
    text(GUTTER, 1104, "Sources and reproducibility", 14, INK, True)
    text(GUTTER, 1123, "Athena (Li et al., SIGMOD 2025). Offline join-tree reuse is informed by BayesQO (Tao et al., SIGMOD 2025).", 10.5, MUTED)
    link(GUTTER, 1146, "Athena paper", "https://doi.org/10.1145/3725395")
    link(146, 1146, "BayesQO paper", "https://doi.org/10.1145/3725316")
    link(264, 1146, "Project report and replay logs (group repository)",
         "https://github.com/fluffywood/5003-athena-reproduction/tree/experiment/windows-explicit-join-20261205")
    pdf.showPage()
    pdf.save()


if __name__ == "__main__":
    main()
