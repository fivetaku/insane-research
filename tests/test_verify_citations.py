"""F-06: 증거 ID 부여 · [EV-###]/[REF: …] 인용 대조 · 등급 상한(grade_ceiling)."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "insane-research-main" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import verify_citations as vc  # noqa: E402

SNAP_A = "\n".join([
    "# Runner docs",
    "## Timeouts",
    "The default job timeout is 360 minutes on GitHub-hosted runners.",
    "Self-hosted runners can run jobs for up to 5 days.",
    "",
    "## Labels",
    "Use the `runs-on` key with the self-hosted label.",
] + [f"filler line {i}" for i in range(40)] + [
    "## Pricing",
    "Linux minutes cost 0.008 USD per minute.",
])
SNAP_B = "Tart virtualization supports at most 2 macOS VMs per host because of Apple licensing."


def make_session(tmp_path, report, snaps=None):
    s = tmp_path / "session"
    (s / "sources" / "snapshots").mkdir(parents=True)
    (s / "outputs").mkdir()
    sources = []
    for i, body in enumerate(snaps or [SNAP_A, SNAP_B], 1):
        sid = f"src_{i:03d}"
        data = body.encode()
        (s / "sources" / "snapshots" / f"{sid}.txt").write_bytes(data)
        sources.append({"id": sid, "url": f"https://ex{i}.example.com/",
                        "snapshot": {"status": "ok", "path": f"sources/snapshots/{sid}.txt",
                                     "sha256": hashlib.sha256(data).hexdigest()}})
    sources.append({"id": "src_099", "url": "https://blocked.example.com/", "snapshot": {"status": "blocked"}})
    (s / "sources" / "sources.jsonl").write_text("\n".join(json.dumps(x) for x in sources) + "\n")
    r = subprocess.run([sys.executable, str(SCRIPTS / "snapshot_sources.py"), "--session", str(s), "--index-only"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    (s / "outputs" / "report.md").write_text(report, encoding="utf-8")
    return s


def run(s, *extra):
    r = subprocess.run([sys.executable, str(SCRIPTS / "verify_citations.py"), "--session", str(s), *extra],
                       capture_output=True, text=True)
    return r, json.loads((s / "outputs" / "citation_check.json").read_text())


def test_index_only_assigns_stable_ev_ids(tmp_path):
    s = make_session(tmp_path, "x")
    idx = json.loads((s / "sources" / "evidence_index.json").read_text())
    assert sorted(idx) == ["EV-001", "EV-002"]
    assert idx["EV-001"]["source_id"] == "src_001" and idx["EV-001"]["untrusted_content"] is True
    srcs = [json.loads(l) for l in (s / "sources" / "sources.jsonl").read_text().splitlines()]
    assert "evidence_id" not in srcs[2]["snapshot"]  # blocked는 ID 없음
    # 재실행해도 ID가 바뀌지 않는다
    subprocess.run([sys.executable, str(SCRIPTS / "snapshot_sources.py"), "--session", str(s), "--index-only"],
                   check=True, capture_output=True)
    assert json.loads((s / "sources" / "evidence_index.json").read_text()) == idx


def test_supported_citations_pass_with_grade_a(tmp_path):
    report = (
        "# 보고서\n\n## 결론\n\n"
        "- GitHub 호스팅 러너의 기본 잡 제한은 360분이다 [REF: EV-001:3-3].\n"
        "- Self-hosted 러너는 최대 5일까지 잡을 돌린다 [REF: src_001:4].\n"
        "- Tart는 Apple 라이선스 때문에 호스트당 macOS VM 2개까지다 [EV-002].\n"
        "자평 등급: A\n"
    )
    s = make_session(tmp_path, report)
    r, res = run(s)
    assert r.returncode == 0, r.stderr
    assert res["citations"] == 3 and res["supported"] == 3
    assert res["grade_ceiling"] == "A" and res["self_grade_ok"] is True


def test_unsupported_claim_fails_even_with_valid_range(tmp_path):
    report = ("## 결론\n\n"
              "- 기본 잡 제한은 360분이다 [REF: EV-001:3].\n"
              "- 자체 호스팅 러너는 최대 30일까지 잡을 돌린다 [REF: EV-001:4].\n")
    s = make_session(tmp_path, report)
    r, res = run(s)
    assert r.returncode == 1
    assert len(res["unsupported"]) == 1 and "30" in res["unsupported"][0]["missing"]


def test_range_scoping_rejects_value_outside_slack(tmp_path):
    # 0.008 USD는 스냅샷에 있지만 인용 범위(3줄)에서 멀다 → slack 10줄로도 근거 없음
    report = "## 결론\n\n- Linux 분당 요금은 0.008 USD다 [REF: EV-001:3].\n"
    s = make_session(tmp_path, report)
    r, res = run(s)
    assert r.returncode == 1 and res["unsupported"]
    # [EV-001] 전체 인용이면 통과
    (s / "outputs" / "report.md").write_text("## 결론\n\n- Linux 분당 요금은 0.008 USD다 [EV-001].\n")
    r, res = run(s)
    assert r.returncode == 0, r.stderr


def test_broken_citations(tmp_path):
    report = ("## 결론\n\n- 기본 잡 제한은 360분이다 [REF: EV-001:900-901].\n"
              "- 무언가 2026년 [EV-777].\n- 차단된 출처 2026년 [REF: src_099:1].\n")
    s = make_session(tmp_path, report)
    r, res = run(s)
    assert r.returncode == 1 and len(res["broken"]) == 3


def test_tampered_snapshot_is_broken(tmp_path):
    s = make_session(tmp_path, "## 결론\n\n- Tart VM 2개 [EV-002].\n")
    (s / "sources" / "snapshots" / "src_002.txt").write_text("changed 2 Tart")
    r, res = run(s)
    assert r.returncode == 1 and "sha256" in res["broken"][0]["reason"]


def test_grouped_citations_share_claim_and_union_ranges(tmp_path):
    report = "## 결론\n\n- 기본 360분, 자체 호스팅은 5일, Tart VM 2개 [REF: EV-001:3], [EV-002].\n"
    s = make_session(tmp_path, report)
    r, res = run(s, "--slack", "0")
    assert r.returncode == 0, r.stderr
    assert res["citations"] == 2 and res["supported"] == 2


def test_annex_section_is_not_checked(tmp_path):
    report = ("## 결론\n\n- 기본 잡 제한은 360분이다 [REF: EV-001:3].\n\n"
              "## 미확정 (Unresolved)\n\n- 자체 호스팅 러너 30일설 [REF: EV-001:4].\n")
    s = make_session(tmp_path, report)
    r, res = run(s)
    assert r.returncode == 0, r.stderr
    assert res["citations"] == 1 and res["annex_citations"] == 1


def test_self_grade_above_ceiling_fails(tmp_path):
    report = ("## 결론\n\n- 기본 잡 제한은 360분이다 [REF: EV-001:3].\n"
              "- 자체 호스팅 러너는 최대 30일 [REF: EV-001:4].\n")
    s = make_session(tmp_path, report)
    r, res = run(s, "--self-grade", "A")
    assert res["support_ratio"] == 0.5 and res["grade_ceiling"] == "D"
    assert res["self_grade_ok"] is False and r.returncode == 1
    assert "상한" in r.stderr


def test_grade_ceiling_thresholds():
    assert vc.grade_ceiling(9, 10) == "A"
    assert vc.grade_ceiling(8, 10) == "B"
    assert vc.grade_ceiling(6, 10) == "C"
    assert vc.grade_ceiling(4, 10) == "D"
    assert vc.grade_ceiling(3, 10) == "F"
    assert vc.grade_ceiling(0, 0) == "F"


def test_keywords_extracts_numbers_and_latin_terms():
    nums, others = vc.keywords("영향 23,000+ 저장소, CVE-2025-30066 (clm_041) `tj-actions/changed-files`")
    assert "23000" in nums and "30066" in nums
    assert "tj-actions/changed-files" in others and not any("clm" in o for o in others)


def test_single_digit_only_claim_is_unverifiable():
    # 한 자리 숫자·한국어 일반어만 있는 주장은 기계 대조 불가(경고, 상한에서는 근거 없음 쪽)
    assert vc.judge("자체 호스팅 러너는 최대 5일까지 잡을 돌린다", "anything")[0] == "unverifiable"


def test_no_citations_fails(tmp_path):
    s = make_session(tmp_path, "## 결론\n\n인용 없는 보고서.\n")
    r, res = run(s)
    assert r.returncode == 1 and res["citations"] == 0 and res["grade_ceiling"] == "F"
