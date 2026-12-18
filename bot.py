"""Run configured checks and propose a small, verified Gemini patch."""
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path, PurePosixPath

MODELS = ["gemini-3.8-flash", "gemini-3.5-flash-lite"]
PATCH = Path(os.environ.get("PATCH_FILE", "fix.patch"))
EDITABLE_EXTENSIONS = {".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".html", ".css", ".scss"}
BLOCKED_PARTS = {"tests", "test", "__tests__", "node_modules", "dist", "build", ".github", "tools", "scripts", "vendor"}
SECRET_LITERAL = re.compile(
    r"""(?i)\b(?:api[_-]?key|secret[_-]?key|password|passwd|token|email_password)\b\s*[:=]\s*["'][^"'\r\n]{12,}["']"""
)


def run(cmd, input_text=None):
    env = {k: v for k, v in os.environ.items() if k != "GEMINI_API_KEY"}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        cmd, input=input_text, capture_output=True, text=True,
        env=env, timeout=600
    )


def checks():
    try:
        specs = json.loads(os.environ["BUGBOT_CHECKS"])
    except (KeyError, json.JSONDecodeError) as exc:
        sys.exit(f"Invalid BUGBOT_CHECKS configuration: {exc}")
    if not isinstance(specs, list) or not specs:
        sys.exit("BUGBOT_CHECKS must be a non-empty JSON list of command arrays.")

    outputs = []
    passed = True
    for spec in specs:
        if not isinstance(spec, list) or not spec or not all(isinstance(x, str) for x in spec):
            sys.exit("Each BUGBOT_CHECKS entry must be a command array.")
        result = run(spec)
        outputs.append("$ " + " ".join(spec) + "\n" + result.stdout + result.stderr)
        passed = passed and result.returncode == 0
    return passed, "\n".join(outputs)


def tracked_files():
    result = run(["git", "ls-files", "-z"])
    return [p for p in result.stdout.split("\0") if p]


def is_test(path):
    p = PurePosixPath(path)
    return (
        any(part.lower() in BLOCKED_PARTS for part in p.parts)
        or p.name.lower().startswith("test_")
        or ".test." in p.name.lower()
        or ".spec." in p.name.lower()
        or p.name.lower() in {"bot.py", "conftest.py"}
    )


def is_editable(path):
    p = PurePosixPath(path)
    return (
        not p.is_absolute()
        and ".." not in p.parts
        and p.suffix.lower() in EDITABLE_EXTENSIONS
        and not is_test(path)
    )


def python_import_targets(test_path, tracked):
    found = []
    try:
        tree = __import__("ast").parse(Path(test_path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, SyntaxError):
        return found
    modules = []
    for node in __import__("ast").walk(tree):
        if isinstance(node, __import__("ast").ImportFrom):
            if node.module:
                modules.append(node.module)
        elif isinstance(node, __import__("ast").Import):
            modules.extend(alias.name for alias in node.names)
    for module in modules:
        stem = module.replace(".", "/")
        for candidate in (stem + ".py", stem + "/__init__.py"):
            found.extend(p for p in tracked if p == candidate or p.endswith("/" + candidate))
    return found


def pick_files(report):
    tracked = tracked_files()
    direct = [p for p in tracked if is_editable(p) and p in report]
    context = [p for p in tracked if is_test(p) and p in report]
    for test_path in list(context):
        if test_path.lower().endswith(".py"):
            direct.extend(p for p in python_import_targets(test_path, tracked) if is_editable(p))
    direct = list(dict.fromkeys(direct))[:4]
    context = list(dict.fromkeys(context))[:3]
    safe = []
    for path in direct:
        try:
            content = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        if SECRET_LITERAL.search(content):
            print(f"Skipped {path}: possible hard-coded credential detected.")
            continue
        safe.append(path)
    return safe, context


def line_numbers(path, report):
    pattern = re.compile(re.escape(path) + r"[:(](\d+)")
    return sorted({int(m.group(1)) for m in pattern.finditer(report)})


def render_file(path, report, limit):
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    if len("\n".join(lines)) <= limit:
        return f"=== {path} (complete file) ===\n" + "\n".join(lines)
    centers = line_numbers(path, report) or [1]
    ranges = []
    for center in centers[:4]:
        start, end = max(1, center - 12), min(len(lines), center + 12)
        if ranges and start <= ranges[-1][1] + 2:
            ranges[-1] = (ranges[-1][0], max(ranges[-1][1], end))
        else:
            ranges.append((start, end))
    chunks = []
    for start, end in ranges:
        chunks.append(
            f"=== {path} lines {start}-{end} ===\n"
            + "\n".join(f"{n}: {lines[n - 1]}" for n in range(start, end + 1))
        )
    return "\n".join(chunks)

def ask(model, prompt):
    body = {
        "contents": [
            {"parts": [{"text": prompt}]}
        ],
        "generationConfig": {
            "responseMimeType": "application/json",
        },
    }

    request = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": os.environ["GEMINI_API_KEY"],
        },
    )

    with urllib.request.urlopen(request, timeout=120) as response:
        data = json.load(response)

    parts = data["candidates"][0]["content"]["parts"]

    return json.loads(
        "".join(part.get("text", "") for part in parts)
    )


