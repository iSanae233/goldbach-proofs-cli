"""Public task projection and validation shared by both clients and the scorer."""
from functools import lru_cache
from graphlib import TopologicalSorter, CycleError
from hashlib import sha256
import re

from check_texts import check_statement, extract_texts, inspect_texts, prefixes


BANDS = {
    "simple": (1, 2, 1),
    "medium": (2, 8, 2),
    "hard": (8, 24, 8),
    "research_theorem": (26, 65, 26),
    "research_open": (60, 150, 60),
}

PUBLIC = {"id", "desk", "route_id", "module", "file", "statement", "imports", "program",
          "source", "depends_on", "role", "points_base", "plain_statement", "brief",
          "track", "parallel", "challenge_only", "visibility"}
ROLES = {"lemma", "endpoint", "conditional", "target"}


def scan_precedence_trap(stmt, *, strict=False):
    """Cheap structural screen. Only locked Lean can establish well-typedness."""
    text = stmt or ""
    try:
        body = mask_block_comments(text)
    except ValueError:
        if strict:
            raise
        body = re.sub(r"/\-.*?\-/", "", text, flags=re.S)
    body = re.sub(r"--[^\n]*", "", body)
    body = body.replace("<->", "↔").replace("->", "→")
    pairs = dict(zip("([{⟨", ")]}⟩"))
    stack = [(None, set())]
    i, n = 0, len(body)
    while i < n:
        ch = body[i]
        if ch in pairs:
            stack.append((pairs[ch], set()))
        elif ch in pairs.values():
            if strict and ch != stack[-1][0]:
                raise ValueError("mismatched Lean brackets")
            if len(stack) > 1:
                stack.pop()
        elif ch == ";" and len(stack) == 1:
            stack[0][1].clear()
        elif ch == "\n" and len(stack) == 1:
            if re.match(r"[ \t]*(?:let|have|exact|classical)\b", body[i + 1:]):
                stack[0][1].clear()
        elif ch in "→↔":
            stack[-1][1].add(ch)
            if len(stack[-1][1]) > 1:
                return True
        i += 1
    if strict and len(stack) != 1:
        raise ValueError("unclosed Lean brackets")
    return False


_MARKER = re.compile(r"(?m)^[ \t]*-- @@ (\S+)[ \t]*\r?$")
_PREAMBLE = r"(?:[ \t]*(?:(?:import|open|set_option|namespace|section)\b[^\r\n]*|--[^\r\n]*)?\r?\n)*"
_DECLARATION = re.compile(
    _PREAMBLE + r"[ \t]*(?:(?:theorem|lemma)\s+[^\s:]+|example)\s*:\s*"
    r"\((?P<goal>.+)\)\s*:=\s*(?:by\s+)?sorry\s*", re.DOTALL)


def mask_block_comments(text):
    """Keep character offsets, marker lines and newlines intact in the stub template."""
    if "/-" not in text and "-/" not in text:
        return text
    pieces, pos, depth, line_comment = [], 0, 0, False
    for match in re.finditer(r"--|/-|-/|\n", text):
        token = match[0]
        if token == "\n":
            line_comment = False
        elif line_comment:
            continue
        elif token == "--" and not depth:
            line_comment = True
        elif token == "/-":
            if not depth:
                start = match.start()
            depth += 1
        elif token == "-/":
            if not depth:
                raise ValueError("unmatched Lean comment delimiter")
            depth -= 1
            if not depth:
                pieces.append(text[pos:start])
                pos = match.end()
                pieces.append(re.sub(r"[^\r\n]", " ", text[start:pos]))
    if depth:
        raise ValueError("unterminated Lean block comment")
    return "".join(pieces) + text[pos:]


