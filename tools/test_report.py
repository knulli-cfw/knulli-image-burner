"""Run the test suite and generate a self-contained HTML test report.

Usage:  .venv/bin/python tools/test_report.py
Output: reports/test_report.html  (regenerated on every run)

The report includes the unit-test results plus a hardware acceptance log
kept in reports/hardware_log.json (append entries there as real-card
runs happen).
"""

from __future__ import annotations

import json
import os
import platform
import subprocess
import sys
from datetime import datetime, timezone
from xml.etree import ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPORT_DIR = os.path.join(ROOT, "reports")
XML_PATH = os.path.join(REPORT_DIR, "last_run.xml")
HTML_PATH = os.path.join(REPORT_DIR, "test_report.html")
HARDWARE_LOG = os.path.join(REPORT_DIR, "hardware_log.json")


def run_pytest() -> int:
    os.makedirs(REPORT_DIR, exist_ok=True)
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/", "-q", f"--junitxml={XML_PATH}"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    print(proc.stdout.strip() or proc.stderr.strip())
    return proc.returncode


def parse_results(xml_path):
    tree = ET.parse(xml_path)
    suite = tree.getroot()
    tests = []
    for tc in suite.iter("testcase"):
        status, detail = "passed", ""
        failure = tc.find("failure")
        error = tc.find("error")
        skipped = tc.find("skipped")
        if failure is not None:
            status, detail = "failed", (failure.get("message") or "").strip()
        elif error is not None:
            status, detail = "error", (error.get("message") or "").strip()
        elif skipped is not None:
            status, detail = "skipped", (skipped.get("message") or "").strip()
        tests.append({
            "module": tc.get("classname", "").split(".")[-1] or "unknown",
            "name": tc.get("name", "?"),
            "status": status,
            "time": float(tc.get("time", 0) or 0),
            "detail": detail,
        })
    return tests


def load_hardware_log():
    try:
        with open(HARDWARE_LOG) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return []


def build_html(tests, hardware, returncode, total_time):
    counts = {}
    for t in tests:
        counts[t["status"]] = counts.get(t["status"], 0) + 1
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    env = (
        f"Python {platform.python_version()} on {platform.system()} "
        f"{platform.machine()} — pytest suite exit code {returncode}"
    )

    badges = "".join(
        f'<span class="badge {status}">{counts.get(status, 0)} {status}</span>'
        for status in ("passed", "failed", "error", "skipped")
        if counts.get(status)
    )

    rows = []
    for t in sorted(tests, key=lambda x: (x["module"], x["name"])):
        detail = f'<div class="detail">{t["detail"]}</div>' if t["detail"] else ""
        rows.append(
            f'<tr><td>{t["module"]}</td><td>{t["name"]}</td>'
            f'<td class="{t["status"]}">{t["status"]}</td>'
            f'<td>{t["time"]:.2f}s</td></tr>{detail}'
        )

    hw_rows = []
    for entry in hardware:
        outcome = entry.get("outcome", "").lower()
        cls = "pass" if "pass" in outcome else "issue" if "issue" in outcome else "note"
        hw_rows.append(
            f'<tr><td>{entry.get("date", "")}</td><td>{entry.get("title", "")}</td>'
            f'<td class="{cls}">{entry.get("outcome", "")}</td>'
            f'<td>{entry.get("detail", "")}</td></tr>'
        )

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>knulli-burner test report</title>
<style>
  body {{ font-family: -apple-system, "Segoe UI", Roboto, sans-serif;
         margin: 24px; color: #222; background: #fafafa; }}
  h1 {{ margin-bottom: 4px; }}
  .meta {{ color: #666; font-size: 14px; }}
  .badges {{ margin: 12px 0; }}
  .badge {{ padding: 6px 12px; border-radius: 6px; font-weight: 600;
            display: inline-block; margin-right: 8px; }}
  .badge.passed {{ background: #e6f4ea; color: #1c6b34; }}
  .badge.failed, .badge.error {{ background: #fdecea; color: #8a1c1c; }}
  .badge.skipped {{ background: #fff7e6; color: #7a5a12; }}
  table {{ border-collapse: collapse; width: 100%; background: #fff;
           box-shadow: 0 1px 3px rgba(0,0,0,.08); }}
  th, td {{ padding: 8px 10px; border-bottom: 1px solid #e5e5e5; text-align: left; }}
  th {{ background: #f2f2f2; }}
  td.passed {{ color: #1c6b34; }}
  td.failed, td.error {{ color: #8a1c1c; font-weight: 600; }}
  td.skipped {{ color: #7a5a12; }}
  td.pass {{ color: #1c6b34; font-weight: 600; }}
  td.issue {{ color: #8a1c1c; font-weight: 600; }}
  td.note {{ color: #444; }}
  .detail {{ color: #8a1c1c; font-size: 13px; margin: 4px 10px 8px; }}
  h2 {{ margin-top: 28px; }}
</style>
</head>
<body>
<h1>knulli-burner test report</h1>
<p class="meta">Generated {generated} — {env} — suite wall time {total_time:.1f}s</p>
<div class="badges">{badges}</div>

<h2>Unit &amp; integration tests</h2>
<table>
  <thead><tr><th>Module</th><th>Test</th><th>Status</th><th>Time</th></tr></thead>
  <tbody>
{''.join(rows)}
  </tbody>
</table>

<h2>Hardware acceptance log</h2>
<table>
  <thead><tr><th>Date</th><th>Run</th><th>Outcome</th><th>Detail</th></tr></thead>
  <tbody>
{''.join(hw_rows) or '<tr><td colspan="4">No hardware runs recorded yet.</td></tr>'}
  </tbody>
</table>

<p class="meta">Regenerate with: <code>.venv/bin/python tools/test_report.py</code></p>
</body>
</html>
"""
    with open(HTML_PATH, "w") as fh:
        fh.write(html)
    return counts


def main():
    started = datetime.now(timezone.utc)
    code = run_pytest()
    tests = parse_results(XML_PATH)
    counts = build_html(tests, load_hardware_log(), code,
                        (datetime.now(timezone.utc) - started).total_seconds())
    print(f"Report written to {HTML_PATH} "
          f"({counts.get('passed', 0)} passed, {counts.get('failed', 0)} failed, "
          f"{counts.get('skipped', 0)} skipped)")
    return code


if __name__ == "__main__":
    sys.exit(main())
