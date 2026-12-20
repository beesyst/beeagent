import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

root = Path(__file__).resolve().parents[1]
module = Path(
    os.environ.get(
        "BEEAGENT_PLAYWRIGHT_MODULE", str(root / "node_modules" / "playwright-core")
    )
)
if not shutil.which("node") or not shutil.which("uv"):
    sys.exit("node and uv are required")
if not module.is_dir():
    sys.exit("playwright-core is not installed; run npm ci")
check = subprocess.run(
    [
        "node",
        "-e",
        "if (!require(process.argv[1]).chromium) process.exit(1)",
        str(module),
    ],
    check=False,
)
if check.returncode:
    sys.exit("The configured playwright-core module cannot load Chromium")

probe = """
const { chromium } = require(process.argv[1]);
(async () => {
  const browser = await chromium.launch({ executablePath: process.argv[2], headless: true, chromiumSandbox: true });
  try {
    const page = await browser.newPage();
    await page.goto('data:text/html,<title>beeagent-local-chromium</title>');
    if (await page.title() !== 'beeagent-local-chromium') process.exitCode = 1;
  } finally { await browser.close(); }
})().catch(error => { console.error(error.message); process.exitCode = 1; });
"""

configured_browser = os.environ.get("BEEAGENT_BROWSER_EXECUTABLE")
system_browser = configured_browser or next(
    (
        candidate
        for name in ("google-chrome", "chromium", "chromium-browser")
        if (candidate := shutil.which(name))
    ),
    None,
)


