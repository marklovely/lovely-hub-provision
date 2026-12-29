#!/usr/bin/env python3
"""Runs an iPhone game's tests, for lipreading-tests-dispatch.yml and
nansasleep-tests-dispatch.yml. APP chooses the game: LipReading (the default) or
NansAsleep. With COVERAGE=true it also reports how much of the app's code ran.

  plan    how many Macs a run needs (prints a GitHub Actions output line)
  run     build the app and run one Mac's share of the tests
  upload  save one Mac's results to the test-results branch of the app's repo
  finish  join every Mac's results into one summary, saved to that branch and
          reported as the commit status "tests" (or "tests (iPad)") on the
          app's commit

The tests are read from the Swift files of the commit being tested, so new ones
are picked up without a change here.

This repo is public: only print counts and timings. Test names and error
messages go to the app's own private repo.
"""
import argparse
import base64
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time

APP = os.environ.get("APP") or "LipReading"
REPOS = {"LipReading": "marklovely/LipReading", "NansAsleep": "marklovely/nans-asleep"}
REPO = REPOS[APP]
RESULTS_BRANCH = "test-results"
UNIT, UI = f"{APP}Tests", f"{APP}UITests"
COVERAGE = os.environ.get("COVERAGE") == "true"
MACS = 4
IPAD = os.environ.get("DEVICE") == "ipad"
STATUS = "tests (iPad)" if IPAD else "tests"
# AppStoreScreenshots only takes pictures. The launch test repeats for every
# device setting (over 140 times) and never finishes in time.
SKIPPED_CLASSES = {"AppStoreScreenshots", "LipReadingUITestsLaunchTests"}
# The unit tests go to the first Mac and take about as long as two UI tests.
UNIT_WEIGHT = 2
# How long xcodebuild may take to exit after its last test.
EXIT_SECONDS = int(os.environ.get("EXIT_SECONDS", "60"))

RESULT = re.compile(r"Test Case '-\[(\w+)\.(\w+) (\w+)\]' (passed|failed|skipped) \(([\d.]+) seconds\)")
EXECUTED = re.compile(r"Executed (\d+) tests?, with 0 failures")
# Xcode's own list at the end. A test that timed out or crashed is only named here.
FAILING = re.compile(r"^\s+(?:-\[)?(?:\w+\.)?(\w+)[. ](test\w+)(?:\(\)|\])?\s*$")
CUT_SHORT = re.compile(r"Restarting after|exceeded execution time allowance|[Cc]rashed")
ERROR = re.compile(r"error: -\[(\w+)\.(\w+) (\w+)\] : (.*)")


# --- Which tests, on which Mac ---------------------------------------------

def find_tests(app_dir):
    """Every test as Target/Class/testName, in file order."""
    found = []
    for target in (UNIT, UI):
        folder = os.path.join(app_dir, target)
        for path, _, files in sorted(os.walk(folder)):
            for name in sorted(files):
                if not name.endswith(".swift"):
                    continue
                current = None
                with open(os.path.join(path, name), encoding="utf-8") as source:
                    for line in source:
                        cls = re.match(r"\s*(?:@\w+\s+)*(?:(?:final|public|open)\s+)*(?:class|extension)\s+(\w+)", line)
                        # Not "class func" and "class var", which are members.
                        if cls and cls.group(1) not in ("func", "var", "override"):
                            current = cls.group(1)
                        test = re.match(r"\s*(?:@\w+\s+)*func\s+(test\w*)\s*\(\s*\)", line)
                        if test and current and current not in SKIPPED_CLASSES:
                            found.append(f"{target}/{current}/{test.group(1)}")
    return found


def choose(tests, only):
    """The tests named in `only`: a target, a class, a test or Class/test each."""
    wanted = [w for w in re.split(r"[,\s]+", only) if w]
    if not wanted:
        return tests
    chosen = set()
    for want in wanted:
        hits = [t for t in tests if f"/{want}/" in f"/{t}/"]
        if not hits:
            sys.exit("::error::One of the names in 'only' matches no test on this branch.")
        chosen.update(hits)
    return [t for t in tests if t in chosen]


