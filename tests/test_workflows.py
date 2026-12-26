from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
RUN_BOT = ".github/workflows/run-bot.yml"
WATCHDOG = ".github/workflows/watchdog.yml"
CI = ".github/workflows/ci.yml"
SEGMENT_ACTION = ".github/actions/bot-segment/action.yml"

CHECKOUT = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
SETUP_PYTHON = "actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0"
UPLOAD_ARTIFACT = "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9"
SETUP_DENO = "denoland/setup-deno@22d081ff2d3a40755e97629de92e3bcbfa7cf2ed"
PINNED_ACTIONS = {CHECKOUT, SETUP_PYTHON, UPLOAD_ARTIFACT, SETUP_DENO}
LOCAL_SEGMENT = "./.github/actions/bot-segment"
SHA_REF_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-f]{40}$")

SEGMENT_SECRETS = {
    "bale_bot_token": "BALE_BOT_TOKEN",
    "allowed_user_ids": "ALLOWED_USER_IDS",
    "telegram_api_id": "TELEGRAM_API_ID",
    "telegram_api_hash": "TELEGRAM_API_HASH",
    "telegram_session": "TELEGRAM_SESSION",
    "state_encryption_key": "STATE_ENCRYPTION_KEY",
    "telegram_proxy": "TELEGRAM_PROXY",
    "youtube_proxy": "YOUTUBE_PROXY",
    "youtube_cookies": "YOUTUBE_COOKIES",
    "google_api_key": "GOOGLE_API_KEY",
    "google_cse_id": "GOOGLE_CSE_ID",
    "github_token": "GITHUB_TOKEN",
}