def browser_works(executable):
    if not executable or not Path(executable).is_file():
        return False
    result = subprocess.run(
        ["node", "-e", probe, str(module), executable],
        check=False,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    if result.returncode:
        print(f"Chromium launch probe failed for {executable}: {result.stdout.strip()}")
        return False
    return True


browser = system_browser if browser_works(system_browser) else None
bundled_browser = subprocess.run(
    [
        "node",
        "-e",
        "process.stdout.write(require(process.argv[1]).chromium.executablePath())",
        str(module),
    ],
    check=True,
    text=True,
    stdout=subprocess.PIPE,
).stdout
if browser is None:
    if not Path(bundled_browser).is_file():
        sys.exit(
            "No trusted sandbox-enabled Chromium is installed; use a dedicated browser test runtime"
        )
    if not browser_works(bundled_browser):
        sys.exit(
            "Neither installed Chrome nor the matching Playwright Chromium can launch"
        )
    browser = bundled_browser

os.environ["BEEAGENT_PLAYWRIGHT_MODULE"] = str(module)
os.environ["BEEAGENT_BROWSER_EXECUTABLE"] = browser

with tempfile.TemporaryDirectory(prefix="bs22-browser-gate-") as directory:
    report = Path(directory) / "junit.xml"
    command = [
        "uv",
        "run",
        "--no-sync",
        "python",
        "-m",
        "pytest",
        "-q",
        "-s",
        "integration_tests/test_beescan_web_lab.py::test_query_idor_login_and_single_session_verification_e2e["
        "vulnerable-CANDIDATE-True-access-multifamily]",
        "integration_tests/test_beescan_web_lab.py::test_query_idor_login_and_single_session_verification_e2e["
        "vulnerable_redirect_body-CANDIDATE-True-access-multifamily]",
        "integration_tests/test_beescan_web_lab.py::test_login_case_isolation_browser_e2e["
        "access-multifamily]",
        "--junitxml",
        str(report),
    ]
    result = subprocess.run(
        command, cwd=root, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    )
    print(result.stdout, end="")
    if result.returncode:
        sys.exit(result.returncode)
    suite = ET.parse(report).getroot()
    cases = suite.findall(".//testcase")
    if len(cases) != 3 or any(
        case.find("skipped") is not None
        or case.find("failure") is not None
        or case.find("error") is not None
        for case in cases
    ):
        sys.exit("Browser acceptance did not execute all focused passing tests")
    matches = re.findall(r'"browser_evidence":\s*"([^"\n]+)"', result.stdout)
    lab3_matches = re.findall(r'"browser_lab3_evidence":\s*"([^"\n]+)"', result.stdout)
    if len(matches) != 1 or len(lab3_matches) != 1:
        sys.exit("Browser evidence for standard and Lab 3 IDOR checks is missing")
    source = Path(matches[0])
    lab3_source = Path(lab3_matches[0])
    evidence = json.loads(source.read_text())
    lab3_evidence = json.loads(lab3_source.read_text())
    polling = evidence["polling"]
    expected_identities = {
        "case_a": {
            "outer": evidence["case_a"],
            "composer": evidence["case_a"],
            "url": evidence["case_a"],
        },
        "case_b": {
            "outer": evidence["case_b"],
            "composer": evidence["case_b"],
            "url": evidence["case_b"],
        },
        "restored": {
            "outer": evidence["case_a"],
            "composer": evidence["case_a"],
            "url": evidence["case_a"],
        },
    }
    if (
        evidence["login_post_delta"] != 1
        or evidence["stale_response"] != "fulfilled"
        or evidence["exceptions"]
        or not evidence["egress"]
        or not all(
            item["state"] == "closed"
            and item["cleanup_verified"] is True
            and item["enforcement_verified"] is True
            for item in evidence["egress"]
        )
        or polling["open_after"]["graph"] != polling["open_before"]["graph"]
        or polling["open_after"]["controls"] != polling["open_before"]["controls"]
        or polling["open_after"]["network"] <= polling["open_before"]["network"]
        or polling["closed_before"]["network"] != polling["closed_after"]["network"]
        or polling["closed_before"]["graph"] != polling["closed_after"]["graph"]
        or polling["closed_before"]["controls"] != polling["closed_after"]["controls"]
        or polling["previous_case_before"] != polling["previous_case_after"]
        or polling["navigation_before"] != polling["navigation_after"]
        or evidence["case_a"] == evidence["case_b"]
        or evidence["identities"] != expected_identities
        or evidence["initial_nodes"] != 0
        or evidence["initial_edges"] != 0
        or evidence["case_a_view"]["nodes"] <= evidence["initial_nodes"]
        or not all(
            item.startswith("entity:") for item in evidence["case_a_view"]["node_ids"]
        )
        or not all(
            item.startswith("entity:") for item in evidence["case_b_view"]["node_ids"]
        )
        or len(set(evidence["case_a_view"]["node_ids"]))
        != len(evidence["case_a_view"]["node_ids"])
        or evidence["case_a_view"]["labels"].count("/account") != 1
        or evidence["inspector"]["response_status"] != 200
        or evidence["inspector"]["request_count"] < 1
        or evidence["graph_interactions"]["target_requests_before"]
        != evidence["graph_interactions"]["target_requests_after"]
        or not evidence["graph_interactions"]["no_execution_post"]
        or evidence["readonly_target_requests"]["before"]
        != evidence["readonly_target_requests"]["after"]
        or lab3_evidence.get("redirect_body_status") != 302
        or not 0 < lab3_evidence.get("complete_flow_seconds", 0) < 120
        or evidence["viewport_checks"]["desktop_compact"]["viewport"] != 1440
        or evidence["viewport_checks"]["mobile_compact"]["viewport"] != 390
        or evidence["viewport_checks"]["mobile_expanded"]["viewport"] != 390
        or not evidence["case_a_view"]["rows"]
        or not evidence["case_b_view"]["rows"]
        or not evidence["screenshots"]
        or not all(Path(path).is_file() for path in evidence["screenshots"])
    ):
        sys.exit("Browser evidence failed acceptance validation")

    beeui_tests = [
        root.parent / "beeui" / "tests" / "live_graph_dom_regression.js",
    ]
    for browser_test in beeui_tests:
        if not browser_test.is_file():
            sys.exit(
                f"Required BeeUI browser regression is unavailable: {browser_test}"
            )
        result = subprocess.run(
            ["node", str(browser_test)],
            cwd=browser_test.parents[1],
            env=os.environ.copy(),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        print(result.stdout, end="")
        if result.returncode:
            sys.exit(result.returncode)
    summary = {
        "case_a": evidence["case_a"],
        "case_b": evidence["case_b"],
        "run_a": evidence["run_a"],
        "run_b": evidence["run_b"],
        "login_post_delta": evidence["login_post_delta"],
        "initial_nodes": evidence["initial_nodes"],
        "case_a_nodes": evidence["case_a_view"]["nodes"],
        "case_b_nodes": evidence["case_b_view"]["nodes"],
        "case_a_network_rows": len(evidence["case_a_view"]["rows"]),
        "case_b_network_rows": len(evidence["case_b_view"]["rows"]),
        "identities": evidence["identities"],
        "transitions": evidence["transitions"],
        "polling": polling,
        "stale_response": evidence["stale_response"],
        "elapsed_ms": evidence["elapsed_ms"],
        "exceptions": evidence["exceptions"],
        "lab3_complete_flow_seconds": lab3_evidence["complete_flow_seconds"],
        "egress": evidence["egress"],
        "browser_executable": browser,
        "browser_tests": [str(path) for path in beeui_tests],
    }
    screenshot_dir = root / "artifacts" / "bs22-browser-acceptance"
    screenshot_dir.mkdir(parents=True, exist_ok=True)
    screenshot_destinations = []
    for source_image in evidence["screenshots"]:
        source_image = Path(source_image)
        destination_image = screenshot_dir / source_image.name
        shutil.copy2(source_image, destination_image)
        screenshot_destinations.append(str(destination_image.relative_to(root)))
    summary["screenshots"] = screenshot_destinations
    summary["inspector"] = evidence["inspector"]
    summary["graph_interactions"] = evidence["graph_interactions"]
    summary["viewport_checks"] = evidence["viewport_checks"]
    summary["readonly_target_requests"] = evidence["readonly_target_requests"]
    destination = root / "artifacts" / "bs22-browser-acceptance-summary.json"
    destination.parent.mkdir(exist_ok=True)
    destination.write_text(json.dumps(summary, indent=2) + "\n")
    print(f"Browser evidence: {source}")
    print(f"Redacted acceptance summary: {destination}")
