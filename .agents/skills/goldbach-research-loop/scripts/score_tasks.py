# -*- coding: utf-8 -*-
"""Deterministic initial-score (points_base) calculator and quantifier auditor.

Standard library only. Print to stdout by default. Use --out for a new UTF-8
file in your round directory. Existing evidence files are never overwritten.

The five-component 1..150 integer rubric encoded here is documented in
references/task-scoring-rubric.md.

Usage:
  python score_tasks.py --tasks <tasks.json>
  python score_tasks.py --tasks <tasks.json> --format report
  python score_tasks.py --tasks <tasks.json> --format json
  python score_tasks.py --tasks <tasks.json> --format payload
  python score_tasks.py --tasks <tasks.json> --format batch --out batch.json
  python score_tasks.py --tasks <tasks.json> --format md

Modes:
  report   Human-readable tier summary, per-task breakdown, and trap check.
  json     Full task list enriched with `points_base` and `scoring_breakdown`.
  payload  Public fields only, with a checked score and one difficulty prefix.
  batch    A single desk-scoped request for the release gate and both clients.
  md       Markdown scoring report (sub-tier summary + task-by-task table).

Accepts a JSON task array, one object or {"tasks": [...]}, UTF-8 with optional BOM.
Code 1 denotes a Q0 / syntactic precedence flag. Invalid data returns 2.
Only a clean batch with nonempty Lean statements can emit a payload.
Numeric checks alone cannot verify implication bypasses or prove a task.
"""
import argparse
from graphlib import TopologicalSorter, CycleError
from collections import Counter, defaultdict
import json
import math
import statistics
import sys

sys.dont_write_bytecode = True          # keep the skill directory clean

from desk_response import emit
from task_contract import (BANDS, check_target, project, validate_dependencies, validate_row,
                           verify_external, scan_precedence_trap)

MACHINERY_PTS = {
    "simple": {"M0": 0, "M1": 0, "M2": 1, "M3": 1, "M4": 1},
    "medium": {"M0": 0, "M1": 1, "M2": 2, "M3": 2, "M4": 2},
    "hard": {"M0": 0, "M1": 3, "M2": 7, "M3": 10, "M4": 10},
    "research_theorem": {"M0": 0, "M1": 7, "M2": 15, "M3": 24, "M4": 24},
    "research_open": {"M0": 0, "M1": 10, "M2": 22, "M3": 38, "M4": 58},
}

RIGIDITY_PTS = {
    "simple": {"Q0": 0, "Q1": 0, "Q2": 0},
    "medium": {"Q0": 0, "Q1": 0, "Q2": 1},
    "hard": {"Q0": 0, "Q1": 0, "Q2": 3},
    "research_theorem": {"Q0": 0, "Q1": 0, "Q2": 6},
    "research_open": {"Q0": 0, "Q1": 0, "Q2": 14},
}

ROLE_PTS = {
    "simple": {"G0": 0, "G1": 0, "G2": 0},
    "medium": {"G0": 0, "G1": 1, "G2": 2},
    "hard": {"G0": 0, "G1": 1, "G2": 2},
    "research_theorem": {"G0": 0, "G1": 3, "G2": 6},
    "research_open": {"G0": 0, "G1": 6, "G2": 12},
}

VERIF_PTS = {
    "simple": {"V0": 0, "V1": 0},
    "medium": {"V0": 0, "V1": 1},
    "hard": {"V0": 0, "V1": 1},
    "research_theorem": {"V0": 0, "V1": 3},
    "research_open": {"V0": 0, "V1": 6},
}


def infer_tier(t):
    if t.get("tier") in ("simple", "medium", "hard", "research"):
        return t["tier"]
    ps = t.get("plain_statement") or {}
    zh, en = ps.get("zh", ""), ps.get("en", "").lower()
    if "研究级" in zh or "research-level" in en:
        return "research"
    if "困难" in zh or "[difficulty: hard]" in en:
        return "hard"
    if "中等" in zh or "[difficulty: medium]" in en:
        return "medium"
    return "simple"


