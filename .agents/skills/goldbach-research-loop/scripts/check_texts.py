# -*- coding: utf-8 -*-
"""Validate the bilingual text blocks of a batch before publishing.

Standard library only, and write-free: the report goes to stdout and nothing
is created on disk.  Redirect stdout into a file under your own working
directory if you want to keep it.

The rules encoded here are the ones a published batch actually has to satisfy;
they are explained in references/statement-and-text-rules.md.  Breaking any
hard rule means the text must be rewritten, because the desk validates the
statement string and the texts are read by people who cannot see your notes.

Usage:
  python check_texts.py --tasks <tasks.json>  # check embedded bilingual fields
  python check_texts.py --tasks <tasks.json> --texts <texts.py>
  python check_texts.py --tasks <tasks.json> --texts-json <texts.json>

`tasks.json` is a list of objects with at least an `id` field.  `texts.py`
defines a module-level dict TEXTS keyed by task id; `texts.json` is the same
mapping as JSON.

Exit code 0 when there are no hard problems, 1 otherwise.
"""
import argparse
import importlib.util
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from desk_response import emit  # noqa: E402

FIELDS = ("plain_zh", "plain_en", "brief_zh", "brief_en")

QUOTES = "\"'\u201c\u201d\u2018\u2019"
BAD_TOKENS = ["本轮", "上一轮", "清单", "this round", "the tier list",
              "the task list", "the roster"]
# Flag staging-list references without blocking mathematical terms such as
# "the list edge-coloring conjecture" or "the list chromatic index".
STAGING_LIST_RE = re.compile(
    r"\b(?:in|from|on|of)\s+the\s+list\b"
    r"|\bthe\s+list\b(?!\s*(?:edge[- ]?colou?r|chromatic|colou?r|size|length|assignment|version|of\s+colou?r))",
    re.IGNORECASE,
)
LABEL_RE = re.compile(r"(?<![A-Za-z])(?:doi|arxiv)(?![A-Za-z])", re.IGNORECASE)
LEAN_RE = re.compile(
    r"(?:\bFinset\.\w+\b|\bFintype\.\w+\b|\bSimpleGraph\.\w+\b|\bNat\.card\b"
    r"|\bby\s+classical\s+exact\b|\bsorry\b"
    r"|\b[A-Z][a-z]+[A-Z][a-z]+[A-Z0-9][A-Za-z0-9_]*\b"
    r"|\b[A-Z][a-z]+[A-Z][a-z]+\s+[a-z]\s+[a-z](?:\s+[A-Z])?\b)"
)
SCORING_LEAK_RE = re.compile(
    r"(?:评分仅针对|仅按[^，。；]{0,16}评分|scored\s+strictly\s+on"
    r"|\bpoints_base\b|\bresearch_theorem\b|\bresearch_open\b"
    r"|\bmathlib_provable\b|\brubric_codes\b)",
    re.IGNORECASE,
)
IDENT_RE = re.compile(r"(10\.\d{4,9}/|\b\d{4}\.\d{4,5}\b)")
PREFIX_RE = re.compile(r"^\s*(【难度：|\[Difficulty:)")

# Soft guidance only: the desk does not reject on length, but text outside
# these ranges usually means the wrong content ended up in the wrong field.
LEN = {"plain_zh": (150, 400), "plain_en": (150, 650),
       "brief_zh": (200, 500), "brief_en": (200, 650)}


TIERS = {"simple": ("简单", "simple"), "medium": ("中等", "medium"),
         "hard": ("困难", "hard"), "research": ("研究级", "research-level")}
MAX_STATEMENT_BYTES = 8000


def check_statement(statement):
    if not isinstance(statement, str) or not statement.strip():
        raise ValueError("missing Lean statement")
    size = len(statement.encode("utf-8"))
    if size > MAX_STATEMENT_BYTES:
        raise ValueError(f"statement is {size} UTF-8 bytes (limit {MAX_STATEMENT_BYTES})")


def prefixes(tier):
    if tier not in TIERS:
        raise ValueError("unknown difficulty tier")
    zh, en = TIERS[tier]
    return {"zh": f"【难度：{zh}】", "en": f"[Difficulty: {en}] "}


def extract_texts(task, *, published=False):
    """Return the four author fields and any matched pair of difficulty labels."""
    values = {}
    for key, short in (("plain_statement", "plain"), ("brief", "brief")):
        block = task.get(key)
        if (not isinstance(block, dict) or set(block) != {"zh", "en"}
                or not all(isinstance(v, str) for v in block.values())):
            raise ValueError(f"expected exactly zh and en for {key}")
        values.update({short + "_" + lang: v for lang, v in block.items()})
    for tier in TIERS:
        labels = prefixes(tier)
        if all(values["plain_" + k].startswith(v) for k, v in labels.items()):
            if task.get("tier", tier) != tier:
                raise ValueError("difficulty mismatch")
            for k, v in labels.items():
                values["plain_" + k] = values["plain_" + k][len(v):]
            return values, tier
    if published or any(PREFIX_RE.match(s) for s in values.values()):
        raise ValueError("missing or inconsistent difficulty prefixes")
    return values, None


