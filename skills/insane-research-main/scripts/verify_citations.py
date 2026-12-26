#!/usr/bin/env python3
"""verify_citations.py — 증거 ID 인용 대조 + 보고서 등급 상한 (F-06, Phase 7 직전).

verify_report.py가 "본문이 verified claim_id만 인용했는가"를 본다면, 이 스크립트는
**"인용이 가리키는 원문 줄 범위에 그 문장의 핵심어가 실제로 있는가"** 를 본다.
인용이 붙어 있어도 원문에 없는 수치·이름을 쓰면 근거 없는 인용으로 실패한다.

인용 형식 (보고서 본문):
  [EV-012]                    스냅샷 전체를 근거로 든다
  [REF: EV-012:40-44]         스냅샷 EV-012의 40~44줄(1부터)을 근거로 든다
  [REF: src_007:40-44]        source_id로도 가리킬 수 있다
  [REF: EV-012:40]            한 줄

대조 규칙 (결정론):
  - 주장 = 인용 바로 앞의 문장 조각(앞 인용·문장 끝 이후부터 이 인용까지).
    붙어 있는 인용 묶음("[REF: a], [REF: b]")은 한 주장을 공유하고 범위를 합쳐 본다.
  - annex 구역(제목에 미확정·부록·Unresolved 등, verify_report.py와 같은 기준)은 단정이 아니라
    대조하지 않고 annex_citations로만 센다.
  - 핵심어 = 두 자리 이상 숫자(쉼표 제거)·소수·버전, 백틱 코드, 3자 이상 라틴 단어(불용어 제외).
    한국어 일반어는 영어 원문과 문자열로 맞출 수 없어 핵심어로 쓰지 않는다.
  - 범위: [REF] 줄 범위 앞뒤 --slack줄(기본 10)까지 같은 맥락으로 본다(소제목·표 머리가
    범위 밖에 있는 정상 인용 대응). [EV-###]는 스냅샷 전체.
  - supported   : 숫자 핵심어는 전부, 그 밖 핵심어는 절반 이상이 인용 범위에 있다.
  - unsupported : 위 조건 미달 → 근거 없는 인용(실패).
  - unverifiable: 핵심어가 하나도 없다 → 기계 대조 불가(경고, 등급 상한 계산에서는 근거 없음 쪽).
  - broken      : 없는 EV/source, 스냅샷 파일 없음·sha256 불일치, 범위가 파일 밖 (실패).

등급 상한(grade_ceiling): 근거 비율 = supported / 전체 인용.
  A ≥ 0.90 · B ≥ 0.75 · C ≥ 0.60 · D ≥ 0.40 · 그 아래 F. 인용 0건이면 F.
  자평 등급(보고서의 `자평 등급: B` / `self_grade: B` 줄, 또는 --self-grade)이 상한보다
  높으면 실패한다. 자평은 상한 이하로만 허용된다.

출력: <session>/outputs/citation_check.json
  {"citations", "supported", "unsupported": [...], "unverifiable": [...], "broken": [...],
   "support_ratio", "grade_ceiling", "self_grade", "self_grade_ok"}
종료 코드: 0 통과 · 1 근거 없는 인용/깨진 인용/자평 초과 · 2 입력 없음
"""

import argparse
import glob
import hashlib
import json
import os
import re
import sys
import unicodedata

CITE_RE = re.compile(
    r"\[(?:REF:\s*(?P<ref>[A-Za-z0-9_.\-/]+):(?P<a>\d+)(?:-(?P<b>\d+))?|(?P<ev>EV-\d{3,}))\]"
)
SELF_GRADE_RE = re.compile(r"(?:자평\s*등급|self[_ ]grade)\s*[:：]\s*\**\s*([A-F])\b", re.IGNORECASE)
GRADE_STEPS = (("A", 0.90), ("B", 0.75), ("C", 0.60), ("D", 0.40))
GRADE_ORDER = "ABCDEF"
STOP = {
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "were", "has", "have",
    "not", "but", "can", "its", "per", "via", "all", "any", "one", "two", "use", "used",
    "into", "than", "then", "also", "only", "more", "most", "such", "etc", "you", "your",
}
SENT_END_RE = re.compile(r"(?<=[.!?。])\s+|\n")