def infer_status_kind(t, tier):
    sk = t.get("status_kind", "")
    if sk in ("open_conjecture", "literature_theorem", "frontier_theorem", "mathlib_provable"):
        return "literature_theorem" if sk == "frontier_theorem" else sk
    role = t.get("role")
    if role == "target":
        return "open_conjecture"
    if role in ("lemma", "endpoint", "conditional"):
        return "literature_theorem" if tier == "research" else "mathlib_provable"
    bz = ((t.get("brief") or {}).get("zh") or "")
    be = ((t.get("brief") or {}).get("en") or "").lower()
    if ("open conjecture" in be or "开放猜想" in bz or "开放问题" in bz
            or "not known to be true" in be):
        return "open_conjecture"
    if tier == "research":
        return "literature_theorem"
    return "mathlib_provable"


def infer_subtier(tier, status_kind):
    if tier != "research":
        return tier
    return "research_open" if status_kind == "open_conjecture" else "research_theorem"


def infer_codes(t, subtier, in_deg, out_deg, depth):
    ov = t.get("rubric_codes") or {}
    stmt = t.get("statement") or ""
    be = ((t.get("brief") or {}).get("en") or "").lower()
    pe = ((t.get("plain_statement") or {}).get("en") or "").lower()

    has_trap = scan_precedence_trap(stmt)
    if has_trap:
        q_code = "Q0"
    else:
        # A variable name or an iff is not evidence that the bound is sharp.
        q_code = ov.get("Q", "Q1")

    if in_deg + out_deg >= 2 or depth >= 2:
        g_code = "G2"
    elif in_deg + out_deg == 1:
        g_code = "G1"
    else:
        g_code = "G0"

    # A word such as "unverified" does not establish a proof route.
    # Award verification credit only on an explicit assessment.
    v_code = ov.get("V", "V0")

    if "M" in ov:
        m_code = ov["M"]
    elif subtier == "simple":
        if any(tok in stmt for tok in (
            "Polynomial", "Matrix", "Zsqrtd", "GaussianInt", "QuadraticAlgebra"
        )):
            m_code = "M2"
        elif "∀" in stmt or "↔" in stmt:
            m_code = "M1"
        else:
            m_code = "M0"
    elif subtier == "medium":
        if any(tok in stmt for tok in (
            "MvPolynomial", "QuadraticAlgebra", "Polynomial", "Zsqrtd", "PowerSeries"
        )):
            m_code = "M2"
        elif "decision procedures" in be:
            m_code = "M0"
        else:
            m_code = "M1"
    elif subtier == "hard":
        if "PowerSeries" in stmt or "(1 : ℝ) / 3" in stmt:
            m_code = "M3"
        elif (
            "AddCommGroup" in stmt
            or "MvPolynomial" in stmt
            or ("Matrix" in stmt and "↔" in stmt)
            or ("Zsqrtd" in stmt and ("Coprime" in stmt or "Odd p.re" in stmt))
        ):
            m_code = "M2"
        else:
            m_code = "M1"
    elif subtier == "research_theorem":
        if any(kw in be for kw in (
            "dirichlet", "analytic", "prime-chain", "infinite collision-free"
        )):
            m_code = "M3"
        elif any(tok in stmt for tok in ("MvPolynomial", "Polynomial", "Matrix")):
            m_code = "M2"
        else:
            m_code = "M1"
    else:
        flagship_signals = (
            "implies binary goldbach",
            "strictly implies binary goldbach",
            "bunyakovsky",
            "landau",
            "m^2 + m + 1",
            "boundary polynomials x^2 + x +",
            "divisibility by 1 + i as the sole global constraint",
            "allowing all six sextants",
            "waring-goldbach asymptotic theorem",
            "romanoff",
        )
        m3_signals = (
            "minor-arc",
            "circle-method",
            "beyond current",
            "hecke",
            "narrow class number",
            "rademacher-mitsui",
            "rademacher and mitsui",
            "positive-quadrant binary goldbach",
        )
        if any(sig in be or sig in pe for sig in flagship_signals):
            m_code = "M4"
        elif any(kw in be for kw in m3_signals):
            m_code = "M3"
        else:
            m_code = "M2"

    return m_code, q_code, g_code, v_code, has_trap


def round_score(val):
    return max(1, int(round(val)))


