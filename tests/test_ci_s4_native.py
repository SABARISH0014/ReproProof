import re
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/ci.yml"


def mapping(text: str, indent: int) -> dict[str, str]:
    """Read block mapping entries at one indentation in this workflow."""
    entries = re.split(rf"(?m)^ {{{indent}}}([\w-]+):[ \t]*", text)
    keys = entries[1::2]
    assert len(keys) == len(set(keys)), "Duplicate workflow key"
    return dict(zip(keys, entries[2::2], strict=True))


def test_native_rust_job_is_dispatch_only_and_uploads_evidence() -> None:
    workflow = mapping(WORKFLOW.read_text(encoding="utf-8"), 0)
    assert "workflow_dispatch" in mapping(workflow["on"], 2)
    permissions = mapping(workflow["permissions"], 2)
    assert {key: value.strip() for key, value in permissions.items()} == {
        "contents": "read"
    }
    job_text = mapping(workflow["jobs"], 2)["s4-rust-amd64-native"]
    job = mapping(job_text, 4)
    assert job["if"].strip() == "github.event_name == 'workflow_dispatch'"
    assert job["runs-on"].strip() == "ubuntu-latest"
    assert "permissions" not in job
    assert not re.search(r"\bsecrets\b|github\.token", job_text, re.IGNORECASE)

    steps = re.split(r"(?m)^ {6}- ", job["steps"])[1:]
    assert steps[0].strip() == 'run: test "$(uname -m)" = x86_64'
    assert "persist-credentials: false" in steps[1]
    assert any(
        step.strip() == "run: python scripts/probe_toolchains.py --ecosystem rust "
        '--platform linux/amd64 --output-dir "$RUNNER_TEMP/s4"'
        for step in steps
    )
    (upload,) = [
        step for step in steps if step.startswith("uses: actions/upload-artifact@")
    ]
    fields = mapping(upload, 10)
    assert fields["name"].strip() == "s4-rust-amd64-native"
    assert fields["path"].strip() == "${{ runner.temp }}/s4/s4_rust_amd64.json"
    assert fields["if-no-files-found"].strip() == "error"