def _norm(s):
    s = unicodedata.normalize("NFKC", s).lower()
    s = re.sub(r"(?<=\d),(?=\d{3}\b)", "", s)  # 23,000 → 23000
    s = s.replace("`", "").replace("*", "")
    return " ".join(s.split())


def keywords(claim):
    """주장 문장에서 원문과 문자열로 대조할 핵심어를 뽑는다. (numbers, others)"""
    text = unicodedata.normalize("NFKC", claim)
    text = re.sub(r"\[[^\]]*\]|clm[_-][A-Za-z0-9_.-]*", " ", text)  # 다른 인용 표기는 제외
    code = [c.strip().lower() for c in re.findall(r"`([^`]+)`", text) if len(c.strip()) >= 2]
    plain = re.sub(r"`[^`]+`", " ", text)
    plain = re.sub(r"(?<=\d),(?=\d{3}\b)", "", plain)
    nums = set(re.findall(r"\d+(?:\.\d+)+|\d{2,}", plain))
    words = {w.lower() for w in re.findall(r"[A-Za-z][A-Za-z0-9_.+#-]*[A-Za-z0-9+#]", plain)
             if len(w) >= 3 and w.lower() not in STOP}
    return sorted(nums), sorted(set(code) | words)


def claim_before(text, start, prev_end):
    """인용 직전의 주장 조각: 이전 인용 끝 또는 문장 시작 이후 ~ 인용 시작."""
    seg = text[prev_end:start]
    parts = [p for p in SENT_END_RE.split(seg) if p.strip()]
    tail = parts[-1] if parts else seg
    # 인용이 문장부호 뒤에 붙은 경우("…다. [EV-001]") 바로 앞 문장을 주장으로 본다.
    if not keywords(tail)[0] and not keywords(tail)[1] and len(parts) >= 2 and len(tail.strip()) < 4:
        tail = parts[-2]
    return tail.strip(" -*>\t")