def score_batch(tasks, dependencies=None):
    by_id = {t["id"]: t for t in tasks}
    proved_ext = {
        key for key, row in (dependencies.items() if isinstance(dependencies, dict) else ())
        if isinstance(row, dict) and row.get("id", key) == key and row.get("status") == "proved"
    }
    out_deg = Counter()
    for t in tasks:
        for d in t.get("depends_on") or []:
            if d in by_id:
                out_deg[d] += 1

    depth_map = {}

    graph = {key: [d for d in (row.get("depends_on") or []) if d in by_id]
             for key, row in by_id.items()}
    try:
        for key in TopologicalSorter(graph).static_order():
            ext_base = 1 if any(d in proved_ext for d in (by_id[key].get("depends_on") or []) if d not in by_id) else 0
            depth_map[key] = max((depth_map[d] + 1 for d in graph[key]), default=ext_base)
    except CycleError as exc:
        raise ValueError("dependency cycle in the scoring batch") from exc

    scored = []
    for t in tasks:
        tid = t["id"]
        tier = infer_tier(t)
        sk = infer_status_kind(t, tier)
        subtier = infer_subtier(tier, sk)
        b_min, b_max, b_base = BANDS[subtier]
        local_ind = sum(d in by_id for d in t.get("depends_on") or [])
        ext_ind = sum(d in proved_ext for d in (t.get("depends_on") or []) if d not in by_id)
        ind = local_ind + ext_ind
        outd = out_deg[tid]
        dep_d = depth_map[tid]

        m_code, q_code, g_code, v_code, has_trap = infer_codes(
            t, subtier, ind, outd, dep_d
        )
        m_pts = MACHINERY_PTS[subtier][m_code]
        q_pts = RIGIDITY_PTS[subtier][q_code]
        g_pts = ROLE_PTS[subtier][g_code]
        v_pts = VERIF_PTS[subtier][v_code]
        r_pen = 0.5 if q_code == "Q0" else 1.0

        raw = b_base + m_pts + q_pts + g_pts + v_pts
        final_pts = max(b_min, min(b_max, round_score(raw * r_pen)))

        rec = dict(t)
        rec["points_base"] = final_pts
        g_detail = {"in_degree": ind, "out_degree": outd, "depth": dep_d}
        if ext_ind:
            g_detail["external_in_degree"] = ext_ind
        rec["scoring_breakdown"] = {
            "subtier": subtier,
            "band": [b_min, b_max],
            "base": b_base,
            "M": [m_code, m_pts],
            "Q": [q_code, q_pts],
            "G": [g_code, g_pts, g_detail],
            "V": [v_code, v_pts],
            "penalty_factor": r_pen,
            "raw_unclamped": raw,
            "points_base": final_pts,
            "precedence_trap": has_trap,
        }
        scored.append(rec)
    return scored


def render_report(scored):
    defects = [
        t["id"]
        for t in scored
        if t["scoring_breakdown"]["precedence_trap"]
        or t["scoring_breakdown"]["Q"][0] == "Q0"
    ]
    total_pts = sum(t["points_base"] for t in scored)
    lines = [
        "Scored %d task(s) | total points_base = %d | Q0/trap defects = %d"
        % (len(scored), total_pts, len(defects))
    ]
    for st in ("simple", "medium", "hard", "research_theorem", "research_open"):
        vals = [t["points_base"] for t in scored if t["scoring_breakdown"]["subtier"] == st]
        if vals:
            lines.append(
                "  %-18s count=%2d  range=%d..%d  median=%.1f  mean=%.1f  sum=%d"
                % (st, len(vals), min(vals), max(vals),
                   statistics.median(vals), statistics.mean(vals), sum(vals))
            )
    lines.append("")
    for idx, t in enumerate(scored, 1):
        sb = t["scoring_breakdown"]
        flag = " [DEFECT:Q0]" if (sb["precedence_trap"] or sb["Q"][0] == "Q0") else ""
        lines.append(
            "%02d  %-58s  %-16s  B=%2d M=%s(+%2d) Q=%s(+%2d) G=%s(+%2d) V=%s(+%d) => %3d%s"
            % (idx, t["id"], sb["subtier"], sb["base"],
               sb["M"][0], sb["M"][1], sb["Q"][0], sb["Q"][1],
               sb["G"][0], sb["G"][1], sb["V"][0], sb["V"][1],
               t["points_base"], flag)
        )
    return "\n".join(lines)


