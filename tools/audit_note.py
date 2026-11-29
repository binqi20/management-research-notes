#!/usr/bin/env python3
"""
audit_note.py — two-layer faithfulness audit for a generated Synapse note.

    Layer 1 (mechanical, deterministic)
    -----------------------------------
    Every value in the note's `evidence:` frontmatter block must be a verbatim
    substring of the extracted PDF text, or the literal string
    "Not reported in paper". This is the same check that lives in
    `tools/validate_note.py:check_evidence_anchors` — we import it directly so
    the two entry points never disagree about what counts as a pass.

    Layer 2 (semantic, LLM-based)
    -----------------------------
    A fresh independent auditor reads the rubric at `docs/audit-rubric.md`, the
    note body, and the PDF text, and returns a per-prose-field JSON verdict from
    the set { SUPPORTED, PARTIAL, UNSUPPORTED, CONTRADICTED }. The auditor runs
    in a cold context so it has no prior commitment to the note's claims.

    Two layers run in order. A Layer 1 failure short-circuits Layer 2 unless
    --force-layer-2 is set (you almost never want this — bad anchors mean bad
    claims, and paying for an LLM pass on fabricated content is wasted work).

Usage
-----
    python tools/audit_note.py notes/<paper_id>.md [options]

    Layer 2 needs an independent verdict: pass --layer-2-json PATH (the Codex
    default) or --auditor-model claude-<model> (legacy CLI dispatcher). A bare
    invocation runs Layer 1 then errors on Layer 2 by design; use --skip-layer-2
    for a Layer-1-only check.

Options
-------
    --flag                    On fail, write incoming/_flagged/<id>.reason.txt
    --dry-run                 Compute the audit but DO NOT write the JSON report
                              or the flag sidecar. Report is still printed.
    --skip-layer-2            Run Layer 1 only. No subagent dispatch.
    --prompt-only             Print the Layer 2 prompt to stdout and exit 0.
                              Useful when the calling agent wants to dispatch
                              the Task tool directly and needs the prompt text.
    --claims-prompt-only      Print the claims task with the same fitted input.
    --claims-json PATH        Attach a validated claims-v1 pass alongside Layer 2.
    --repair-model MODEL      Record an explicitly supplied repair writer model.
    --layer-2-json PATH       Skip Layer 2 dispatch; read an independent
                              subagent's JSON verdict from PATH. The JSON must
                              include provenance tying it to the current note,
                              extracted text, rubric, model, timestamp, and
                              dispatch mode.
    --force-layer-2           Run Layer 2 even if Layer 1 failed (debugging).
    --auditor-model MODEL     Select a model for the legacy CLI dispatcher.
                              External verdicts supply their own model provenance.
                              The legacy Claude CLI path requires an explicit
                              Claude model such as claude-opus-4-6.

Exit codes
----------
    0 — audit passed (or dry-run completed successfully)
    1 — audit failed (Layer 1 or Layer 2)
    2 — error (missing files, parse error, subagent call failed, etc.)

Output files
------------
    incoming/_audits/<paper_id>.audit.json   — the combined audit report
    incoming/_flagged/<paper_id>.reason.txt  — on fail with --flag

Designed to be cheap to re-run. The audit JSON is the source of truth; calling
`audit_note.py` again just overwrites it with a fresh result.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

# --- reuse validator internals so the two tools never disagree ---------------------

THIS_FILE = Path(__file__).resolve()
SYNAPSE_ROOT = THIS_FILE.parent.parent
sys.path.insert(0, str(THIS_FILE.parent))

from validate_note import (  # noqa: E402 — path munging above is intentional
    EVIDENCE_ALL_KNOWN_KEYS,
    EVIDENCE_REQUIRED_KEYS_BY_TYPE,
    NOT_REPORTED,
    check_evidence_anchors,
    normalize_for_verbatim,
    normalize_ws,
    parse_body_sections,
    split_frontmatter,
)

AUDITS_DIR = SYNAPSE_ROOT / "incoming" / "_audits"
FLAGGED_DIR = SYNAPSE_ROOT / "incoming" / "_flagged"
RUBRIC_PATH = SYNAPSE_ROOT / "docs" / "audit-rubric.md"
CLAIMS_TASK_PATH = SYNAPSE_ROOT / "docs" / "claims-verification.md"
DEFAULT_AUDITOR_MODEL = "not_recorded"  # External readers supply their actual model in provenance.
AUDIT_VERSION = "v1"
# New audits use the current rubric; historical reports keep their original stamps.
RUBRIC_VERSION = "v3"
CLAIMS_PASS = "claims-v1"
CLAIM_TYPE_ENUM = {
    "number", "unit", "direction", "formula", "robustness", "attribution",
    "prescription", "scope",
}
CLAIM_STATUS_ENUM = {"SUPPORTED", "UNVERIFIED", "CONTRADICTED"}

# Prose fields the Layer 2 subagent verdicts against. Must match the keys in
# the rubric's output-format example — if the rubric changes, this list must
# move with it. (Validated at parse time by parse_auditor_response.)
LAYER_2_PROSE_FIELDS = [
    "research_question",
    "mechanism_process",
    "theoretical_contribution",
    "practical_implication",
    "limitations",
    "future_research",
]

# v3 notes add three empirical prose fields, scored in note-body order. v1/v2
# notes keep the original six-field contract. The set is chosen per note by
# extraction_version so the existing corpus audits identically and a v3 audit is
# *required* to score Key Findings (the field most exposed to sign reversal).
LAYER_2_PROSE_FIELDS_V3 = [
    "research_question",
    "hypotheses",
    "mechanism_process",
    "data_measures",
    "key_findings",
    "theoretical_contribution",
    "practical_implication",
    "limitations",
    "future_research",
]


def prose_fields_for(extraction_version: str | None) -> list[str]:
    """Return the Layer 2 prose fields the auditor must verdict for a note."""
    if extraction_version == "v3":
        return LAYER_2_PROSE_FIELDS_V3
    return LAYER_2_PROSE_FIELDS


VERDICT_ENUM = {"SUPPORTED", "PARTIAL", "UNSUPPORTED", "CONTRADICTED"}
CONFIDENCE_ENUM = {"high", "medium", "low"}
EXTERNAL_PROVENANCE_REQUIRED_KEYS = {
    "paper_id",
    "note_sha256",
    "text_sha256",
    "rubric_version",
    "auditor_model",
    "generated_at",
    "dispatch_mode",
}

# When the post-strip PDF text exceeds max_pdf_chars, build_auditor_prompt
# uses a "sandwich": keep SANDWICH_HEAD_RATIO of the budget for the front of
# the paper (abstract, intro, theory, methods, results) and the remainder for
# the tail (discussion, practical implications, limitations, future research).
# The middle — typically detailed results — is the safest part to drop because
# the six audited prose fields draw from the front (research_question,
# mechanism_process, theoretical_contribution) and the back (practical_implication,
# limitations, future_research).
#
# This ratio is a tunable knob. If future audit JSONs in incoming/_audits/ show
# new mechanism_process PARTIALs whose notes say the auditor "couldn't find" a
# measure or hypothesis, raise toward 0.65–0.70 (more front context). If
# limitations or future_research PARTIALs reappear with truncation-related
# language, lower toward 0.55–0.50 (more tail context).
SANDWICH_HEAD_RATIO = 0.6
# Bytes reserved for the "[... middle of paper truncated (NNNNN chars dropped) ...]"
# marker inside the sandwich. Generous bound — the actual marker is ~75 chars.
SANDWICH_SEPARATOR_RESERVE = 80

# Audit text budget (v0.31.0: raised from 180K after corpus measurement — raw text
# sizes run p90=204K / p97=234K / p99=278K chars, so 240K leaves only ~1% of papers
# truncated). The single module constant is used by every call site; never override
# per-call, or the prompt-time fitted text and the assembly-time audit_context
# silently desynchronize.
MAX_PDF_CHARS = 240_000

# Anchor-aware splicing (v0.31.0). When the sandwich drops the middle of a long
# paper, any evidence anchor whose only occurrence lies in the dropped region gets
# a context window spliced back in, so the Layer 2 auditor can always see the
# passages backing the note's claims. v3 raised the stakes: Key Findings evidence
# lives mid-paper, and a dropped Results section can turn a faithful Key Findings
# field into a false UNSUPPORTED — an audit FAIL, not just a PARTIAL.
SPLICE_WINDOW_CHARS = 1_000        # context kept on each side of a located anchor chunk
SPLICE_CHUNK_CHARS = 4_000         # scan granularity; >> the longest corpus anchor (~200 chars)
SPLICE_TOTAL_BUDGET_CHARS = 20_000 # cap on total spliced chars per paper


# --- loading helpers ---------------------------------------------------------------


def load_note(note_path: Path) -> tuple[dict, str, dict]:
    """Parse a note and return (frontmatter, body, sections)."""
    if not note_path.exists():
        raise FileNotFoundError(f"note file does not exist: {note_path}")
    text = note_path.read_text(encoding="utf-8")
    fm, body = split_frontmatter(text)
    sections = parse_body_sections(body)
    return fm, body, sections


def load_pdf_text(fm: dict) -> str:
    """Load the extracted PDF text referenced by the note's text_path."""
    text_path = SYNAPSE_ROOT / fm.get("text_path", "")
    if not text_path.exists():
        raise FileNotFoundError(f"text_path does not exist: {text_path}")
    return text_path.read_text(encoding="utf-8", errors="replace")