def call_gemini(prompt):

    if not os.environ.get("GEMINI_API_KEY"):
        sys.exit("Missing GEMINI_API_KEY Actions secret.")

    for model in MODELS:

        for attempt in range(4):

            try:
                print(
                    f"Trying {model} | Attempt {attempt + 1}/4"
                )

                return ask(model, prompt)

            except urllib.error.HTTPError as exc:

                print(f"{model}: HTTP {exc.code}")

                if exc.code == 404:
                    break

                if exc.code not in (429, 500, 502, 503, 504):
                    raise

            except (
                TimeoutError,
                urllib.error.URLError,
                ConnectionError
            ) as exc:

                print(f"{model}: Network error: {exc}")

            if attempt < 3:
                delay = min(15 * (2 ** attempt), 90)

                print(f"Retrying in {delay} seconds...")
                time.sleep(delay)

            else:
                print(f"{model} failed. Trying fallback model.")

    sys.exit(
        "All Gemini models failed. Please rerun the workflow later."
    )

def patch_paths(patch, editable):
    if not patch.startswith("diff --git "):
        return []
    if re.search(r"(?m)^(?:new file mode|deleted file mode|rename from|rename to|new mode|deleted mode)\b", patch):
        return []
    old_paths = re.findall(r"(?m)^--- a/(.+)$", patch)
    new_paths = re.findall(r"(?m)^\+\+\+ b/(.+)$", patch)
    if not old_paths or len(old_paths) != len(new_paths) or old_paths != new_paths:
        return []
    paths = list(dict.fromkeys(new_paths))
    if not paths or len(paths) > 4 or any(path not in editable or not is_editable(path) for path in paths):
        return []
    return paths


def main():
    passed, report = checks()
    if passed:
        print("All configured checks pass. Nothing to fix.")
        return

    editable, context = pick_files(report)
    if not editable:
        sys.exit("No safe source files matched the failure output.")

    sections = []
    budget = 30000
    for path in editable:
        block = render_file(path, report, 12000)
        if len(block) > budget:
            block = render_file(path, report, 4000)
        sections.append(block)
        budget -= len(block)
        if budget <= 0:
            break
    for path in context:
        try:
            block = render_file(path, report, 5000)
        except (OSError, UnicodeError):
            continue
        if len(block) <= budget:
            sections.append(block)
            budget -= len(block)

    prompt = (
        "Fix the smallest issue that caused these configured checks to fail. "
        "Preserve behavior and security. Do not change tests, workflow files, tools, "
        "dependencies, or credentials. Only edit the listed editable source files. "
        "Return JSON with one field: {\"patch\":\"...\"}. The value must be a standard "
        "git diff patch beginning with 'diff --git a/path b/path', with existing "
        "file paths only. No code fences. If uncertain, return {\"patch\":\"\"}.\n\n"
        f"CHECK OUTPUT:\n{report[-10000:]}\n\n"
        f"EDITABLE SOURCE CONTEXT:\n{chr(10).join(sections)}"
    )
    answer = call_gemini(prompt)
    patch = answer.get("patch", "")
    paths = patch_paths(patch, set(editable))
    if not paths:
        print("No safe patch was suggested.")
        return

    check_patch = run(["git", "apply", "--check", "--whitespace=nowarn", "-"], patch)
    if check_patch.returncode != 0:
        print("Gemini patch did not apply cleanly.")
        return
    apply_patch = run(["git", "apply", "--whitespace=nowarn", "-"], patch)
    if apply_patch.returncode != 0:
        print("Gemini patch could not be applied.")
        return

    passed, second_report = checks()
    if not passed:
        run(["git", "checkout", "--", *paths])
        print("The suggested fix failed a check and was discarded.\n" + second_report[-3000:])
        return

    diff = subprocess.run(
        ["git", "diff", "--binary", "--", *paths],
        capture_output=True, text=True, timeout=60
    ).stdout
    if not diff:
        print("No verified changes were produced.")
        return
    PATCH.parent.mkdir(parents=True, exist_ok=True)
    PATCH.write_text(diff, encoding="utf-8")
    print("Verified patch saved.")


if __name__ == "__main__":
    main()