def render_markdown(scored):
    by_sub = defaultdict(list)
    for t in scored:
        by_sub[t["scoring_breakdown"]["subtier"]].append(t["points_base"])

    points = [t["points_base"] for t in scored]
    flags = [t["id"] for t in scored if t["scoring_breakdown"]["precedence_trap"]
             or t["scoring_breakdown"]["Q"][0] == "Q0"]
    lines = [
        "# Goldbach Task Initial-Score (`points_base`) Report",
        "",
        "## Summary by Sub-Tier",
        "",
        "Tasks %d | Total %d | Median %.1f | Q0 / precedence flags %d"
        % (len(points), sum(points), statistics.median(points), len(flags)),
        ("Review required for " + ", ".join(flags)) if flags else "",
        "",
        "| Sub-Tier | Count | Min | Median | Mean | Max | Total Points |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for st in ("simple", "medium", "hard", "research_theorem", "research_open"):
        arr = sorted(by_sub.get(st, []))
        if not arr:
            continue
        lines.append(
            "| `%s` | %d | %d | %.1f | %.1f | %d | %d |"
            % (st, len(arr), arr[0], statistics.median(arr),
               statistics.mean(arr), arr[-1], sum(arr))
        )
    lines.extend([
        "",
        "## Task-by-Task Scoring Table",
        "",
        "| # | Task ID | Sub-Tier | Base | M | Q | G | V | `points_base` |",
        "| :---: | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
    ])
    for idx, t in enumerate(scored, 1):
        sb = t["scoring_breakdown"]
        lines.append(
            "| %02d | `%s` | `%s` | %d | `%s` (+%d) | `%s` (+%d) | `%s` (+%d) | `%s` (+%d) | **%d** |"
            % (idx, t["id"], sb["subtier"], sb["base"],
               sb["M"][0], sb["M"][1], sb["Q"][0], sb["Q"][1],
               sb["G"][0], sb["G"][1], sb["V"][0], sb["V"][1],
               t["points_base"])
        )
    return "\n".join(lines)


def strip_for_payload(scored, dependencies=None):
    out = []
    for t in scored:
        tier, kind = t.get("tier"), t.get("status_kind")
        if tier not in ("simple", "medium", "hard", "research") or kind not in (
                "mathlib_provable", "literature_theorem", "frontier_theorem", "open_conjecture"):
            raise ValueError("payload needs explicit tier and status_kind for " + t["id"])
        if (kind == "mathlib_provable") != (tier != "research"):
            raise ValueError("inconsistent tier/status for " + t["id"])
        if (kind == "open_conjecture") != (t.get("role") == "target"):
            raise ValueError("inconsistent role/status for " + t["id"])
        clean = project(t, tier)
        if validate_row(clean) != infer_subtier(tier, kind):
            raise ValueError("inconsistent scoring band for " + t["id"])
        out.append(clean)
    validate_dependencies(out)
    external = {d for t in out for d in t.get("depends_on", [])} - {t["id"] for t in out}
    verify_external(external, dependencies)
    return out


def batch_envelope(rows):
    """Build exactly the body that both research publishers submit for one batch."""
    if not 1 <= len(rows) <= 10:
        raise ValueError("use 1..10 tasks per reviewed request, in dependency order")
    desk = rows[0].get("desk")
    if not desk or any(row.get("desk") != desk for row in rows):
        raise ValueError("all rows must name the same desk")
    positions = {row["id"]: i for i, row in enumerate(rows)}
    for i, row in enumerate(rows):
        if any(positions.get(dep, -1) >= i for dep in row.get("depends_on", [])):
            raise ValueError("place dependencies first for " + row["id"])
        check_target(row)
    return {"desk": desk, "tasks": rows}


def unique_object(items):
    obj = {}
    for key, val in items:
        if key in obj:
            raise ValueError("duplicate JSON key: " + key)
        obj[key] = val
    return obj


def reject_constant(text):
    raise ValueError("invalid JSON number: " + text)


def finite_float(text):
    value = float(text)
    if not math.isfinite(value):
        reject_constant(text)
    return value


def load_records(filename, *, payload=False):
    with open(filename, encoding="utf-8-sig") as stream:
        data = json.load(stream, object_pairs_hook=unique_object,
                         parse_constant=reject_constant, parse_float=finite_float)
    if isinstance(data, dict):
        if "tasks" in data:
            if set(data) - {"desk", "tasks"}:
                raise ValueError('only "desk" and "tasks" are allowed in the wrapper')
            if "desk" in data and (not isinstance(data["desk"], str) or not data["desk"].strip()):
                raise ValueError("invalid batch desk")
            data = data["tasks"]
        else:
            data = [data]
    if not isinstance(data, list) or not data:
        raise ValueError("expected a nonempty task list")
    seen = set()
    valid_codes = {"M": set(MACHINERY_PTS["hard"]), "Q": {"Q0","Q1","Q2"},
                   "G": {"G0","G1","G2"}, "V": {"V0","V1"}}
    for n, row in enumerate(data, 1):
        key = row.get("id") if isinstance(row, dict) else None
        if not isinstance(key, str) or not key.strip() or key in seen:
            raise ValueError("missing or repeated task ID at row %d" % n)
        seen.add(key)
        deps = row.get("depends_on", [])
        if not isinstance(deps, list) or not all(isinstance(d, str) and d for d in deps) or len(set(deps)) != len(deps):
            raise ValueError("invalid dependency list for " + key)
        for field in ("plain_statement", "brief"):
            block = row.get(field, {})
            if not isinstance(block, dict) or any(not isinstance(block.get(lang, ""), str) for lang in ("zh","en")):
                raise ValueError("expected bilingual " + field + " for " + key)
        if "tier" in row and row["tier"] not in ("simple","medium","hard","research"):
            raise ValueError("invalid display tier for " + key)
        if "status_kind" in row and row["status_kind"] not in ("mathlib_provable","literature_theorem","frontier_theorem","open_conjecture"):
            raise ValueError("invalid status kind for " + key)
        tier = infer_tier(row)
        if (infer_status_kind(row, tier) == "mathlib_provable") != (tier != "research"):
            raise ValueError("inconsistent tier and status kind for " + key)
        codes = row.get("rubric_codes", {})
        if not isinstance(codes, dict) or any(k not in valid_codes or not isinstance(v,str) or v not in valid_codes[k] for k,v in codes.items()):
            raise ValueError("invalid rubric code for " + key)
        sub = infer_subtier(tier, infer_status_kind(row, tier))
        ceiling = {"simple": 2, "medium": 2, "hard": 3,
                   "research_theorem": 3, "research_open": 4}[sub]
        if int(codes.get("M", "M0")[1]) > ceiling:
            raise ValueError("machinery code outside sub-tier for " + key)
        stmt = row.get("statement", "")
        if not isinstance(stmt, str) or (payload and not stmt.strip()):
            raise ValueError("missing or invalid statement for " + key)
    return data


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tasks", required=True, help="Input tasks JSON file")
    ap.add_argument("--dependencies", help="all-status JSON by ID for already proved external inputs")
    ap.add_argument(
        "--format",
        choices=("report", "json", "payload", "batch", "md"),
        default="report",
        help="Use batch for a complete reviewable request and payload for a bare task list",
    )
    ap.add_argument("--out", help="save a new UTF-8 file without overwriting")
    args = ap.parse_args()

    try:
        tasks = load_records(args.tasks, payload=args.format in ("payload", "batch"))
        snapshot = None
        if args.dependencies:
            with open(args.dependencies, encoding="utf-8-sig") as fh:
                snapshot = json.load(fh, object_pairs_hook=unique_object)
        scored = score_batch(tasks, dependencies=snapshot)
        if any("G" in row.get("rubric_codes", {}) for row in tasks):
            print("Ignoring manual G. Dependency credit is computed from the dependency graph.", file=sys.stderr)
    except (OSError, ValueError) as exc:
        ap.error(str(exc))
    defects = [
        t["id"]
        for t in scored
        if t["scoring_breakdown"]["precedence_trap"]
        or t["scoring_breakdown"]["Q"][0] == "Q0"
    ]

    if defects:
        print("Q0 / precedence flags: " + ", ".join(defects), file=sys.stderr)
        if args.format in ("payload", "batch"):
            return 1
    if args.format == "json":
        emit(json.dumps(scored, ensure_ascii=False, indent=2, allow_nan=False), args.out)
    elif args.format in ("payload", "batch"):
        try:
            payload = strip_for_payload(scored, snapshot)
            if args.format == "batch":
                payload = batch_envelope(payload)
        except (OSError, ValueError) as exc:
            ap.error(str(exc))
        emit(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False), args.out)
    elif args.format == "md":
        emit(render_markdown(scored), args.out)
    else:
        emit(render_report(scored), args.out)

    return 1 if defects else 0


if __name__ == "__main__":
    from desk_response import utf8_output

    utf8_output()
    sys.exit(main())