def load_rubric() -> str:
    """Load the canonical rubric text so the subagent reads the same instructions."""
    if not RUBRIC_PATH.exists():
        raise FileNotFoundError(f"rubric missing: {RUBRIC_PATH}")
    return RUBRIC_PATH.read_text(encoding="utf-8")


def load_claims_task() -> str:
    """Load the separate claims task without changing the shared audit input."""
    return CLAIMS_TASK_PATH.read_text(encoding="utf-8")


def sha256_text(text: str) -> str:
    """Return the SHA-256 hex digest for UTF-8 text."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --- Layer 1 -----------------------------------------------------------------------


def run_layer_1(fm: dict) -> dict:
    """Run the mechanical evidence-anchor check and return a structured result.

    We delegate to the validator's check_evidence_anchors — the same function
    that runs inside `validate_note.py`. This means a note that passes
    `validate_note.py` for evidence anchors is guaranteed to pass Layer 1 here,
    and vice versa. The two entry points can never drift.
    """
    errors: list[str] = []
    check_evidence_anchors(fm, errors)

    anchors_checked = 0
    evidence = fm.get("evidence") or {}
    if isinstance(evidence, dict):
        anchors_checked = sum(1 for v in evidence.values() if v != NOT_REPORTED)

    # Partition errors into "missing key" and "not a substring" for structured
    # reporting. The validator emits these as two distinct message shapes.
    missing: list[str] = []
    not_in_pdf: list[str] = []
    other: list[str] = []
    for err in errors:
        if err.startswith("evidence missing required key:"):
            missing.append(err)
        elif "is not a verbatim substring" in err:
            not_in_pdf.append(err)
        else:
            other.append(err)

    return {
        "overall": "fail" if errors else "pass",
        "anchors_checked": anchors_checked,
        "anchors_missing": missing,
        "anchors_not_found_in_pdf": not_in_pdf,
        "other_errors": other,
    }


# --- Layer 2 helpers ----------------------------------------------------------------


def _interleaved_reference_cut(
    text: str, heading_end: int, max_pdf_chars: int
) -> int | None:
    """Find a left-column bibliography transition below a right-column heading.

    Keep whole physical lines: editing columns would invalidate the fitter's
    original-text offsets. A right-column heading is identified by its position
    relative to the surrounding line widths. The transition needs repeated
    left-margin author/year entries, not a lone citation inside Discussion.
    None means no reliable transition: the caller keeps the old heading cut.
    Never turn an uncertain transition into an unstripped paper; that can
    trigger sandwich truncation and lose body text the old fitter showed.
    The user-approved terminal-band exception permits full retention only
    with positive mixed-column evidence and a complete source within budget.
    """
    line_start = text.rfind("\n", 0, heading_end) + 1
    heading_column = len(text[line_start:heading_end]) - len(
        text[line_start:heading_end].lstrip(" \t")
    )
    following = text[heading_end:].splitlines(keepends=True)[:160]
    # Some PDFs indent the entire page (Moy: about 117 spaces). Infer the
    # common left margin rather than assuming reference entries start at 0.
    # Nearby indentation levels represent paragraph/hanging indents. Require
    # a dominant cluster; a tied or sparse layout falls back to the old cut.
    indent_counts: dict[int, int] = {}
    for line in following:
        indent = len(line) - len(line.lstrip(" \t"))
        if line.strip() and indent < heading_column - 25:
            indent_counts[indent] = indent_counts.get(indent, 0) + 1
    clusters: list[list[int]] = []
    for indent in sorted(indent_counts):
        if clusters and indent - clusters[-1][0] <= 12:
            clusters[-1][1] += indent_counts[indent]
        else:
            clusters.append([indent, indent_counts[indent]])
    clusters.sort(key=lambda item: (-item[1], item[0]))
    if not clusters or clusters[0][1] < 3 or (
        len(clusters) > 1 and clusters[0][1] == clusters[1][1]
    ):
        return None
    left_margin = clusters[0][0]
    widths = sorted(len(line.rstrip()) for line in following[:30] if line.strip())
    relative_heading = heading_column - left_margin
    if not widths or relative_heading < 40 or relative_heading < (widths[len(widths) // 2] - left_margin) * 0.6:
        return None

    # References wrap over several physical lines. Requiring a year in the
    # next three lines admits long author lists; requiring three starts in a
    # 16-line window distinguishes a list from prose citing a single author.
    author = re.compile(
        r"^[ \t]{0,12}(?:[^\W\d_][\w’'`.-]*(?:[ \t]+[^\W\d_][\w’'`.-]*){0,3},"
        r"[ \t]+[A-Z](?:\.|[ \t]*-)|"
        r"(?:[A-Z][\w’'.-]*[ \t]+){0,5}[A-Z0-9][\w’'.-]*\.[ \t]+(?:18|19|20)\d{2})"
    )
    year = re.compile(r"\b(?:18|19|20)\d{2}[a-z]?\b")
    offsets = []
    cursor = heading_end
    for line in following:
        offsets.append(cursor)
        cursor += len(line)
    left = [line[left_margin:max(left_margin + 1, heading_column - 20)] for line in following]
    starts = [
        bool(author.match(line)) and bool(year.search(" ".join(left[i:i + 3])))
        for i, line in enumerate(left)
    ]
    for i, is_start in enumerate(starts):
        if is_start and sum(starts[i:i + 16]) >= 3:
            return offsets[i]

    # Simsek: a short editorial can end with left-column prose still beside
    # a right-column bibliography. There is no left transition to find.
    # Require repeated right reference starts, continuing left prose at EOF,
    # and room for the ENTIRE source. Otherwise use the old heading cut.
    if cursor == len(text) and len(text) <= max_pdf_chars:
        right = []
        for line in following:
            segments = [
                line[gap.end():]
                for gap in re.finditer(r"[ \t]{3,}", line)
                if line[:gap.start()].strip()
                and gap.end() >= left_margin + relative_heading * 0.6
            ]
            right.append(segments[0] if segments else "")
        right_starts = [
            bool(author.match(line)) and bool(year.search(" ".join(right[i:i + 3])))
            for i, line in enumerate(right)
        ]
        final_line = next(
            (i for i in range(len(following) - 1, -1, -1) if following[i].strip()),
            None,
        )
        final_left = left[final_line] if final_line is not None else ""
        if (
            sum(right_starts) >= 3
            and not author.match(final_left)
            and len(re.findall(r"\b[^\W\d_]+\b", final_left)) >= 5
            and len(final_left) - len(final_left.lstrip(" \t")) <= 12
        ):
            return len(text)
    return None


def _strip_references(
    text: str, max_pdf_chars: int = MAX_PDF_CHARS
) -> tuple[str, int]:
    """Strip the References/Bibliography section from the end of PDF text.

    Academic papers end with a References section (sometimes followed by
    appendices). For audit purposes, the Discussion and Conclusions sections
    are far more valuable than the bibliography, so stripping references
    before truncation preserves the content the auditor actually needs to
    verify limitations and future-research claims.

    Returns (stripped_text, chars_removed). If no references heading is found,
    returns the original text unchanged with 0 chars removed.

    Safety guards: only strips if the heading appears in the back half of the
    text (>50% offset), to avoid false positives from a "References" heading
    that appears early in the introduction; and a heading followed at prose
    distance (1-2 spaces) by a lowercase word is rejected as sentence text,
    not a heading.
    """
    # Common headings, anchored at the start of a line (after a newline).
    # Allow optional leading whitespace (\s*) because two-column PDF
    # extractions often center section headings with spaces.
    # Use \b (word boundary) at the end instead of \s*\n — two-column
    # PDF extraction often concatenates the heading with the first
    # reference entry on the same line, so there's no trailing newline.
    # The prose guard (?![ \t]{1,2}[a-z]) rejects a heading word followed at
    # prose distance (one or two spaces) by a lowercase word — that's a
    # sentence, not a heading: "References to how the acts of courage
    # would..." (AMJ 57(1) Koerner, where this cut the entire Discussion out
    # of the audit prompt) or the meta-analysis note "References marked with
    # an asterisk indicate...". Wide space runs (3+) must stay matchable: in
    # two-column -layout output they are column gaps, where the OTHER
    # column's lowercase text legitimately shares the heading's physical
    # line ("REFERENCES          ecological approach to management..."). A
    # newline straight after the heading also stays matchable.
    # We search for the LAST match in the back half of the text.
    prose_guard = r"(?![ \t]{1,2}[a-z])"
    patterns = [
        r"\n\s*References\b" + prose_guard,
        r"\n\s*REFERENCES\b" + prose_guard,
        r"\n\s*Bibliography\b" + prose_guard,
        r"\n\s*BIBLIOGRAPHY\b" + prose_guard,
        r"\n\s*Works Cited\b" + prose_guard,
        r"\n\s*Literature Cited\b" + prose_guard,
    ]
    last_pos = -1
    heading_end = -1
    for pat in patterns:
        for m in re.finditer(pat, text):
            if m.start() > last_pos:
                last_pos = m.start()
                heading_end = m.end()

    if last_pos > 0 and last_pos > len(text) * 0.5:
        later_cut = _interleaved_reference_cut(text, heading_end, max_pdf_chars)
        if later_cut is not None:
            if later_cut == len(text):
                return text, 0
            last_pos = max(last_pos, later_cut)
        stripped = text[:last_pos].rstrip()
        return stripped, len(text) - len(stripped)

    return text, 0


# Appendix retention (v0.44.0, batches 09–10 evidence: hersel, lauriano,
# xu-2022). AMJ papers place appendices AFTER the references, so the plain
# reference strip used to drop them — and any note faithfully citing
# appendix-sourced details (robustness tables, scale items, sample specifics)
# drew a PARTIAL from an auditor who never saw the appendix. Three such
# verified-faithful accepted PARTIALs in two consecutive batches made the
# class systematic, so the fitter now re-appends the appendix region after
# stripping the references block between.
#
# _strip_references() itself stays prefix-pure — fit_pdf_text_for_audit's
# offset math (dropped-region scans, ref-window extraction) requires
# `stripped` to be a byte prefix of the original text, so the retention is
# assembled downstream, never inside the stripper.
APPENDIX_RETAIN_CAP = 60_000

# Suspicious-strip detector (batch 11: ferns lost 25% of the paper, pamphile
# 18.5%). In two-column output a REAL "REFERENCES" heading can sit atop
# column 2 while column 1 still carries Discussion prose — the strip then
# discards interleaved body text. Even with the column-aware cut-point guard,
# any strip that removes more than this share of the paper is flagged in
# audit_context and called out in the auditor preamble, so a claim missing
# from the fitted text is treated as suspected strip loss, not fabrication.
# Threshold 0.15: the two known victims measured 25% (ferns) and 18.5%
# (pamphile), so 0.20 would miss the second; corpus median is 6.5% and the
# false-positive cost is one caution sentence in the preamble.
SUSPICIOUS_STRIP_RATIO = 0.15

_UPPERCASE_APPENDIX_HEADING = (
    r"(?:APPENDIX(?:[ \t]+[A-Z0-9])?|APPENDICES|ONLINE APPENDIX)"
    r"(?:[ \t]*[:.\-–—][ \t]*[A-Z][A-Z0-9 \t,.;:&()/’'\-–—]*)?"
)

_APPENDIX_PATTERNS = [
    # Line-initial, matching the REFERENCES heading conventions above.
    # Title-case "Appendix" requires an A–Z/0–9 designator so prose like
    # "Appendix materials are available..." can never start retention;
    # a false positive fails OPEN (keeps extra reference lines), never
    # drops content.
    # Share the titled-heading recognizer with the right-column path. Keep
    # the legacy broad patterns too so no formerly retained marker is lost.
    r"\n[ \t]*" + _UPPERCASE_APPENDIX_HEADING + r"[ \t]*(?=\n|$)",
    r"\n\s*APPENDIX\b",
    r"\n\s*APPENDICES\b",
    r"\n\s*ONLINE APPENDIX\b",
    r"\n\s*Appendix\s+[A-Z0-9]\b",
    r"\n\s*TABLE\s+A\d+\b",
]


def _find_appendix_start(text: str, search_from: int) -> int | None:
    """Absolute offset of the first appendix marker at/after search_from."""
    region = text[search_from:]
    best: int | None = None
    for pat in _APPENDIX_PATTERNS:
        m = re.search(pat, region)
        if m is not None and (best is None or m.start() < best):
            best = m.start()
    # Eggers/Reyt: a right-column heading can share its physical line with
    # bibliography prose. Require a column gap and a complete uppercase
    # heading, then retain the WHOLE line (including the harmless left text).
    for m in re.finditer(
        r"[ \t]{3,}" + _UPPERCASE_APPENDIX_HEADING + r"[ \t]*(?=\n|$)", region,
    ):
        start = max(0, region.rfind("\n", 0, m.start()))
        if best is None or start < best:
            best = start
    return None if best is None else search_from + best


def _appendix_seam(removed_chars: int, truncated_chars: int) -> str:
    msg = (
        f"\n\n[... references section removed ({removed_chars:,} chars); "
        f"appendix retained below"
    )
    if truncated_chars:
        msg += f" (appendix tail truncated: {truncated_chars:,} chars dropped)"
    return msg + " ...]\n\n"


# --- Layer 2 prompt building -------------------------------------------------------


def anchor_quotes(fm: dict) -> list[str]:
    """The note's evidence-anchor quotes (escape-valve entries excluded).

    These are the passages the Layer 2 auditor most needs to see; the
    anchor-aware sandwich guarantees each one survives truncation.
    """
    evidence = fm.get("evidence") or {}
    if not isinstance(evidence, dict):
        return []
    return [
        v.strip()
        for v in evidence.values()
        if isinstance(v, str) and v.strip() and v.strip() != NOT_REPORTED
    ]


def _scan_region_for_anchor(
    q_ws: str, q_vb: str, region: str, base: int, overlap: int
) -> tuple[int, int] | None:
    """Chunk-scan `region` (starting at offset `base` in its parent text) for an
    anchor. Returns (lo, hi) chunk offsets in the parent text, or None.

    Chunks overlap by `overlap` chars, so any occurrence whose raw span is
    shorter than the overlap is fully interior to at least one chunk — the
    normalized substring test then finds it despite offset-shifting artifacts
    (soft hyphens, line-wrap hyphenation, whitespace runs).
    """
    if not region:
        return None
    step = max(SPLICE_CHUNK_CHARS - overlap, 1)
    for s in range(0, max(len(region) - overlap, 1), step):
        chunk = region[s : s + SPLICE_CHUNK_CHARS]
        if q_ws in normalize_ws(chunk) or q_vb in normalize_for_verbatim(chunk):
            return (base + s, base + min(s + SPLICE_CHUNK_CHARS, len(region)))
    return None


def _merge_and_cap_windows(
    windows: list[tuple[int, int]], budget: int
) -> tuple[list[tuple[int, int]], int]:
    """Merge overlapping/adjacent (lo, hi) windows, then cap total size.

    Windows beyond the budget are dropped in ascending offset order
    (deterministic). Returns (kept_windows, dropped_count).
    """
    merged: list[list[int]] = []
    for lo, hi in sorted(windows):
        if merged and lo <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], hi)
        else:
            merged.append([lo, hi])
    kept: list[tuple[int, int]] = []
    total = dropped = 0
    for lo, hi in merged:
        if total + (hi - lo) <= budget:
            kept.append((lo, hi))
            total += hi - lo
        else:
            dropped += 1
    return kept, dropped


def fit_pdf_text_for_audit(
    pdf_text: str,
    max_pdf_chars: int = MAX_PDF_CHARS,
    anchors: list[str] | None = None,
) -> tuple[str, dict]:
    """Fit extracted PDF text into the Layer 2 audit budget.

    Three-step process:
      1. Strip the References/Bibliography section via _strip_references().
      2. If the post-strip text still exceeds max_pdf_chars, apply the
         "sandwich": keep SANDWICH_HEAD_RATIO of the budget from the front
         (abstract, intro, theory, methods) and the remainder from the back
         (discussion, implications, limitations, future research).
      3. Anchor-aware splicing (v0.31.0): for each evidence anchor from the
         note, first test membership in the normalized head/tail; anchors
         found nowhere in the fitted ends get a chunk-scan of the dropped
         middle (with straddle and stripped-References fallbacks) and a
         ±SPLICE_WINDOW_CHARS context window spliced back in, budget-capped.
         This guarantees the auditor sees the passages backing the note's
         claims — critical for v3, whose Key Findings evidence lives in the
         Results section that the plain sandwich used to drop.

    With no anchors (or none missing), the over-budget output is byte-identical
    to the legacy head + separator + tail sandwich.

    Returns (fitted_text, context_metadata). The metadata is persisted in the
    audit report so a later reviewer can see exactly how much source text the
    auditor received and which anchors needed splicing.
    """
    stripped, refs_removed = _strip_references(pdf_text, max_pdf_chars)

    # Appendix retention: locate the first appendix marker inside the
    # stripped region and carry that tail forward (capped), so the auditor
    # sees appendix-sourced evidence the plain strip used to drop.
    appendix_abs: int | None = None
    appendix_kept = ""
    appendix_truncated = 0
    refs_block_chars = refs_removed
    if refs_removed:
        appendix_abs = _find_appendix_start(pdf_text, len(stripped))
        if appendix_abs is not None:
            # Never let the appendix eat the body's budget: cap at the
            # module constant or a quarter of the total budget, whichever
            # is smaller (the latter only bites at small test budgets).
            effective_cap = min(APPENDIX_RETAIN_CAP, max_pdf_chars // 4)
            appendix_full = pdf_text[appendix_abs:].rstrip()
            appendix_kept = appendix_full[:effective_cap]
            appendix_truncated = len(appendix_full) - len(appendix_kept)
            refs_block_chars = appendix_abs - len(stripped)
    seam = (
        _appendix_seam(refs_block_chars, appendix_truncated)
        if appendix_kept
        else ""
    )

    context = {
        "max_pdf_chars": max_pdf_chars,
        "original_pdf_chars": len(pdf_text),
        "post_reference_strip_chars": len(stripped),
        "references_removed_chars": refs_block_chars,
        "references_strip_ratio": round(refs_block_chars / max(len(pdf_text), 1), 4),
        "references_strip_suspicious": (
            refs_block_chars / max(len(pdf_text), 1) > SUSPICIOUS_STRIP_RATIO
        ),
        "appendix_retained_chars": len(appendix_kept),
        "appendix_truncated_chars": appendix_truncated,
        "fitted_pdf_chars": len(stripped),
        "sandwich_truncated": False,
        "sandwich_head_chars": 0,
        "sandwich_tail_chars": 0,
        "sandwich_middle_dropped_chars": 0,
        "sandwich_head_ratio": SANDWICH_HEAD_RATIO,
        "anchors_total": len(anchors) if anchors else 0,
        "anchors_in_head_tail": 0,
        "anchors_in_retained_appendix": 0,
        "anchors_in_dropped_middle": 0,
        "anchors_in_stripped_refs": 0,
        "anchors_not_located": 0,
        "windows_spliced": 0,
        "spliced_chars": 0,
        "windows_dropped_over_budget": 0,
    }

    if len(stripped) + len(seam) + len(appendix_kept) <= max_pdf_chars:
        if appendix_kept:
            fitted = stripped + seam + appendix_kept
            context["fitted_pdf_chars"] = len(fitted)
            return fitted, context
        return stripped, context

    body_budget = max_pdf_chars - len(seam) - len(appendix_kept)
    available = body_budget - SANDWICH_SEPARATOR_RESERVE
    head_chars = int(available * SANDWICH_HEAD_RATIO)
    tail_chars = available - head_chars
    middle_dropped = len(stripped) - head_chars - tail_chars
    mid_lo, mid_hi = head_chars, len(stripped) - tail_chars

    context.update(
        sandwich_truncated=True,
        sandwich_head_chars=head_chars,
        sandwich_tail_chars=tail_chars,
        sandwich_middle_dropped_chars=middle_dropped,
    )

    head = stripped[:head_chars]
    tail = stripped[mid_hi:]

    mid_windows: list[tuple[int, int]] = []
    ref_windows: list[tuple[int, int]] = []
    if anchors:
        head_ws, head_vb = normalize_ws(head), normalize_for_verbatim(head)
        tail_ws, tail_vb = normalize_ws(tail), normalize_for_verbatim(tail)
        app_ws = normalize_ws(appendix_kept) if appendix_kept else ""
        app_vb = normalize_for_verbatim(appendix_kept) if appendix_kept else ""
        # Overlap must exceed any anchor's raw span (raw span > normalized
        # length because hyphenation/whitespace artifacts collapse under
        # normalization); anchors are ≤ ~200 chars corpus-wide, and the
        # 25-word cap is warning-tier only, so scale with the longest.
        overlap = max(400, 2 * max(len(a) for a in anchors))
        for quote in anchors:
            q_ws = normalize_ws(quote)
            q_vb = normalize_for_verbatim(quote)
            if (
                q_ws in head_ws
                or q_ws in tail_ws
                or q_vb in head_vb
                or q_vb in tail_vb
            ):
                context["anchors_in_head_tail"] += 1
                continue
            if appendix_kept and (q_ws in app_ws or q_vb in app_vb):
                # The retained appendix ships with the fitted text, so the
                # anchor is already visible to the auditor — no splice needed.
                context["anchors_in_retained_appendix"] += 1
                continue
            # Scan the dropped middle first; fall back to the whole stripped
            # text (an anchor can straddle the head/middle or middle/tail cut,
            # where neither membership nor the middle-only scan can see it).
            hit = _scan_region_for_anchor(
                q_ws, q_vb, stripped[mid_lo:mid_hi], mid_lo, overlap
            ) or _scan_region_for_anchor(q_ws, q_vb, stripped, 0, overlap)
            if hit is not None:
                context["anchors_in_dropped_middle"] += 1
                lo = max(hit[0] - SPLICE_WINDOW_CHARS, mid_lo)
                hi = min(hit[1] + SPLICE_WINDOW_CHARS, mid_hi)
                if hi > lo:
                    mid_windows.append((lo, hi))
                continue
            # Layer 1 verified anchors against the FULL text, so the only
            # occurrence may live in the stripped References/appendix tail
            # (AMJ appendices carry robustness results).
            if refs_removed:
                # With an appendix retained, the removed region ends where
                # the appendix begins — never splice from text the fitted
                # output already carries.
                region_end = (
                    appendix_abs if appendix_abs is not None else len(pdf_text)
                )
                hit = _scan_region_for_anchor(
                    q_ws,
                    q_vb,
                    pdf_text[len(stripped) : region_end],
                    len(stripped),
                    overlap,
                )
                if hit is not None:
                    context["anchors_in_stripped_refs"] += 1
                    lo = max(hit[0] - SPLICE_WINDOW_CHARS, len(stripped))
                    hi = min(hit[1] + SPLICE_WINDOW_CHARS, region_end)
                    ref_windows.append((lo, hi))
                    continue
            context["anchors_not_located"] += 1

    mid_windows, dropped_mid = _merge_and_cap_windows(
        mid_windows, SPLICE_TOTAL_BUDGET_CHARS
    )
    ref_budget = SPLICE_TOTAL_BUDGET_CHARS - sum(hi - lo for lo, hi in mid_windows)
    ref_windows, dropped_ref = _merge_and_cap_windows(ref_windows, max(ref_budget, 0))
    context["windows_dropped_over_budget"] = dropped_mid + dropped_ref
    context["windows_spliced"] = len(mid_windows) + len(ref_windows)
    context["spliced_chars"] = sum(hi - lo for lo, hi in mid_windows + ref_windows)

    # Assemble: head + [gap markers / spliced windows] + tail + refs splices.
    # Windows touching the head or tail coalesce with no marker interposed —
    # a marker there would re-break the very anchor the splice preserves.
    parts = [head]
    cursor = mid_lo
    for lo, hi in mid_windows:
        if lo > cursor:
            parts.append(
                f"\n\n[... {lo - cursor:,} chars dropped; resuming at "
                f"evidence-anchor context ...]\n\n"
            )
        parts.append(stripped[lo:hi])
        cursor = hi
    if cursor < mid_hi:
        if mid_windows:
            parts.append(f"\n\n[... {mid_hi - cursor:,} chars dropped ...]\n\n")
        else:
            # Legacy single-separator sandwich — byte-identical to the
            # pre-splice implementation (regression-pinned in tests).
            parts.append(
                f"\n\n[... middle of paper truncated "
                f"({middle_dropped:,} chars dropped) ...]\n\n"
            )
    parts.append(tail)
    for lo, hi in ref_windows:
        parts.append(
            "\n\n[... spliced from the removed references/appendix section "
            "(evidence-anchor context) ...]\n\n"
        )
        parts.append(pdf_text[lo:hi])
    if appendix_kept:
        parts.append(seam)
        parts.append(appendix_kept)

    fitted = "".join(parts)
    context["fitted_pdf_chars"] = len(fitted)
    return fitted, context


def build_auditor_prompt_and_context(
    paper_id: str,
    paper_type: str,
    body: str,
    pdf_text: str,
    rubric_text: str,
    max_pdf_chars: int = MAX_PDF_CHARS,
    anchors: list[str] | None = None,
) -> tuple[str, dict]:
    """Construct the prompt for the Layer 2 auditor subagent.

    The prompt is deliberately structured so the subagent's output IS a JSON
    object — no preamble, no prose wrapper, no fenced block. We re-parse
    defensively in parse_auditor_response so a non-compliant response doesn't
    hang the pipeline.
    """
    truncated, context = fit_pdf_text_for_audit(
        pdf_text, max_pdf_chars=max_pdf_chars, anchors=anchors
    )
    refs_removed = context["references_removed_chars"]
    sandwich_middle_dropped = context["sandwich_middle_dropped_chars"]
    sandwich_head_chars = context["sandwich_head_chars"]
    sandwich_tail_chars = context["sandwich_tail_chars"]
    stripped_chars = context["post_reference_strip_chars"]

    truncated_note = ""
    if refs_removed > 0 or sandwich_middle_dropped > 0:
        parts: list[str] = []
        if refs_removed > 0:
            parts.append(
                f"References/bibliography section stripped "
                f"({refs_removed:,} chars)"
            )
        if context.get("appendix_retained_chars"):
            parts.append(
                f"the paper's appendix IS included, retained at the very end "
                f"of the text ({context['appendix_retained_chars']:,} chars) — "
                f"check there before judging appendix-sourced claims"
            )
        if context.get("references_strip_suspicious"):
            parts.append(
                f"CAUTION: the reference strip removed an unusually large "
                f"share of this paper ({refs_removed:,} chars, "
                f"{context.get('references_strip_ratio', 0):.0%}). Two-column "
                f"extraction can interleave body prose into the references "
                f"region, so Discussion/Limitations/Future-Research content "
                f"may sit in the removed tail. If a note claim cannot be "
                f"found, score it PARTIAL and state suspected strip loss — "
                f"never treat absence alone as fabrication"
            )
        if sandwich_middle_dropped > 0:
            parts.append(
                f"sandwich-truncated to {sandwich_head_chars:,} head + "
                f"{sandwich_tail_chars:,} tail chars "
                f"(post-strip length: {stripped_chars:,} chars; "
                f"{sandwich_middle_dropped:,} chars dropped from middle)"
            )
        truncated_note = (
            f"\n\n[{'; '.join(parts)}. "
            f"Original PDF text: {len(pdf_text):,} chars.]\n"
        )

    # The assembled prompt. Order matters:
    #   1. Rubric (instructions, verdict definitions, output schema)
    #   2. Paper metadata (paper_id, paper_type)
    #   3. Note body (the thing being audited)
    #   4. PDF text (the source of truth)
    # Placing the PDF text LAST minimizes the chance that instructions near the
    # top of the prompt get diluted by a giant text blob.
    prompt = f"""{rubric_text}