def share_out(tests, macs):
    """Splits the tests into one list per Mac, taking about the same time each."""
    unit = [t for t in tests if t.startswith(UNIT + "/")]
    ui = [t for t in tests if t.startswith(UI + "/")]
    shares, load = [[] for _ in range(macs)], [0] * macs
    if unit:
        shares[0] += unit
        load[0] += UNIT_WEIGHT
    for test in ui:
        mac = load.index(min(load))
        shares[mac].append(test)
        load[mac] += 1
    return shares


def macs_needed(tests):
    ui = sum(t.startswith(UI + "/") for t in tests)
    groups = ui + any(t.startswith(UNIT + "/") for t in tests)
    return max(1, min(MACS, groups))


# --- Running them -----------------------------------------------------------

def minutes(seconds):
    return f"{int(seconds) // 60}m {int(seconds) % 60:02d}s"


def newest_simulator():
    """The newest iPhone Pro Max, or the newest 13-inch iPad (a Pro before an Air)."""
    wanted = r"iPad (Pro|Air) 13-inch \(M(\d+)\)$" if IPAD else r"iPhone( )(\d+) Pro Max$"
    listing = json.loads(subprocess.check_output(["xcrun", "simctl", "list", "devices", "available", "--json"]))
    best = None
    for runtime, devices in listing["devices"].items():
        version = re.search(r"iOS-(\d+)-(\d+)", runtime)
        for device in devices:
            model = re.match(wanted, device["name"])
            if version and model:
                rank = (int(version.group(1)), int(version.group(2)), model.group(1) == "Pro", int(model.group(2)))
                if best is None or rank > best[0]:
                    best = (rank, device)
    if best is None:
        sys.exit(f"::error::No {'13-inch iPad' if IPAD else 'iPhone Pro Max'} simulator is installed.")
    return best[1]


def xcodebuild(app_dir, simulator, extra, limit, on_line):
    """Runs xcodebuild, giving each output line to on_line. False if it failed or ran out of time.

    xcodebuild sometimes hangs after its last test. Once on_line returns True,
    meaning everything is in, it gets a minute to exit and is then stopped.
    """
    command = ["xcodebuild", "-project", f"{APP}.xcodeproj", "-scheme", APP,
               "-destination", f"id={simulator}",
               "-derivedDataPath", os.path.join(os.environ.get("RUNNER_TEMP", "/tmp"), "derived"),
               "-parallel-testing-enabled", "NO", "CODE_SIGNING_ALLOWED=NO"] + extra
    # In a process group of its own, so that stopping it stops its helpers too:
    # one left behind would keep the output open and this script waiting.
    process = subprocess.Popen(command, cwd=app_dir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, errors="replace", start_new_session=True)

    def stop():
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    timers = [threading.Timer(limit, stop)]
    timers[0].start()
    for line in process.stdout:
        if on_line(line.rstrip("\n")) and len(timers) == 1:
            timers.append(threading.Timer(EXIT_SECONDS, stop))
            timers[1].start()
    code = process.wait()
    for timer in timers:
        timer.cancel()
    return code == 0


