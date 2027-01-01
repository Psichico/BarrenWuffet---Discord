"""Local CLI for the BarrenWuffet's Research Report-Builder Agent.

Usage:
    python -m pdfgenerator.build_report path/to/report.md [-o out.pdf] [--ticker NVDA]
        [--save-spec spec.json] [--from-spec spec.json] [--debug]

When `--from-spec spec.json` is passed, the LLM call is skipped so CSS, layout,
and SVG exhibits can be iterated instantaneously.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

from pdfgenerator.generator import generate_pdf_from_spec, generate_pdf_report
from pdfgenerator.report_agent import build_report_spec, verify_numbers_in_source
from pdfgenerator.schema import ReportSpec


def _load_env_files() -> None:
    """Loads JuniorResearcher/.env and repo-root .env if present."""
    jr_dir = Path(__file__).resolve().parents[1]
    repo_root = jr_dir.parents[1]
    load_dotenv(jr_dir / ".env")
    load_dotenv(repo_root / ".env")


def _infer_ticker(md_path: Optional[Path], md_text: str) -> str:
    """Infers ticker from markdown content or filename when --ticker is omitted."""
    if md_text:
        m = re.search(
            r"Stock\s+Ticker\s*/\s*Company\s+Name\*?\*?\s*:?\s*(?:[A-Z]+:\s*)?([A-Z]{1,6})\b",
            md_text,
            re.IGNORECASE,
        )
        if m:
            return m.group(1).upper()
    if md_path is not None:
        stem = md_path.stem.upper()
        tok = re.split(r"[_\-\s.]+", stem)[0]
        if tok and 1 <= len(tok) <= 6 and tok.isalpha():
            return tok
    return "REPORT"


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m pdfgenerator.build_report",
        description="Build an institutional BarrenWuffet's Research PDF from verified Markdown or a saved ReportSpec JSON.",
    )
    parser.add_argument(
        "input_md",
        nargs="?",
        default=None,
        help="Path to verified equity research Markdown (.md) file (optional if --from-spec is provided).",
    )
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help="Output PDF path (default: <input_stem>_v2.pdf or <TICKER>_Research_Report.pdf).",
    )
    parser.add_argument(
        "--ticker",
        default=None,
        help="Ticker symbol override (e.g. NVDA).",
    )
    parser.add_argument(
        "--exchange",
        default=None,
        help="Optional exchange override (e.g. NASDAQ) passed as deterministic ticker_meta.",
    )
    parser.add_argument(
        "--company-name",
        default=None,
        help="Optional legal company name override passed as deterministic ticker_meta.",
    )
    parser.add_argument(
        "--sector",
        default=None,
        help="Optional sector tag override passed as deterministic ticker_meta.",
    )
    parser.add_argument(
        "--save-spec",
        default=None,
        help="Path to save the validated ReportSpec JSON.",
    )
    parser.add_argument(
        "--from-spec",
        default=None,
        help="Load an existing ReportSpec JSON directly (skips LLM call for instant CSS/SVG iteration).",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Keep rendered report-v2.html alongside the output PDF for inspection.",
    )
    parser.add_argument(
        "--fallback",
        action="store_true",
        help="Fall back to the legacy Markdown renderer if the Report-Builder Agent fails.",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    _load_env_files()
    args = parse_args(argv)

    if not args.input_md and not args.from_spec:
        print("ERROR: Provide either an input .md file or --from-spec <spec.json>.", file=sys.stderr)
        return 2

    md_path = Path(args.input_md) if args.input_md else None
    md_text = ""
    if md_path is not None:
        if not md_path.exists():
            print(f"ERROR: Input markdown file not found: {md_path}", file=sys.stderr)
            return 2
        md_text = md_path.read_text(encoding="utf-8")

    spec: Optional[ReportSpec] = None
    warnings: list[str] = []

    if args.from_spec:
        spec_path = Path(args.from_spec)
        if not spec_path.exists():
            print(f"ERROR: Spec JSON file not found: {spec_path}", file=sys.stderr)
            return 2
        raw_spec = json.loads(spec_path.read_text(encoding="utf-8"))
        spec = ReportSpec.model_validate(raw_spec)
        if args.ticker:
            spec.cover.ticker = args.ticker.strip().upper()
        if md_text:
            warnings = verify_numbers_in_source(spec, md_text)
        print(f"Loaded ReportSpec from {spec_path} ({spec.cover.ticker}).", flush=True)
    else:
        ticker = (args.ticker or _infer_ticker(md_path, md_text)).upper()
        ticker_meta = {}
        if args.exchange:
            ticker_meta["exchange"] = args.exchange
        if args.company_name:
            ticker_meta["company_name"] = args.company_name
        if args.sector:
            ticker_meta["sector"] = args.sector

        try:
            spec, warnings = build_report_spec(
                md_text,
                ticker,
                ticker_meta=ticker_meta or None,
            )
        except Exception as exc:
            if args.fallback and md_text:
                out_path = _resolve_output_path(args.output, md_path, ticker)
                print(
                    f"WARNING: Report-Builder Agent failed ({exc}); falling back to legacy renderer.",
                    file=sys.stderr,
                )
                generate_pdf_report({"market_report": md_text}, ticker, out_path)
                print(f"Generated legacy fallback PDF: {out_path}", flush=True)
                return 0
            print(f"ERROR: Report-Builder Agent failed: {exc}", file=sys.stderr)
            return 1

    assert spec is not None
    ticker_resolved = spec.cover.ticker or (args.ticker or "REPORT").upper()
    out_path = _resolve_output_path(args.output, md_path, ticker_resolved)

    if args.save_spec:
        save_path = Path(args.save_spec)
        save_path.parent.mkdir(parents=True, exist_ok=True)
        save_path.write_text(spec.model_dump_json(indent=2), encoding="utf-8")
        print(f"Saved ReportSpec JSON: {save_path}", flush=True)

    debug_html_path = (out_path.parent / "report-v2.html") if args.debug else None
    if debug_html_path is not None:
        debug_html_path.parent.mkdir(parents=True, exist_ok=True)

    generate_pdf_from_spec(spec, out_path, debug_html_path=debug_html_path)

    if warnings:
        print(f"WARNING: Grounding audit flagged {len(warnings)} ungrounded number(s):", flush=True)
        for w in warnings:
            print(f"  - {w}", flush=True)
    else:
        print("Grounding audit: 100% of checked structured numbers grounded in source.", flush=True)

    if debug_html_path is not None:
        print(f"Saved debug HTML: {debug_html_path}", flush=True)
    print(f"Generated institutional PDF: {out_path}", flush=True)
    return 0


def _resolve_output_path(
    explicit_output: Optional[str],
    md_path: Optional[Path],
    ticker: str,
) -> Path:
    if explicit_output:
        return Path(explicit_output)
    if md_path is not None:
        return md_path.with_name(f"{md_path.stem}_v2.pdf")
    return Path.cwd() / f"{ticker}_Research_Report.pdf"


if __name__ == "__main__":
    raise SystemExit(main())