@lru_cache(maxsize=1)
def _stub_goals(raw):
    """Index one verified batch by its bytes, never by a mutable file path."""
    text = raw.decode("utf-8-sig")
    view = mask_block_comments(text)
    markers = list(_MARKER.finditer(view))
    if len(markers) != len(re.findall(r"(?m)^[ \t]*-- @@", view)):
        return {}
    if markers and not re.fullmatch(_PREAMBLE, view[:markers[0].start()]):
        return {}
    blocks = [(m[1], m.end()) for m in markers] or [(None, 0)]
    goals = {}
    for (key, start), end in zip(blocks, [m.start() for m in markers[1:]] + [len(text)]):
        match = _DECLARATION.fullmatch(view, start, end)
        if key in goals or not match or re.search(r"\bsorry\b", match["goal"]):
            return {}
        goals[key] = text[slice(*match.span("goal"))]
    return goals


def check_stub_statement(task, raw):
    """Verify one complete goal byte-for-byte and return the stub's task count."""
    goals = _stub_goals(raw)
    goal = goals.get(task["id"], goals.get(None))
    if goal is None:
        raise ValueError("expected a unique task marker and complete theorem stub, or a single unmarked declaration")
    expected = task["statement"]
    if goal != expected:
        if goal.replace("\r\n", "\n") == expected.replace("\r\n", "\n"):
            raise ValueError("CRLF/LF mismatch in goal; regenerate the stub from frozen bytes and rerun the batch")
        raise ValueError("the complete Lean goal differs from the frozen statement")
    return len(goals)


def statement_in_stub(task, raw):
    """Boolean compatibility interface for offline audits."""
    try:
        check_stub_statement(task, raw)
    except ValueError:
        return False
    return True


def stub_receipt(digest, count):
    return f"LEAN_STUB_OK sha256={digest} errors=0 sorry_warnings={count}"


def _unfenced_lines(lines):
    """Yield lines outside Markdown triple-backtick code fences."""
    in_fence = False
    for line in lines:
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence:
            yield line


def check_stub_log(evidence, digest, count):
    """Require the checker's original summary and success line in one attached log."""
    expected = stub_receipt(digest, count)
    matches = 0
    for raw in evidence:
        encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
        try:
            lines = raw.decode(encoding).rstrip().splitlines()
        except UnicodeError:
            continue
        unfenced = list(_unfenced_lines(lines))
        if not any(line.startswith("LEAN_STUB_OK ") for line in unfenced):
            continue
        summaries = [line for line in lines if "error-lines=" in line and "warnings=" in line]
        if (len(lines) < 2 or lines[-1] != expected or summaries != [lines[-2]]
                or not re.search(rf"\s+rc=0\s+error-lines=0\s+warnings={count}$", lines[-2])):
            raise ValueError("conflicting or stale Lean batch log")
        matches += 1
    if matches < 1:
        raise ValueError("attach the matching lean_elab.py success log with its SHA-256 to lean.evidence")


def project(task, tier):
    """Drop private staging fields before adding exactly one public difficulty label."""
    row = {k: v for k, v in task.items() if k in PUBLIC}
    if row.get("track") in ("A", "B"):
        if (row.pop("track") == "B") != (row.get("role") == "target"):
            raise ValueError("local track/role mismatch")
    if row.get("role") != "target" and row.get("challenge_only") is False:
        row.pop("challenge_only", None)
    for key in ("brief", "plain_statement"):
        block = task.get(key)
        if not isinstance(block, dict):
            raise ValueError("missing " + key)
        row[key] = {lang: block.get(lang) for lang in ("zh", "en")}
    _, existing = extract_texts(row)
    if existing is None:
        for lang, prefix in prefixes(tier).items():
            row["plain_statement"][lang] = prefix + row["plain_statement"][lang]
    elif existing != tier:
        raise ValueError("wrong difficulty for " + str(task.get("id")))
    return row


def check_target(row):
    if row.get("role") == "target" and row.get("challenge_only") is not True:
        raise ValueError(f"{row.get('id')}: open targets require challenge_only=true")