def load_evidence(session):
    """EV-### / source_id → (lines, error)."""
    idx_path = os.path.join(session, "sources", "evidence_index.json")
    src_path = os.path.join(session, "sources", "sources.jsonl")
    index = {}
    if os.path.exists(idx_path):
        with open(idx_path, encoding="utf-8") as f:
            index = json.load(f)
    by_sid = {}
    if os.path.exists(src_path):
        with open(src_path, encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    s = json.loads(line)
                    snap = s.get("snapshot") or {}
                    if snap.get("status") == "ok" and snap.get("path"):
                        by_sid[s.get("id")] = {"path": snap["path"], "sha256": snap.get("sha256"),
                                               "source_id": s.get("id")}
    for eid, rec in index.items():
        by_sid.setdefault(rec.get("source_id"), rec)
    cache = {}

    def get(key):
        if key in cache:
            return cache[key]
        rec = index.get(key) or by_sid.get(key)
        if not rec:
            cache[key] = (None, f"없는 증거 {key}")
            return cache[key]
        path = os.path.join(session, rec["path"])
        if not os.path.isfile(path):
            cache[key] = (None, f"{key}: 스냅샷 파일 없음 {rec['path']}")
            return cache[key]
        raw = open(path, "rb").read()
        if rec.get("sha256") and hashlib.sha256(raw).hexdigest() != rec["sha256"]:
            cache[key] = (None, f"{key}: 스냅샷 sha256 불일치")
            return cache[key]
        cache[key] = (raw.decode("utf-8", errors="replace").splitlines(), None)
        return cache[key]

    return get


def judge(claim, scope_text):
    nums, others = keywords(claim)
    if not nums and not others:
        return "unverifiable", [], []
    body = _norm(scope_text)
    miss_n = [n for n in nums if n not in body]
    hit_o = [w for w in others if _norm(w) in body]
    miss_o = [w for w in others if _norm(w) not in body]
    ok = not miss_n and (not others or len(hit_o) * 2 >= len(others))
    return ("supported" if ok else "unsupported"), miss_n, miss_o


GROUP_SEP_RE = re.compile(r"^[\s,;·/및와과(]*$")


SLACK_DEFAULT = 10


def _scope(m, lines, slack=SLACK_DEFAULT):
    if m.group("ev"):
        return "\n".join(lines), None
    a = int(m.group("a"))
    b = int(m.group("b") or a)
    if a < 1 or b < a or b > len(lines):
        return None, f"범위 {a}-{b}가 파일({len(lines)}줄) 밖"
    # 범위 앞뒤 slack줄까지는 같은 문단·절 맥락으로 본다(소제목·표 머리 등).
    return "\n".join(lines[max(0, a - 1 - slack):min(len(lines), b + slack)]), None


def _annex_spans(text):
    """verify_report.py와 같은 기준의 annex(미확정·부록 등) 구역 문자 범위."""
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from verify_report import _is_annex_heading  # noqa: E402
    except Exception:  # pragma: no cover
        return []
    spans, pos, cur, level = [], 0, None, 0
    for line in text.splitlines(keepends=True):
        h = re.match(r"^(#{1,6})\s+(.*)$", line)
        if h:
            lv = len(h.group(1))
            if cur is not None and lv <= level:
                spans.append((cur, pos))
                cur = None
            if cur is None and _is_annex_heading(h.group(2)):
                cur, level = pos, lv
        pos += len(line)
    if cur is not None:
        spans.append((cur, pos))
    return spans


def check_report(path, get_evidence, slack=SLACK_DEFAULT):
    """인용을 주장 단위로 묶어 대조한다. 붙어 있는 인용([REF: a], [REF: b])은 한 주장을
    공유하고 범위를 합쳐서 본다. annex(미확정·부록) 구역은 단정이 아니므로 대조하지 않는다."""
    text = open(path, encoding="utf-8").read()
    annex = _annex_spans(text)
    groups, prev_end = [], 0
    for m in CITE_RE.finditer(text):
        if groups and GROUP_SEP_RE.match(text[prev_end:m.start()]):
            groups[-1]["cites"].append(m)
        else:
            groups.append({"claim": claim_before(text, m.start(), prev_end), "cites": [m]})
        prev_end = m.end()
    rows = []
    for g in groups:
        start = g["cites"][0].start()
        in_annex = any(a <= start < b for a, b in annex)
        scopes, base = [], {"claim": g["claim"][:200], "line": text.count("\n", 0, start) + 1}
        broken = []
        for m in g["cites"]:
            key = m.group("ev") or m.group("ref")
            lines, err = get_evidence(key)
            if not err:
                sc, err = _scope(m, lines, slack)
                if sc is not None:
                    scopes.append(sc)
            if err:
                broken.append((m.group(0), err))
        if in_annex:
            status, missing = "annex", []
        elif scopes:
            status, miss_n, miss_o = judge(g["claim"], "\n".join(scopes))
            missing = miss_n + miss_o
        else:
            status, missing = None, []
        for m in g["cites"]:
            row = dict(base, cite=m.group(0))
            err = next((e for c, e in broken if c == m.group(0)), None)
            if err and not in_annex:
                row.update(status="broken", reason=err)
            else:
                row["status"] = status or "broken"
                if status == "unsupported":
                    row["missing"] = missing
            rows.append(row)
    m = SELF_GRADE_RE.search(text)
    return rows, (m.group(1).upper() if m else None)


def grade_ceiling(supported, total):
    if total == 0:
        return "F"
    ratio = supported / total
    for g, th in GRADE_STEPS:
        if ratio >= th:
            return g
    return "F"


def verify(session, reports, self_grade=None, slack=SLACK_DEFAULT):
    get = load_evidence(session)
    rows, found_grade = [], None
    for p in reports:
        r, g = check_report(p, get, slack)
        rel = os.path.relpath(p, session)
        for x in r:
            x["report"] = rel
        rows += r
        found_grade = found_grade or g
    grade = (self_grade or found_grade or "").upper() or None
    annex_rows = [r for r in rows if r["status"] == "annex"]
    rows = [r for r in rows if r["status"] != "annex"]
    sup = sum(1 for r in rows if r["status"] == "supported")
    ceiling = grade_ceiling(sup, len(rows))
    grade_ok = grade is None or GRADE_ORDER.index(grade) >= GRADE_ORDER.index(ceiling)
    result = {
        "citations": len(rows),
        "supported": sup,
        "unsupported": [r for r in rows if r["status"] == "unsupported"],
        "unverifiable": [r for r in rows if r["status"] == "unverifiable"],
        "broken": [r for r in rows if r["status"] == "broken"],
        "annex_citations": len(annex_rows),
        "support_ratio": round(sup / len(rows), 4) if rows else 0.0,
        "grade_ceiling": ceiling,
        "self_grade": grade,
        "self_grade_ok": grade_ok,
    }
    result["passed"] = bool(rows) and not result["unsupported"] and not result["broken"] and grade_ok
    return result


def main(argv=None):
    p = argparse.ArgumentParser(description="증거 ID 인용 대조 + 등급 상한")
    p.add_argument("--session", required=True)
    p.add_argument("--report", action="append", help="기본: <session>/outputs/*.md")
    p.add_argument("--self-grade", help="에이전트 자평 등급(A-F). 보고서 안 `자평 등급:` 줄보다 우선")
    p.add_argument("--out", help="기본: <session>/outputs/citation_check.json")
    p.add_argument("--slack", type=int, default=SLACK_DEFAULT,
                   help=f"[REF] 범위 앞뒤로 함께 볼 맥락 줄 수 (기본 {SLACK_DEFAULT}, 0이면 범위만)")
    args = p.parse_args(argv)

    reports = args.report or sorted(glob.glob(os.path.join(args.session, "outputs", "*.md")))
    if not reports or not all(os.path.isfile(r) for r in reports):
        print(f"보고서 없음: {reports or args.session + '/outputs/*.md'}", file=sys.stderr)
        return 2
    res = verify(args.session, reports, args.self_grade, args.slack)
    out = args.out or os.path.join(args.session, "outputs", "citation_check.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=2)

    e = sys.stderr
    print("=== verify_citations ===", file=e)
    print(f"  인용 {res['citations']} · 근거 있음 {res['supported']} · 근거 없음 {len(res['unsupported'])} · "
          f"대조 불가 {len(res['unverifiable'])} · 깨짐 {len(res['broken'])}", file=e)
    print(f"  근거 비율 {res['support_ratio']:.0%} → 등급 상한 {res['grade_ceiling']}"
          f" · 자평 {res['self_grade'] or '-'}", file=e)
    for r in res["unsupported"]:
        print(f"  [FAIL] {r['report']}:{r['line']} {r['cite']} 근거 없음 — 범위에 없는 핵심어 {r['missing']}"
              f" — '{r['claim'][:60]}'", file=e)
    for r in res["broken"]:
        print(f"  [FAIL] {r['report']}:{r['line']} {r['cite']} — {r['reason']}", file=e)
    for r in res["unverifiable"]:
        print(f"  [WARN] {r['report']}:{r['line']} {r['cite']} 핵심어 없음(기계 대조 불가) — '{r['claim'][:60]}'",
              file=e)
    if not res["self_grade_ok"]:
        print(f"  [FAIL] 자평 등급 {res['self_grade']}가 상한 {res['grade_ceiling']}보다 높다 — "
              f"상한 이하로 낮추거나 근거를 보강한다.", file=e)
    if not res["citations"]:
        print("  [FAIL] [EV-###]/[REF: …] 인용이 0건", file=e)
    return 0 if res["passed"] else 1


if __name__ == "__main__":
    for _s in (sys.stdin, sys.stdout, sys.stderr):  # 윈도우의 파이프 기본 글자 방식(cp949·cp1252)은 ✓·—·이모지나 한글에서 멈춘다
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