def run_tests(app_dir, simulator, tests, repeat, limit, label):
    """Runs the tests and returns {test: [{"ok", "skipped", "seconds", "errors"}, ...]}."""
    attempts, errors, tail = {}, {}, []
    expected = {t: sum(name.startswith(t + "/") for name in tests) for t in (UNIT, UI)}
    clean, target = set(), None
    listing, named, reasons = False, set(), []
    total, failed = len(tests) * repeat, 0

    def on_line(line):
        nonlocal failed, target, listing
        tail.append(line)
        del tail[:-40]
        if CUT_SHORT.search(line):
            reasons.append(line.strip()[:500])
        if line.startswith("Failing tests:"):
            listing = True
        elif listing and line.strip():
            name = FAILING.match(line)
            if name:
                named.add("/".join(name.groups()))
            elif not line[0].isspace():
                listing = False
        error = ERROR.search(line)
        if error:
            key = "/".join(error.group(1, 2, 3))
            errors.setdefault(key, []).append(error.group(4)[:500])
            return False
        # The app's own output can garble a test's result line. Xcode's total for
        # the target still shows that every one of its tests ran and passed.
        whole = EXECUTED.search(line)
        if whole and target and repeat == 1 and int(whole.group(1)) == expected[target]:
            clean.add(target)
        result = RESULT.search(line)
        if not result:
            return clean == {t for t in expected if expected[t]}
        target = result.group(1)
        key = "/".join(result.group(1, 2, 3))
        ok = result.group(4) != "failed"
        failed += not ok
        attempts.setdefault(key, []).append({
            "ok": ok, "skipped": result.group(4) == "skipped",
            "seconds": float(result.group(5)), "errors": errors.pop(key, [])})
        done = sum(map(len, attempts.values()))
        # Unit tests finish in milliseconds: print every tenth of them.
        if not ok or key.startswith(UI + "/") or done % 10 == 0 or done == total:
            print(f"{label}: {done} of {total} done, {done - failed} passed, {failed} failed", flush=True)
        return done >= total

    # A whole target or class would also work, but naming each test keeps every Mac to its own share.
    extra = ["test-without-building"] + [f"-only-testing:{t}" for t in tests]
    # Ends a stalled test after two minutes instead of losing the whole run.
    extra += ["-test-timeouts-enabled", "YES", "-default-test-execution-time-allowance", "120",
              "-maximum-test-execution-time-allowance", "180"]
    if COVERAGE:
        bundle = os.path.join(os.environ.get("RUNNER_TEMP", "/tmp"), f"run-{len(BUNDLES)}.xcresult")
        BUNDLES.append(bundle)
        extra += coverage_flags() + ["-resultBundlePath", bundle]
    if repeat > 1:
        extra += ["-test-iterations", str(repeat), "-test-repetition-relaunch-enabled", "YES"]
    finished = xcodebuild(app_dir, simulator, extra, limit, on_line)
    for test in tests:
        # Without this, a test that timed out and then passed would look like a clean pass.
        if test not in attempts and test.split("/", 1)[1] in named:
            attempts[test] = [{"ok": False, "skipped": False, "seconds": 0, "errors":
                               errors.pop(test, []) + (reasons[-3:] or ["Timed out or crashed"])}]
        if test not in attempts and test.split("/")[0] in clean:
            attempts[test] = [{"ok": True, "skipped": False, "seconds": 0, "errors": []}]
    return attempts, finished, tail


# The result bundles of this Mac's test runs, for the coverage.
BUNDLES = []


def coverage_flags():
    return ["-enableCodeCoverage", "YES"] if COVERAGE else []


def covered_lines(app_dir):
    """{file: {"lines": [every line of code], "run": [the ones that ran]}} for the app's own code.

    Coverage is an extra: if Xcode can't give it, the tests still count.
    """
    found = {}
    root = os.path.realpath(os.path.join(app_dir, APP)) + os.sep
    for bundle in BUNDLES:
        try:
            files = json.loads(subprocess.check_output(
                ["xcrun", "xccov", "view", "--archive", "--json", bundle], stderr=subprocess.DEVNULL, timeout=300))
        except (subprocess.SubprocessError, ValueError):
            print("::warning::Could not read the coverage of one run.")
            continue
        for path, lines in files.items():
            path = os.path.realpath(path)
            if not path.startswith(root):
                continue
            entry = found.setdefault(path[len(root):], {"lines": set(), "run": set()})
            for line in lines:
                if line.get("isExecutable"):
                    entry["lines"].add(line["line"])
                    if line.get("executionCount", 0) > 0:
                        entry["run"].add(line["line"])
    return {name: {key: sorted(value) for key, value in entry.items()} for name, entry in found.items()}