def inspect_texts(v):
    probs, soft = [], []
    if sorted(v) != sorted(FIELDS):
        probs.append("field set is %s, expected %s" % (sorted(v), sorted(FIELDS)))
    for f in FIELDS:
        s = v.get(f)
        if not isinstance(s, str) or not s.strip():
            probs.append("%s is not a non-empty string" % f)
            continue
        if any(c in s for c in QUOTES):
            probs.append("%s contains a quote character" % f)
        if PREFIX_RE.match(s):
            probs.append("%s carries a difficulty prefix (the publisher adds it)" % f)
        low = s.lower()
        for tok in BAD_TOKENS:
            if tok in low:
                probs.append("%s contains the banned token %r" % (f, tok))
        if STAGING_LIST_RE.search(s):
            probs.append("%s contains a staging-list reference ('the list')" % f)
        if LEAN_RE.search(s):
            probs.append("%s contains Lean syntax or tactic keyword" % f)
        if f in ("brief_zh", "brief_en") and SCORING_LEAK_RE.search(s):
            probs.append("%s leaks internal scoring rationale or metadata" % f)
        if IDENT_RE.search(s) or LABEL_RE.search(s):
            probs.append("%s contains a literature identifier (DOI / arXiv id)" % f)
        lo, hi = LEN[f]
        if not (lo <= len(s) <= hi):
            soft.append("%s length %d outside %d..%d" % (f, len(s), lo, hi))
    return probs, soft


def load_texts(path):
    if path.lower().endswith(".json"):
        with open(path, encoding="utf-8-sig") as fh:
            return json.load(fh)
    spec = importlib.util.spec_from_file_location("_texts", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.TEXTS


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tasks", required=True)
    source = ap.add_mutually_exclusive_group()
    source.add_argument("--texts", help="trusted local Python TEXTS mapping or JSON")
    source.add_argument("--texts-json", help="independent JSON mapping to compare with the embedded fields")
    ap.add_argument("--out", help="save a new UTF-8 report file without overwriting")
    a = ap.parse_args()

    src = a.texts or a.texts_json
    if a.texts_json and not a.texts_json.lower().endswith(".json"):
        ap.error("--texts-json expects a JSON file")

    out_lines = []

    def out(line):
        out_lines.append(line)

    with open(a.tasks, encoding="utf-8-sig") as fh:
        tasks = json.load(fh)
    if isinstance(tasks, dict):
        tasks = tasks.get("tasks", [tasks])
    if not isinstance(tasks, list) or not tasks or any(
            not isinstance(t, dict) or not isinstance(t.get("id"), str) or not t["id"].strip() for t in tasks):
        out("[HARD] expected a nonempty task list with IDs")
        emit("\n".join(out_lines), a.out)
        return 1
    ids = [t["id"] for t in tasks]
    task_map = {t["id"]: t for t in tasks}
    try:
        texts = load_texts(src) if src else {tid: extract_texts(task)[0] for tid, task in task_map.items()}
    except (ValueError, OSError) as exc:
        out("[HARD] " + str(exc))
        emit("\n".join(out_lines), a.out)
        return 1
    if not src:
        out("Checking embedded bilingual fields only. No separate author mapping compared.")
    if len(task_map) != len(ids) or not isinstance(texts, dict):
        out("[HARD] duplicate task ID or invalid text mapping")
        emit("\n".join(out_lines), a.out)
        return 1

    hard = 0
    missing = [i for i in ids if i not in texts]
    extra = [i for i in texts if i not in task_map]
    if missing:
        hard += 1
        out("[MISSING] %d task id(s) have no text: %s" % (len(missing), missing[:10]))
    if extra:
        hard += 1
        out("[EXTRA] %d text key(s) are not task ids: %s" % (len(extra), extra[:10]))

    for f in FIELDS:
        ls = [len(v[f]) for v in texts.values()
              if isinstance(v, dict) and isinstance(v.get(f), str)]
        if ls:
            out("  %-9s len %d..%d over %d entries" % (f, min(ls), max(ls), len(ls)))

    for tid in ids:
        if tid not in texts:
            continue
        v = texts[tid]
        if not isinstance(v, dict):
            out("[HARD] %s: expected an object with four text fields" % tid)
            hard += 1
            continue
        probs, soft = inspect_texts(v)
        task = task_map[tid]
        try:
            if "statement" in task:
                check_statement(task["statement"])
            if "plain_statement" in task or "brief" in task:
                actual, _ = extract_texts(task)
                if actual != v:
                    probs.append("actual task text differs from checked author text")
        except ValueError as exc:
            probs.append(str(exc))
        if probs:
            hard += 1
            out("[HARD] %s: %s" % (tid, "; ".join(probs)))
        if soft:
            out("[soft] %s: %s" % (tid, "; ".join(soft)))

    out("--- tasks %d, texts %d, hard problems %d" % (len(ids), len(texts), hard))
    emit("\n".join(out_lines), a.out)
    return 1 if hard else 0


if __name__ == "__main__":
    from desk_response import utf8_output

    utf8_output()
    sys.exit(main())