def validate_row(row):
    check_target(row)
    unknown = set(row) - PUBLIC
    if unknown:
        raise ValueError("non-public task fields: " + ", ".join(sorted(unknown)))
    if row.get("track") in ("A", "B"):
        raise ValueError("A/B is local, not an API track")
    for key, value in row.items():
        if key in ("brief", "plain_statement", "points_base"):
            continue
        if key in ("depends_on", "imports"):
            valid = (isinstance(value, list) and all(isinstance(v, str) and v.strip() for v in value)
                     and len(set(value)) == len(value))
        elif key in ("parallel", "challenge_only"):
            valid = type(value) is bool
        else:
            valid = isinstance(value, str) and value.strip()
        if not valid:
            raise ValueError("invalid public value: " + key)
    if not re.fullmatch(r"L-[A-Za-z0-9_-]+", row.get("id", "")) or row.get("role") not in ROLES:
        raise ValueError("invalid task ID or role")
    check_statement(row.get("statement"))
    stmt = row["statement"]
    if (not re.match(r"^\s*by\b", stmt) or not re.search(r"\bexact\b", stmt)
            or '"' in stmt or re.search(r"\bsorry\b", stmt) or scan_precedence_trap(stmt, strict=True)):
        raise ValueError("invalid goal text or ambiguous arrows in " + row["id"])
    texts, tier = extract_texts(row, published=True)
    problems, _ = inspect_texts(texts)
    if problems:
        raise ValueError(", ".join(problems))
    if row["role"] == "target":
        if tier != "research":
            raise ValueError("target requires research difficulty")
        band = "research_open"
    else:
        band = "research_theorem" if tier == "research" else tier
    low, high, _ = BANDS[band]
    points = row.get("points_base")
    if type(points) is not int or not low <= points <= high:
        raise ValueError("score outside " + band)
    return band


def verify_external(ids, snapshot):
    """Use the existing all-status desk export, indexed by task ID."""
    for key in ids:
        row = snapshot.get(key) if isinstance(snapshot, dict) else None
        if (not isinstance(row, dict) or row.get("id") != key or row.get("status") != "proved"
                or not isinstance(row.get("statement_sha256"), str)
                or not re.fullmatch("[0-9A-Fa-f]{64}", row["statement_sha256"])):
            raise ValueError("missing frozen proved dependency: " + key)
        if "statement" in row and (not isinstance(row["statement"], str)
                or sha256(row["statement"].encode()).hexdigest() != row["statement_sha256"].lower()):
            raise ValueError("dependency statement hash mismatch: " + key)


def check_distinct_goals(rows):
    """Only byte-identical statements with the same inputs are a mechanical veto."""
    seen = {}
    for row in rows:
        stmt = row.get("statement")
        if not isinstance(stmt, str) or not stmt:
            continue  # A dependency-only record has no goal to compare.
        imports, deps = row.get("imports", []), row.get("depends_on", [])
        if not all(isinstance(v, list) and all(isinstance(x, str) for x in v) for v in (imports, deps)):
            raise ValueError("invalid imports or dependencies")
        key = (str(row.get("desk", "")), stmt, tuple(imports), tuple(sorted(deps)))
        if key in seen:
            raise ValueError(f"same goal and inputs: {seen[key]} and {row['id']}")
        seen[key] = row["id"]


def validate_dependencies(rows):
    if any(not isinstance(row.get("id"), str) or not isinstance(row.get("depends_on", []), list)
           or not all(isinstance(d, str) and d.strip() for d in row.get("depends_on", [])) for row in rows):
        raise ValueError("invalid dependency graph")
    by_id = {row["id"]: row for row in rows}
    if not rows or len(by_id) != len(rows):
        raise ValueError("empty batch or duplicate ID")
    check_distinct_goals(rows)
    graph = {}
    for task in rows:
        deps = [d for d in task.get("depends_on", []) if d in by_id]
        if any(by_id[d].get("role") == "target" for d in deps):
            raise ValueError("open targets cannot be prerequisites")
        graph[task["id"]] = deps
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as exc:
        raise ValueError("dependency cycle") from exc