def coverage_summary(reports):
    """Joins every Mac's coverage. Returns (percent or None, lines for the summary)."""
    files = {}
    for report in reports:
        for name, entry in report.get("coverage", {}).items():
            joined = files.setdefault(name, (set(), set()))
            joined[0].update(entry["lines"])
            joined[1].update(entry["run"])
    total = sum(len(lines) for lines, _ in files.values())
    if not total:
        return None, []
    percent = 100 * sum(len(ran) for _, ran in files.values()) / total
    text = ["## Code covered", "", f"**{percent:.1f}%** of the app's code ran during these tests.", "",
            "| File | Covered | Lines that never ran |", "| --- | --- | --- |"]
    for name, (lines, ran) in sorted(files.items(), key=lambda f: len(f[1][1]) / max(1, len(f[1][0]))):
        spans = []
        for line in sorted(lines - ran):
            if spans and line == spans[-1][1] + 1:
                spans[-1][1] = line
            else:
                spans.append([line, line])
        missed = ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in spans)
        text.append(f"| {name} | {100 * len(ran) / max(1, len(lines)):.0f}% | {missed} |")
    return percent, text + [""]


def judge(attempts, repeat):
    """passed, unreliable (failed, then passed when run again), failed, skipped or missing."""
    if not attempts:
        return "missing"
    if all(a["skipped"] for a in attempts):
        return "skipped"
    if repeat > 1:
        if len(attempts) < repeat:
            return "failed"
        good = sum(a["ok"] for a in attempts)
        return "passed" if good == len(attempts) else "failed" if good == 0 else "unreliable"
    if all(a["ok"] for a in attempts):
        return "passed"
    return "unreliable" if attempts[-1]["ok"] else "failed"