def load_yaml(relative: str) -> dict[str, Any]:
    data = yaml.safe_load((ROOT / relative).read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def triggers(data: dict[str, Any]) -> Any:
    return data["on"] if "on" in data else data[True]


def steps_of(data: dict[str, Any], job: str = "bot") -> list[dict[str, Any]]:
    steps = data["jobs"][job]["steps"]
    assert isinstance(steps, list)
    return steps


def find_step(steps: list[dict[str, Any]], needle: str) -> tuple[int, dict[str, Any]]:
    matches = [(index, step) for index, step in enumerate(steps) if needle in str(step.get("name", ""))]
    assert len(matches) == 1, f"expected exactly one step containing {needle!r}, found {len(matches)}"
    return matches[0]


def all_uses(data: dict[str, Any]) -> list[str]:
    found: list[str] = []
    steps = data.get("runs", {}).get("steps") if isinstance(data.get("runs"), dict) else None
    if isinstance(steps, list):
        found.extend(str(step["uses"]) for step in steps if isinstance(step, dict) and "uses" in step)
    for job in data.get("jobs", {}).values():
        for step in job.get("steps", []):
            if isinstance(step, dict) and "uses" in step:
                found.append(str(step["uses"]))
    return found


def test_all_remote_actions_are_pinned_to_known_shas() -> None:
    for relative in (RUN_BOT, WATCHDOG, CI, SEGMENT_ACTION):
        for ref in all_uses(load_yaml(relative)):
            if ref.startswith("./"):
                assert ref == LOCAL_SEGMENT, ref
                continue
            assert SHA_REF_RE.fullmatch(ref), f"{relative}: unpinned action reference {ref}"
            assert ref in PINNED_ACTIONS, f"{relative}: unexpected action {ref}"

    run_bot_uses = all_uses(load_yaml(RUN_BOT))
    for expected in (CHECKOUT, SETUP_PYTHON, SETUP_DENO):
        assert expected in run_bot_uses
    assert all_uses(load_yaml(SEGMENT_ACTION)) == [UPLOAD_ARTIFACT]
    for relative in (WATCHDOG, CI):
        uses = all_uses(load_yaml(relative))
        assert CHECKOUT in uses and SETUP_PYTHON in uses


def test_run_bot_triggers_permissions_and_concurrency() -> None:
    data = load_yaml(RUN_BOT)
    on = triggers(data)
    assert set(on) == {"workflow_dispatch"}
    inputs = on["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"reason", "parent_run_id"}
    for spec in inputs.values():
        assert spec["type"] == "string"
        assert spec["required"] is False
    assert data["permissions"] == {"contents": "read", "actions": "write"}
    assert data["concurrency"] == {"group": "bale-bot-single", "cancel-in-progress": False}


def test_run_bot_job_guards_and_budget() -> None:
    data = load_yaml(RUN_BOT)
    assert list(data["jobs"]) == ["bot"]
    job = data["jobs"]["bot"]
    assert job["runs-on"] == "ubuntu-latest"
    assert job["timeout-minutes"] == 360
    condition = str(job["if"])
    assert "vars.BOT_ENABLED == 'true'" in condition
    assert "github.ref_type == 'branch'" in condition
    assert "github.ref_name == github.event.repository.default_branch" in condition
    job_env = job.get("env", {})
    assert "secrets." not in yaml.safe_dump(job_env)
    assert job_env["PYTHONUTF8"] == "1"
    assert job_env["STATE_DIR"] == "data"


def test_run_bot_segments_are_bounded_and_restore_runs_first() -> None:
    steps = steps_of(load_yaml(RUN_BOT))
    anchor_index, anchor = find_step(steps, "Anchor session deadline")
    assert anchor_index == 0
    assert anchor["id"] == "session"
    assert "345 * 60" in anchor["run"]
    assert "deadline_epoch" in anchor["run"]
    assert "secrets." not in anchor["run"]

    segment_indexes = [index for index, step in enumerate(steps) if step.get("uses") == LOCAL_SEGMENT]
    assert len(segment_indexes) == 7
    for number, index in enumerate(segment_indexes, start=1):
        step = steps[index]
        assert step["name"] == f"Run bot segment {number}"
        assert step["if"] == "${{ vars.BOT_ENABLED == 'true' }}"
        with_block = step["with"]
        assert with_block["segment"] == str(number)
        assert with_block["segment_seconds"] == "3000"
        assert with_block["deadline_epoch"] == "${{ steps.session.outputs.deadline_epoch }}"
        for input_name, secret_name in SEGMENT_SECRETS.items():
            assert with_block[input_name] == f"${{{{ secrets.{secret_name} }}}}"
    assert anchor_index < segment_indexes[0]
    total_segment_seconds = 7 * 3000
    # Seven 50-minute segments cover the 345-minute absolute deadline, which stops the last segment early.
    assert total_segment_seconds >= 345 * 60
    assert 345 * 60 < 360 * 60

    restore_index, restore = find_step(steps, "Restore newest encrypted checkpoint")
    assert restore_index < segment_indexes[0]
    assert "scripts/restore_state.py" in restore["run"]
    assert "--workflow run-bot.yml" in restore["run"]
    assert restore["env"]["STATE_ENCRYPTION_KEY"] == "${{ secrets.STATE_ENCRYPTION_KEY }}"
    assert restore["env"]["GITHUB_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}"
    assert "secrets." not in restore["run"]


def test_run_bot_dispatches_successor_after_segments() -> None:
    steps = steps_of(load_yaml(RUN_BOT))
    dispatch_index, dispatch = find_step(steps, "Dispatch successor run")
    segment_indexes = [index for index, step in enumerate(steps) if step.get("uses") == LOCAL_SEGMENT]
    assert dispatch_index > segment_indexes[-1]
    condition = str(dispatch["if"])
    assert "success()" in condition
    assert "vars.BOT_ENABLED == 'true'" in condition
    assert "github.ref_type == 'branch'" in condition
    assert "github.ref_name == github.event.repository.default_branch" in condition
    run_text = dispatch["run"]
    assert "scripts/dispatch_next.py" in run_text
    assert "--workflow run-bot.yml" in run_text
    assert "secrets." not in run_text
    assert dispatch["env"]["BOT_ENABLED"] == "${{ vars.BOT_ENABLED }}"
    assert dispatch["env"]["GITHUB_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}"


def test_run_bot_has_no_secret_logging_or_keepalive_commits() -> None:
    steps = steps_of(load_yaml(RUN_BOT))
    for step in steps:
        run_text = str(step.get("run", ""))
        assert "secrets." not in run_text
        assert "$BALE_BOT_TOKEN" not in run_text
        assert "ALLOWED_USER_IDS" not in run_text
        for forbidden in ("git push", "git commit", "git add", "git tag", "keepalive"):
            assert forbidden not in run_text


def test_segment_action_inputs_and_steps() -> None:
    data = load_yaml(SEGMENT_ACTION)
    assert data["runs"]["using"] == "composite"
    inputs = data["inputs"]
    expected_inputs = {"segment", "deadline_epoch", "segment_seconds", *SEGMENT_SECRETS}
    assert set(inputs) == expected_inputs
    assert inputs["segment"]["required"] is True
    assert inputs["deadline_epoch"]["required"] is True
    assert inputs["segment_seconds"]["default"] == "3000"
    for name in SEGMENT_SECRETS:
        assert inputs[name]["required"] is False

    steps = data["runs"]["steps"]
    run_index, run_step = find_step(steps, "Run bot segment")
    assert run_step["run"] == "python -m bale_bot"
    env = run_step["env"]
    assert env["BOT_DEADLINE_EPOCH"] == "${{ inputs.deadline_epoch }}"
    assert env["SEGMENT_SECONDS"] == "${{ inputs.segment_seconds }}"
    for input_name in SEGMENT_SECRETS:
        env_key = SEGMENT_SECRETS[input_name]
        assert env[env_key] == f"${{{{ inputs.{input_name} }}}}"

    seal_index, seal_step = find_step(steps, "Seal encrypted state checkpoint")
    assert "always()" in str(seal_step["if"])
    assert "scripts/state_snapshot.py" in seal_step["run"]
    assert "data/state.db" in seal_step["run"]
    assert "checkpoint/state.db.enc" in seal_step["run"]
    assert seal_step["env"]["STATE_ENCRYPTION_KEY"] == "${{ inputs.state_encryption_key }}"
    assert "inputs." not in seal_step["run"]

    upload_index, upload_step = find_step(steps, "Upload encrypted checkpoint artifact")
    assert "always()" in str(upload_step["if"])
    assert upload_step["uses"] == UPLOAD_ARTIFACT
    with_block = upload_step["with"]
    assert with_block["name"] == "bale-state-${{ github.run_id }}-${{ github.run_attempt }}-${{ inputs.segment }}"
    assert with_block["path"] == "checkpoint/state.db.enc"
    assert with_block["if-no-files-found"] == "ignore"
    assert with_block["retention-days"] == 2

    prune_index, prune_step = find_step(steps, "Prune old encrypted checkpoint artifacts")
    assert "always()" in str(prune_step["if"])
    assert "scripts/prune_artifacts.py" in prune_step["run"]
    assert "--keep 14" in prune_step["run"]
    assert "--max-delete 20" in prune_step["run"]
    assert "--prefix \"bale-state-\"" in prune_step["run"]
    assert prune_step["env"]["GITHUB_TOKEN"] == "${{ github.token }}"
    assert "inputs." not in prune_step["run"]
    assert run_index < seal_index < upload_index < prune_index

    dumped = yaml.safe_dump(data)
    assert "secrets." not in dumped
    for step in steps:
        assert "secrets." not in str(step.get("run", ""))
        assert "inputs." not in str(step.get("run", ""))


def test_watchdog_workflow() -> None:
    data = load_yaml(WATCHDOG)
    on = triggers(data)
    assert set(on) == {"schedule", "workflow_dispatch"}
    assert on["schedule"] == [{"cron": "5-59/15 * * * *"}]
    assert data["permissions"] == {"contents": "read", "actions": "write"}
    assert data["concurrency"] == {"group": "bale-bot-watchdog", "cancel-in-progress": False}

    assert list(data["jobs"]) == ["watchdog"]
    job = data["jobs"]["watchdog"]
    assert job["runs-on"] == "ubuntu-latest"
    assert 1 <= job["timeout-minutes"] <= 15
    condition = str(job["if"])
    assert "vars.BOT_ENABLED == 'true'" in condition
    assert "github.ref_type == 'branch'" in condition
    assert "github.ref_name == github.event.repository.default_branch" in condition

    steps = job["steps"]
    _, check = find_step(steps, "Check bot run and dispatch if needed")
    assert "scripts/watchdog.py" in check["run"]
    assert "--workflow run-bot.yml" in check["run"]
    assert "secrets." not in check["run"]
    assert check["env"]["BOT_ENABLED"] == "${{ vars.BOT_ENABLED }}"
    assert check["env"]["GITHUB_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}"
    for step in steps:
        run_text = str(step.get("run", ""))
        assert "secrets." not in run_text
        assert "git push" not in run_text and "git commit" not in run_text


def test_ci_workflow_runs_lint_tests_and_yaml_validation() -> None:
    data = load_yaml(CI)
    on = triggers(data)
    assert set(on) == {"push", "pull_request"}
    assert data["permissions"] == {"contents": "read"}
    job = data["jobs"]["test"]
    assert job["runs-on"] == "ubuntu-latest"
    assert job["timeout-minutes"] <= 30
    steps = job["steps"]

    install = next(step for step in steps if "pip install" in str(step.get("run", "")))
    assert "-r requirements.txt" in install["run"]
    lint = next(step for step in steps if "ruff check" in str(step.get("run", "")))
    assert "python -m ruff check ." in lint["run"]
    compile_step = next(step for step in steps if "compileall" in str(step.get("run", "")))
    assert "bale_bot scripts" in compile_step["run"]

    yaml_step = next(step for step in steps if "yaml.safe_load" in str(step.get("run", "")))
    assert "YAML" in yaml_step["name"]
    assert ".github" in yaml_step["run"]

    pytest_step = next(step for step in steps if "pytest" in str(step.get("run", "")))
    assert "python -m pytest -q" in pytest_step["run"]
    assert pytest_step["env"]["PYTHONUTF8"] == "1"
    assert pytest_step["env"]["PYTHONIOENCODING"] == "utf-8"

    dumped = yaml.safe_dump(data)
    assert "secrets." not in dumped
    assert "BALE_BOT_TOKEN" not in dumped


def test_requirements_are_fully_pinned() -> None:
    lines = [
        line.strip()
        for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert lines
    for line in lines:
        assert re.fullmatch(r"[A-Za-z0-9_.\-\[\]]+==[^\s;]+", line), f"unpinned requirement: {line}"
    names = {re.split(r"==", line)[0].lower(): line for line in lines}
    for required in (
        "aiohttp",
        "beautifulsoup4",
        "cryptography",
        "ddgs",
        "feedparser",
        "python-socks",
        "telethon",
        "yt-dlp",
        "yt-dlp-ejs",
        "pytest",
        "pytest-asyncio",
        "ruff",
        "pyyaml",
    ):
        assert required in names, f"missing requirement: {required}"


def test_repository_hygiene_and_no_committed_secrets() -> None:
    ignore_lines = {
        line.strip() for line in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines() if line.strip()
    }
    for entry in (".venv/", ".env", ".telegram-session", "data/", "tmp/", "checkpoint/", "*.session", "*.session-journal"):
        assert entry in ignore_lines

    for forbidden in (".env", ".telegram-session", "data", "checkpoint"):
        assert not (ROOT / forbidden).exists(), f"forbidden path exists: {forbidden}"

    skipped_dirs = {".venv", ".git", "tmp", ".pytest_cache", ".ruff_cache", "__pycache__"}
    stack = [ROOT]
    while stack:
        current = stack.pop()
        for entry in current.iterdir():
            if entry.is_dir():
                if entry.name not in skipped_dirs:
                    stack.append(entry)
                continue
            assert entry.suffix != ".session", f"session file present: {entry}"
            assert not entry.name.endswith(".session-journal"), f"session journal present: {entry}"

    bale_token_re = re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{25,}\b")
    scanned = [
        *(ROOT / "bale_bot").glob("*.py"),
        *(ROOT / "bale_bot" / "services").glob("*.py"),
        *(ROOT / "scripts").glob("*.py"),
        *(ROOT / ".github" / "workflows").glob("*.yml"),
        *(ROOT / ".github" / "actions" / "bot-segment").glob("*.yml"),
        ROOT / ".env.example",
        ROOT / "pyproject.toml",
        ROOT / "requirements.txt",
    ]
    for path in scanned:
        text = path.read_text(encoding="utf-8")
        assert not bale_token_re.search(text), f"token-like value in {path}"
        if path != ROOT / ".env.example":
            assert "BALE_BOT_TOKEN=" not in text, f"unexpected token assignment in {path}"