---

# Audit task

You are auditing the following note against its source PDF. Follow the rubric
above exactly. Produce ONLY the JSON object defined in the "Output format"
section. No preamble, no fenced code block, no commentary, no Markdown — just
the JSON.

## Paper metadata

- paper_id: {paper_id}
- paper_type: {paper_type}

## Note body (the thing you are auditing)

```
{body.strip()}
```

## PDF text (the source of truth){truncated_note}

```
{truncated}
```

---

Emit the JSON object now.
"""
    return prompt, context


def build_auditor_prompt(
    paper_id: str,
    paper_type: str,
    body: str,
    pdf_text: str,
    rubric_text: str,
    max_pdf_chars: int = MAX_PDF_CHARS,
    anchors: list[str] | None = None,
) -> str:
    """Backward-compatible wrapper returning only the Layer 2 prompt."""
    prompt, _ = build_auditor_prompt_and_context(
        paper_id=paper_id,
        paper_type=paper_type,
        body=body,
        pdf_text=pdf_text,
        rubric_text=rubric_text,
        max_pdf_chars=max_pdf_chars,
        anchors=anchors,
    )
    return prompt


# --- Layer 2 dispatcher ------------------------------------------------------------


def dispatch_auditor_via_cli(prompt: str, auditor_model: str) -> str:
    """Shell out to the `claude` CLI for a cold-context audit pass.

    This is the default dispatcher — it works both standalone and inside an
    agent context, at the cost of a CLI startup per call (~2-3 seconds). The
    calling agent can bypass this function entirely by dispatching the Task
    tool itself, writing the subagent's JSON result to a file, and calling
    audit_note.py with --layer-2-json <path>.

    Design choices:
      - We pipe the prompt via stdin, not via --prompt, because prompts can be
        hundreds of KB (the PDF text dominates) and command-line arg length is
        OS-dependent.
      - We use --print to get non-interactive output.
      - We DO NOT pass --resume or --continue — every invocation must be a
        fresh session with no prompt-cache carryover.
      - stderr is captured separately so we can surface CLI errors to the user
        without polluting the JSON parse.
    """
    if not auditor_model.startswith("claude-"):
        raise RuntimeError(
            "Dispatch the independent readers in Codex, then pass --layer-2-json "
            "and --claims-json to assemble their results. Use --skip-layer-2 for a mechanical check."
        )

    cmd = ["claude", "--print", "--model", auditor_model]
    try:
        result = subprocess.run(
            cmd,
            input=prompt,
            capture_output=True,
            text=True,
            check=False,
            timeout=600,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            "`claude` CLI not found on PATH. Either install Claude Code, or run "
            "audit_note.py with --prompt-only and dispatch the Task tool yourself, "
            "or provide an external verdict via --layer-2-json PATH."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"auditor CLI call timed out after 600s: {cmd}"
        ) from exc

    if result.returncode != 0:
        raise RuntimeError(
            f"auditor CLI exited with code {result.returncode}: "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )
    return result.stdout


def validate_external_provenance(provenance: object, expected: dict) -> dict:
    """Validate provenance for externally generated Layer 2 JSON."""
    if not isinstance(provenance, dict):
        raise ValueError("external Layer 2 verdict missing top-level 'provenance' object")

    missing = sorted(EXTERNAL_PROVENANCE_REQUIRED_KEYS - set(provenance))
    if missing:
        raise ValueError(
            "external Layer 2 provenance missing required keys: "
            + ", ".join(missing)
        )

    for key, expected_value in expected.items():
        actual = provenance.get(key)
        if actual != expected_value:
            raise ValueError(
                f"external Layer 2 provenance mismatch for {key}: "
                f"expected {expected_value!r}, got {actual!r}"
            )

    for key in ("auditor_model", "generated_at", "dispatch_mode"):
        if not isinstance(provenance.get(key), str) or not provenance[key].strip():
            raise ValueError(f"external Layer 2 provenance field {key!r} is blank")

    return provenance


def parse_auditor_response(
    raw: str,
    *,
    expected_provenance: dict | None = None,
    require_provenance: bool = False,
    prose_fields: list[str] | None = None,
) -> dict:
    """Defensive JSON parser for the subagent's response.

    The rubric asks for a bare JSON object, but LLMs sometimes wrap it in prose
    or in a ```json``` fence. We try four strategies, in order of strictness:

      1. json.loads on the whole string (fast path: perfectly compliant).
      2. Strip any ```json ... ``` fence and retry.
      3. Regex-find the first top-level `{...}` block that json-parses cleanly.
      4. Give up and raise — the caller surfaces this as an exit-code-2 error.

    After parsing, we validate the shape: `layer_2.overall` must be pass/fail,
    each prose field must be present with a verdict in VERDICT_ENUM and a
    confidence in CONFIDENCE_ENUM. Missing or malformed required fields fail
    closed with exit-code 2 at the caller.
    """
    parsed = None

    # 1. Strict
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        pass

    # 2. Strip a fenced block if present
    if parsed is None:
        stripped = re.sub(r"^```(?:json)?\s*", "", raw.strip())
        stripped = re.sub(r"\s*```$", "", stripped)
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            pass

    # 3. Regex-find the first top-level { ... } block
    if parsed is None:
        # Find the first opening brace and walk to its matching close.
        start = raw.find("{")
        if start != -1:
            depth = 0
            for i in range(start, len(raw)):
                c = raw[i]
                if c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                    if depth == 0:
                        candidate = raw[start : i + 1]
                        try:
                            parsed = json.loads(candidate)
                        except json.JSONDecodeError:
                            pass
                        break

    if parsed is None:
        raise ValueError(
            f"auditor response is not valid JSON. First 200 chars: {raw[:200]!r}"
        )
    if not isinstance(parsed, dict):
        raise ValueError(
            f"auditor response must be a JSON object, got {type(parsed).__name__}"
        )

    provenance = parsed.get("provenance") if isinstance(parsed, dict) else None

    # Shape validation: we expect a top-level "layer_2" key. If the subagent
    # returned the inner structure directly (skipping the wrapper), promote it.
    if "layer_2" not in parsed and "scores" in parsed:
        parsed = {"layer_2": parsed, "provenance": provenance}
    if "layer_2" not in parsed:
        raise ValueError(
            f"auditor response missing 'layer_2' key. Top-level keys: "
            f"{sorted(parsed.keys())}"
        )
    layer_2 = parsed["layer_2"]
    if not isinstance(layer_2, dict) or "scores" not in layer_2:
        raise ValueError("auditor response missing 'layer_2.scores'")

    scores = layer_2["scores"]
    if not isinstance(scores, dict):
        raise ValueError("auditor response 'layer_2.scores' is not an object")
    warnings: list[str] = []
    fields = prose_fields or LAYER_2_PROSE_FIELDS
    for field in fields:
        if field not in scores:
            raise ValueError(f"auditor omitted required Layer 2 field {field!r}")
        v = scores[field]
        if not isinstance(v, dict):
            raise ValueError(f"auditor verdict for {field!r} is not an object")
        if v.get("verdict") not in VERDICT_ENUM:
            raise ValueError(
                f"{field!r} has invalid verdict {v.get('verdict')!r}"
            )
        if v.get("confidence") not in CONFIDENCE_ENUM:
            raise ValueError(
                f"{field!r} has invalid confidence {v.get('confidence')!r}"
            )
        v.setdefault("evidence_page_hint", None)
        v.setdefault("note", "")

    if require_provenance:
        provenance = validate_external_provenance(
            provenance,
            expected_provenance or {},
        )

    # Recompute overall from verdicts to defend against an auditor that lies
    # about its own top-level field.
    fail_verdicts = {"UNSUPPORTED", "CONTRADICTED"}
    has_fail = any(scores[f]["verdict"] in fail_verdicts for f in fields)
    layer_2["overall"] = "fail" if has_fail else "pass"

    return {
        "layer_2": layer_2,
        "parse_warnings": warnings,
        "provenance": provenance if isinstance(provenance, dict) else None,
    }


# --- audit report assembly ---------------------------------------------------------


def parse_claims_response(
    raw: str,
    *,
    expected_provenance: dict,
    note_body: str,
    pdf_text: str,
    fitted_pdf_text: str,
    prose_fields: list[str] | None = None,
) -> dict:
    """Validate a separate claims pass; its statuses never replace field verdicts.

    Fragments must occur in both the raw source and the fitted input the reader
    actually received. Only the validator's whitespace/line-wrap normalization
    is used; this is a quotation check, not reconstruction or semantic support.
    Exhaustive coverage still requires the parent's review.
    """
    parsed = json.loads(raw)
    if not isinstance(parsed, dict) or set(parsed) != {"provenance", "claims"}:
        raise ValueError("claims response must contain only 'provenance' and 'claims'")
    provenance = parsed["provenance"]
    required = EXTERNAL_PROVENANCE_REQUIRED_KEYS | {"input_mode", "pass"}
    if not isinstance(provenance, dict) or set(provenance) != required:
        raise ValueError("claims provenance must contain exactly the required keys, 'input_mode', and 'pass'")
    for key in required:
        if not isinstance(provenance[key], str) or not provenance[key].strip():
            raise ValueError(f"claims provenance field {key!r} must be a nonempty string")
    for key in ("note_sha256", "text_sha256"):
        if re.fullmatch(r"[0-9a-f]{64}", provenance[key]) is None:
            raise ValueError(f"claims provenance field {key!r} must be a SHA-256 digest")
    validate_external_provenance(
        provenance, {
            **expected_provenance, "input_mode": "standard-fitted", "pass": CLAIMS_PASS,
        }
    )
    claims = parsed["claims"]
    if not isinstance(claims, list) or not claims:
        raise ValueError("claims must be a nonempty array; empty coverage requires parent review")
    fields = set(prose_fields if prose_fields is not None else LAYER_2_PROSE_FIELDS)
    if not fields <= set(LAYER_2_PROSE_FIELDS_V3):
        raise ValueError("unknown prose field in claims validation scope")
    keys = {"field", "note_clause", "claim_type", "status", "source_fragment", "note"}
    sources = (normalize_ws(pdf_text), normalize_ws(fitted_pdf_text))
    for index, claim in enumerate(claims):
        if not isinstance(claim, dict) or set(claim) != keys:
            raise ValueError(f"claims[{index}] must contain exactly {sorted(keys)}")
        if any(not isinstance(claim[key], str) for key in keys):
            raise ValueError(f"claims[{index}] fields must all be strings")
        if claim["field"] not in fields:
            raise ValueError(f"claims[{index}] has unknown or absent prose field")
        if claim["claim_type"] not in CLAIM_TYPE_ENUM:
            raise ValueError(f"claims[{index}] has invalid claim_type")
        if claim["status"] not in CLAIM_STATUS_ENUM:
            raise ValueError(f"claims[{index}] has invalid status")
        clause = claim["note_clause"]
        if not clause.strip() or clause not in note_body:
            raise ValueError(f"claims[{index}].note_clause must be a verbatim note-body substring")
        fragment = claim["source_fragment"]
        normalized_fragment = normalize_ws(fragment)
        if not normalized_fragment:
            if claim["status"] != "UNVERIFIED":
                raise ValueError(f"claims[{index}] requires a nonempty source_fragment")
        elif len(fragment.split()) > 25:
            raise ValueError(f"claims[{index}].source_fragment exceeds 25 words")
        elif any(normalized_fragment not in source for source in sources):
            raise ValueError(f"claims[{index}].source_fragment not found in raw and fitted source")
    return parsed


def combine_audit_result(
    paper_id: str,
    layer_1: dict,
    layer_2: dict | None,
    auditor_model: str,
    rubric_version: str = RUBRIC_VERSION,
    note_sha256: str | None = None,
    text_sha256: str | None = None,
    audit_context: dict | None = None,
    claims: dict | None = None,
    fm: dict | None = None,
    writer_models: dict | None = None,
    repair_model: str | None = None,
) -> dict:
    """Merge Layer 1 and Layer 2 results into the canonical audit JSON shape."""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    if layer_2 is None:
        layer_2_block = {
            "overall": "skipped",
            "scores": {},
        }
    else:
        layer_2_block = layer_2["layer_2"]

    # Collect all flagged claims for quick human triage — both Layer 1 anchor
    # failures and Layer 2 UNSUPPORTED/CONTRADICTED verdicts.
    flagged: list[dict] = []
    for err in layer_1["anchors_not_found_in_pdf"]:
        flagged.append({"layer": 1, "kind": "anchor_not_in_pdf", "detail": err})
    for err in layer_1["anchors_missing"]:
        flagged.append({"layer": 1, "kind": "anchor_missing", "detail": err})
    if layer_2 is not None:
        for field, v in layer_2_block.get("scores", {}).items():
            if v.get("verdict") in {"UNSUPPORTED", "CONTRADICTED"}:
                flagged.append(
                    {
                        "layer": 2,
                        "kind": v["verdict"].lower(),
                        "field": field,
                        "detail": v.get("note", ""),
                    }
                )

    overall = "pass"
    if layer_1["overall"] == "fail":
        overall = "fail"
    elif layer_2 is not None and layer_2_block.get("overall") == "fail":
        overall = "fail"

    if claims is not None and layer_2 is None:
        raise ValueError("claims evidence requires the holistic Layer 2 verdict")
    context = dict(audit_context or {})
    readers = []
    if layer_2 is not None:
        provenance = layer_2.get("provenance") or {}
        readers.append({
            "model": provenance.get("auditor_model", auditor_model),
            "dispatch_mode": provenance.get("dispatch_mode", "not_recorded"),
            "pass": "layer-2",
        })
    if claims is not None:
        provenance = claims["provenance"]
        readers.append({
            "model": provenance["auditor_model"],
            "dispatch_mode": provenance["dispatch_mode"],
            "pass": CLAIMS_PASS,
        })
    context["readers"] = readers
    writers = {
        "extraction_model": (fm or {}).get("extraction_model"),
        "augmented_model": (fm or {}).get("augmented_model"),
    }
    if writer_models is not None:
        unknown = set(writer_models) - {"extraction_model", "augmented_model", "repair_model"}
        if unknown:
            raise ValueError(f"unknown writer model keys: {sorted(unknown)}")
        writers.update(writer_models)
    if repair_model is not None:
        writers["repair_model"] = repair_model
    for key, model in writers.items():
        if model is not None and (not isinstance(model, str) or not model.strip()):
            raise ValueError(f"writer model {key!r} must be a nonempty string or null")
    context["writer_models"] = writers

    report = {
        "paper_id": paper_id,
        "audit_version": AUDIT_VERSION,
        "audited_at": now,
        "auditor_model": auditor_model if layer_2 is not None else "not_recorded",
        "rubric_version": rubric_version,
        "input_hashes": {
            "note_sha256": note_sha256,
            "text_sha256": text_sha256,
        },
        "audit_context": context,
        "layer_1": layer_1,
        "layer_2": layer_2_block,
        "layer_2_provenance": (layer_2 or {}).get("provenance"),
        "overall": overall,
        "flagged_claims": flagged,
        "parse_warnings": (layer_2 or {}).get("parse_warnings", []),
    }
    if claims is not None:
        table = claims["claims"]
        report["layer_2_claims"] = table
        report["layer_2_claims_provenance"] = claims["provenance"]
        report["layer_2_claims_summary"] = {
            "claims_total": len(table),
            "supported": sum(row["status"] == "SUPPORTED" for row in table),
            "unverified": sum(row["status"] == "UNVERIFIED" for row in table),
            "contradicted": sum(row["status"] == "CONTRADICTED" for row in table),
        }
    return report


def write_audit_report(paper_id: str, report: dict) -> Path:
    AUDITS_DIR.mkdir(parents=True, exist_ok=True)
    path = AUDITS_DIR / f"{paper_id}.audit.json"
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def write_flag_reason(paper_id: str, report: dict) -> Path:
    FLAGGED_DIR.mkdir(parents=True, exist_ok=True)
    path = FLAGGED_DIR / f"{paper_id}.reason.txt"
    lines: list[str] = []
    lines.append(f"AUDIT FAILED — {paper_id}")
    lines.append(f"audited_at: {report['audited_at']}")
    lines.append(f"auditor_model: {report['auditor_model']}")
    lines.append("")
    lines.append(f"Layer 1 ({report['layer_1']['overall']}): "
                 f"{report['layer_1']['anchors_checked']} anchors checked")
    for err in report["layer_1"].get("anchors_missing", []):
        lines.append(f"  - missing: {err}")
    for err in report["layer_1"].get("anchors_not_found_in_pdf", []):
        lines.append(f"  - fabricated: {err}")
    for err in report["layer_1"].get("other_errors", []):
        lines.append(f"  - other: {err}")
    lines.append("")
    l2 = report["layer_2"]
    lines.append(f"Layer 2 ({l2.get('overall', 'skipped')}):")
    for field, v in (l2.get("scores") or {}).items():
        if v.get("verdict") in {"UNSUPPORTED", "CONTRADICTED", "PARTIAL"}:
            lines.append(
                f"  - {field}: {v['verdict']} ({v.get('confidence', '?')}) "
                f"— {v.get('note', '')}"
            )
    lines.append("")
    lines.append("See the full audit report at:")
    lines.append(f"  incoming/_audits/{paper_id}.audit.json")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# --- main --------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Two-layer faithfulness audit for a Synapse note.",
    )
    parser.add_argument("note", type=Path, help="path to notes/<paper_id>.md")
    parser.add_argument("--flag", action="store_true",
                        help="on fail, write incoming/_flagged/<id>.reason.txt")
    parser.add_argument("--dry-run", action="store_true",
                        help="compute audit but do not write JSON report or flag sidecar")
    parser.add_argument("--skip-layer-2", action="store_true",
                        help="run Layer 1 only; no subagent dispatch")
    prompts = parser.add_mutually_exclusive_group()
    prompts.add_argument("--prompt-only", action="store_true",
                         help="print the Layer 2 prompt to stdout and exit")
    prompts.add_argument("--claims-prompt-only", action="store_true",
                         help="print the claims task with the same fitted PDF and exit")
    parser.add_argument("--layer-2-json", type=Path, default=None,
                        help="read Layer 2 verdict from this JSON file instead of dispatching")
    parser.add_argument("--claims-json", type=Path, default=None,
                        help="read claims-v1 evidence alongside --layer-2-json")
    parser.add_argument("--repair-model", default=None,
                        help="record a repair writer model supplied from the parent ledger")
    parser.add_argument("--force-layer-2", action="store_true",
                        help="run Layer 2 even if Layer 1 failed (debugging only)")
    parser.add_argument("--auditor-model", default=DEFAULT_AUDITOR_MODEL,
                        help="legacy CLI model override; Codex reader models come from external verdicts")
    args = parser.parse_args()
    if args.claims_json is not None and (
        args.layer_2_json is None or args.skip_layer_2
        or args.prompt_only or args.claims_prompt_only
    ):
        parser.error("--claims-json requires --layer-2-json and cannot be combined with skip/prompt-only modes")
    if args.repair_model is not None and not args.repair_model.strip():
        parser.error("--repair-model must be a nonempty model name")

    note_path = args.note.resolve()
    try:
        fm, body, _ = load_note(note_path)
        note_raw = note_path.read_text(encoding="utf-8")
    except Exception as exc:
        print(f"ERROR loading note: {exc}", file=sys.stderr)
        return 2

    paper_id = fm.get("id", args.note.stem)
    paper_type = fm.get("paper_type", "")
    prose_fields = prose_fields_for(fm.get("extraction_version"))
    note_digest = sha256_text(note_raw)
    text_digest: str | None = None
    audit_context: dict | None = None

    # --prompt-only: build the prompt, print it, exit. No Layer 1 run.
    if args.prompt_only or args.claims_prompt_only:
        try:
            pdf_text = load_pdf_text(fm)
            rubric_text = load_claims_task() if args.claims_prompt_only else load_rubric()
        except Exception as exc:
            print(f"ERROR preparing prompt: {exc}", file=sys.stderr)
            return 2
        print(
            build_auditor_prompt(
                paper_id,
                paper_type,
                body,
                pdf_text,
                rubric_text,
                anchors=anchor_quotes(fm),
            )
        )
        return 0

    # Layer 1.
    layer_1 = run_layer_1(fm)
    print(f"Layer 1: {layer_1['overall']} "
          f"({layer_1['anchors_checked']} anchors checked)")
    for err in layer_1["anchors_missing"]:
        print(f"  - missing: {err}")
    for err in layer_1["anchors_not_found_in_pdf"]:
        print(f"  - fabricated: {err}")
    for err in layer_1["other_errors"]:
        print(f"  - other: {err}")

    layer_2_result: dict | None = None
    claims_result: dict | None = None
    effective_auditor_model = args.auditor_model

    # Short-circuit: skip Layer 2 if Layer 1 failed (unless --force-layer-2)
    if layer_1["overall"] == "fail" and not args.force_layer_2:
        if args.claims_json is not None:
            print("ERROR: Layer 1 failed; claims evidence was not consumed. "
                  "Use --force-layer-2 for explicit debugging assembly.", file=sys.stderr)
            return 2
        print("Layer 2: skipped (Layer 1 failed; use --force-layer-2 to override)")
    elif args.skip_layer_2:
        print("Layer 2: skipped (--skip-layer-2)")
    elif args.layer_2_json is not None:
        # External verdict path — the calling agent already dispatched the Task
        # tool and wrote the result to disk. We read and validate it.
        try:
            pdf_text = load_pdf_text(fm)
            text_digest = sha256_text(pdf_text)
            fitted_pdf_text, audit_context = fit_pdf_text_for_audit(
                pdf_text, anchors=anchor_quotes(fm)
            )
            expected_provenance = {
                "paper_id": paper_id,
                "note_sha256": note_digest,
                "text_sha256": text_digest,
                "rubric_version": RUBRIC_VERSION,
            }
            raw = args.layer_2_json.read_text(encoding="utf-8")
            layer_2_result = parse_auditor_response(
                raw,
                expected_provenance=expected_provenance,
                require_provenance=True,
                prose_fields=prose_fields,
            )
            if args.claims_json is not None:
                claims_result = parse_claims_response(
                    args.claims_json.read_text(encoding="utf-8"),
                    expected_provenance=expected_provenance,
                    note_body=body,
                    pdf_text=pdf_text,
                    fitted_pdf_text=fitted_pdf_text,
                    prose_fields=prose_fields,
                )
            effective_auditor_model = (
                layer_2_result.get("provenance", {}).get("auditor_model")
                or args.auditor_model
            )
            print(f"Layer 2: {layer_2_result['layer_2']['overall']} "
                  f"(external verdict from {args.layer_2_json})")
        except Exception as exc:
            print(f"ERROR reading external Layer 2 verdict: {exc}", file=sys.stderr)
            return 2
    else:
        # Default path: shell out to the `claude` CLI for a fresh-context audit.
        try:
            pdf_text = load_pdf_text(fm)
            text_digest = sha256_text(pdf_text)
            rubric_text = load_rubric()
            prompt, audit_context = build_auditor_prompt_and_context(
                paper_id,
                paper_type,
                body,
                pdf_text,
                rubric_text,
                anchors=anchor_quotes(fm),
            )
            raw = dispatch_auditor_via_cli(prompt, args.auditor_model)
            layer_2_result = parse_auditor_response(raw, prose_fields=prose_fields)
            print(f"Layer 2: {layer_2_result['layer_2']['overall']}")
            for field, v in layer_2_result["layer_2"].get("scores", {}).items():
                marker = "  "
                if v.get("verdict") in {"UNSUPPORTED", "CONTRADICTED"}:
                    marker = "!!"
                elif v.get("verdict") == "PARTIAL":
                    marker = " ~"
                print(f"{marker} {field}: {v.get('verdict')} ({v.get('confidence')})")
        except Exception as exc:
            print(f"ERROR during Layer 2 dispatch: {exc}", file=sys.stderr)
            return 2

    # Assemble and (optionally) write.
    report = combine_audit_result(
        paper_id=paper_id,
        layer_1=layer_1,
        layer_2=layer_2_result,
        auditor_model=effective_auditor_model,
        note_sha256=note_digest,
        text_sha256=text_digest,
        audit_context=audit_context,
        claims=claims_result,
        fm=fm,
        repair_model=args.repair_model,
    )

    if not args.dry_run:
        path = write_audit_report(paper_id, report)
        print(f"audit report: {path.relative_to(SYNAPSE_ROOT)}")

    if report["overall"] == "fail":
        if args.flag and not args.dry_run:
            reason_path = write_flag_reason(paper_id, report)
            print(f"flagged: {reason_path.relative_to(SYNAPSE_ROOT)}")
        print(f"OVERALL: FAIL ({len(report['flagged_claims'])} flagged claims)")
        return 1

    print("OVERALL: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