def run(args):
    tests = share_out(choose(find_tests(args.app), args.only), args.macs)[args.mac - 1]
    report = {"mac": args.mac, "repeat": args.repeat, "times": {}, "tests": {}, "problem": None, "log": []}
    started = time.time()

    def clock(name, since):
        report["times"][name] = round(time.time() - since)
        print(f"{name}: {minutes(time.time() - since)}", flush=True)

    def save():
        report["times"]["Total"] = round(time.time() - started)
        with open(args.out, "w", encoding="utf-8") as out:
            json.dump(report, out, indent=1)

    save()
    print(f"Mac {args.mac} of {args.macs}: {len(tests)} tests", flush=True)
    device = newest_simulator()
    clock("Find the simulator", started)

    # The simulator starts up while the app builds.
    step = time.time()
    booting = subprocess.Popen(
        ["perl", "-e", "alarm shift; exec @ARGV", "900", "xcrun", "simctl", "bootstatus", device["udid"], "-b"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    build_log = []
    built = xcodebuild(args.app, device["udid"], ["build-for-testing"] + coverage_flags(), 1200, build_log.append)
    clock("Build", step)
    if not built:
        booting.kill()
        report["problem"] = "The app or its tests did not build"
        report["log"] = [l[:500] for l in build_log if "error:" in l][:40] or build_log[-40:]
        save()
        sys.exit("::error::The build failed. The errors are in the private results.")
    booted = booting.wait() == 0
    clock("Simulator ready (from the start of the build)", step)
    if not booted:
        print("::warning::The simulator did not report that it was ready. Trying the tests anyway.")

    step = time.time()
    attempts, finished, tail = run_tests(args.app, device["udid"], tests, args.repeat, 2100, f"Mac {args.mac}")
    clock("Tests", step)
    if not finished:
        report["log"] = [l[:500] for l in tail]

    # Failed tests, and any the run never reached, get one more go on the same Mac.
    again = [t for t in tests if not all(a["ok"] for a in attempts.get(t, [])) or t not in attempts]
    if again and args.repeat == 1:
        step = time.time()
        print(f"Running {len(again)} again", flush=True)
        second, _, _ = run_tests(args.app, device["udid"], again, 1, 600, f"Mac {args.mac}, second try")
        for test, more in second.items():
            attempts.setdefault(test, []).extend(more)
        clock("Second try", step)

    report["tests"] = {t: {"result": judge(attempts.get(t, []), args.repeat), "attempts": attempts.get(t, [])}
                       for t in tests}
    if COVERAGE:
        report["coverage"] = covered_lines(args.app)
    save()
    counts = count([report])
    print(f"Mac {args.mac} finished: {describe(counts)}")
    if counts["failed"] or counts["missing"] or (args.repeat > 1 and counts["unreliable"]):
        sys.exit("::error::Some tests failed. Their names are in the private results.")


# --- Reporting --------------------------------------------------------------

def count(reports):
    totals = dict.fromkeys(("passed", "unreliable", "failed", "missing", "skipped"), 0)
    for report in reports:
        for test in report["tests"].values():
            totals[test["result"]] += 1
    return totals


def describe(counts):
    words = {"passed": "passed", "unreliable": "unreliable", "failed": "failed",
             "missing": "did not run", "skipped": "skipped"}
    return ", ".join(f"{n} {words[k]}" for k, n in counts.items() if n or k in ("passed", "failed"))


def gh(path, method="GET", body=None, check=True):
    """Calls the GitHub API with gh (GH_TOKEN). Returns None on an error when check is False."""
    command = ["gh", "api", "-X", method, path]
    if body is not None:
        command += ["--input", "-"]
    result = subprocess.run(command, input=None if body is None else json.dumps(body),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if result.returncode == 0:
        return json.loads(result.stdout) if result.stdout.strip() else {}
    if check:
        code = re.search(r"HTTP \d+", result.stderr)
        sys.exit(f"::error::GitHub refused a request to {REPO} ({code.group(0) if code else 'no answer'}).")
    return None


def make_results_branch():
    """Creates the results branch with a history of its own, apart from the app's code."""
    if gh(f"repos/{REPO}/git/ref/heads/{RESULTS_BRANCH}", check=False) is not None:
        return
    text = ("# Test results\n\nWritten by the tests workflow in lovely-hub-provision. "
            "One folder per run. Never merge this branch.\n")
    tree = gh(f"repos/{REPO}/git/trees", "POST",
              {"tree": [{"path": "README.md", "mode": "100644", "type": "blob", "content": text}]})
    commit = gh(f"repos/{REPO}/git/commits", "POST", {"message": "Start the test results branch", "tree": tree["sha"]})
    # Another run may have just made it, which is fine.
    gh(f"repos/{REPO}/git/refs", "POST", {"ref": f"refs/heads/{RESULTS_BRANCH}", "sha": commit["sha"]}, check=False)


def save_file(path, text):
    """Adds a file to the results branch. The Macs finish together, so clashes are retried."""
    url = f"repos/{REPO}/contents/{path}"
    for attempt in range(8):
        body = {"message": f"Test results: {path} [skip ci]", "branch": RESULTS_BRANCH,
                "content": base64.b64encode(text.encode()).decode()}
        existing = gh(f"{url}?ref={RESULTS_BRANCH}", check=False)
        if existing:
            body["sha"] = existing["sha"]
        if gh(url, "PUT", body, check=False) is not None:
            return
        time.sleep(2 + attempt * 2)
    sys.exit("::error::Could not save the results to the app's repo.")


def folder(run_id):
    return f"runs/{run_id}"


def set_status(sha, state, description, url):
    gh(f"repos/{REPO}/statuses/{sha}", "POST",
       {"state": state, "context": STATUS, "description": description[:140], "target_url": url})


def upload(args):
    with open(args.out, encoding="utf-8") as saved:
        save_file(f"{folder(args.run_id)}/mac-{args.mac}.json", saved.read())


def summary(reports, absent, args):
    counts = count(reports)
    lines = [f"# {'iPad tests' if IPAD else 'Tests'} for `{args.branch}`", "", f"Commit {args.sha[:7]}: **{describe(counts)}**.",
             f"[Run log]({args.run_url})", ""]
    for mac in absent:
        lines += [f"**Mac {mac} sent no results.** It was cancelled, ran out of time or failed early.", ""]
    for report in reports:
        if report["problem"]:
            lines += [f"**Mac {report['mac']}: {report['problem']}.**", "", "```", *report["log"], "```", ""]
    for result, title in (("failed", "Failed"), ("missing", "Did not run"),
                          ("unreliable", "Unreliable (failed at least once, passed at least once)")):
        block = []
        for report in reports:
            for name, test in report["tests"].items():
                if test["result"] != result:
                    continue
                good = sum(a["ok"] for a in test["attempts"])
                block.append(f"- `{name}` passed {good} of {len(test['attempts'])}")
                errors = [e for a in test["attempts"] for e in a["errors"]]
                block += [f"  - {e}" for e in dict.fromkeys(errors)]
        if block:
            lines += [f"## {title}", "", *block, ""]
    lines += coverage_summary(reports)[1]
    lines += ["## Time on each Mac", ""]
    for report in reports:
        steps = ", ".join(f"{name.lower()} {minutes(s)}" for name, s in report["times"].items())
        lines.append(f"- Mac {report['mac']}: {steps}")
    slow = sorted(((a["seconds"], name) for r in reports for name, t in r["tests"].items() for a in t["attempts"]),
                  reverse=True)[:10]
    if slow:
        lines += ["", "## Slowest tests", ""] + [f"- {seconds:.0f}s `{name}`" for seconds, name in slow]
    return "\n".join(lines) + "\n", counts


def finish(args):
    reports, absent = [], []
    for mac in range(1, args.macs + 1):
        saved = gh(f"repos/{REPO}/contents/{folder(args.run_id)}/mac-{mac}.json?ref={RESULTS_BRANCH}", check=False)
        if saved is None:
            absent.append(mac)
        else:
            reports.append(json.loads(base64.b64decode(saved["content"])))
    text, counts = summary(reports, absent, args)
    path = f"{folder(args.run_id)}/summary.md"
    save_file(path, text)
    broken = absent or any(r["problem"] or not r["tests"] for r in reports)
    repeated = any(r["repeat"] > 1 for r in reports)
    passed = not (broken or counts["failed"] or counts["missing"] or (repeated and counts["unreliable"]))
    words = describe(counts) + (". Some Macs did not finish" if broken else "")
    percent = coverage_summary(reports)[0]
    if percent is not None:
        words += f". {percent:.0f}% of the code covered"
    set_status(args.sha, "success" if passed else "failure", words,
               f"https://github.com/{REPO}/blob/{RESULTS_BRANCH}/{path}")
    print(words)
    if "GITHUB_STEP_SUMMARY" in os.environ:
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
            out.write(f"### {words}\n\nTest names and errors: "
                      f"[private results](https://github.com/{REPO}/blob/{RESULTS_BRANCH}/{path})\n")
    if not passed:
        sys.exit(1)


def plan(args):
    macs = macs_needed(choose(find_tests(args.app), args.only))
    make_results_branch()
    set_status(args.sha, "pending", f"Running on {macs} Mac{'s' if macs > 1 else ''}", args.run_url)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        out.write(f"macs={macs}\nlist={json.dumps(list(range(1, macs + 1)))}\n")
    print(f"Testing {args.sha[:7]} on {macs} Macs")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("plan", "run", "upload", "finish"))
    parser.add_argument("--app", default="app", help="folder with the app's checkout")
    parser.add_argument("--only", default="")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--mac", type=int, default=1)
    parser.add_argument("--macs", type=int, default=1)
    parser.add_argument("--out", default="results.json")
    parser.add_argument("--sha", default="")
    parser.add_argument("--branch", default="")
    parser.add_argument("--run-id", default="")
    parser.add_argument("--run-url", default="")
    args = parser.parse_args()
    {"plan": plan, "run": run, "upload": upload, "finish": finish}[args.command](args)


if __name__ == "__main__":
    main()
