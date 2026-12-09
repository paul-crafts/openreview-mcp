import hashlib
import json
import subprocess
import sys
from pathlib import Path

GATE = Path(__file__).resolve().parent.parent / "hooks" / "send_gate.py"


def _sha(text: str) -> str:
    return hashlib.sha256(text.replace("\r\n", "\n").strip().encode("utf-8")).hexdigest()


def _run_gate(payload: dict, env_extra: dict | None = None) -> subprocess.CompletedProcess:
    import os

    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-I", str(GATE)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
    )


def _write_ledger(tmp_path: Path, body: str, subject: str = "Discussion follow-up") -> Path:
    ledger = tmp_path / "ac_discussion" / "messages" / "ledger.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    h = _sha(body)
    entries = [
        {
            "event": "verified",
            "id": "p42_r1",
            "paper": "42",
            "sha256": h,
            "subject": subject,
            "to": ["ABCD"],
            "ts": "2026-01-01T00:00:00Z",
        },
        {
            "event": "approved",
            "id": "p42_r1",
            "paper": "42",
            "sha256": h,
            "ts": "2026-01-01T00:05:00Z",
        },
    ]
    ledger.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
    return ledger


def _valid_forum_payload(tmp_path: Path, body: str, subject: str = "Discussion follow-up") -> dict:
    return {
        "tool_name": "mcp__openreview__post_forum_message",
        "tool_input": {
            "venue_id": "ICLR.cc/2026/Conference",
            "submission_id_or_number": 42,
            "comment": body,
            "title": subject,
            "readers": "reviewers",
            "signature": "ICLR.cc/2026/Conference/Submission42/Area_Chair_1234",
            "dry_run": False,
        },
        "cwd": str(tmp_path),
    }


def test_dry_run_passes(tmp_path):
    payload = _valid_forum_payload(tmp_path, "hello")
    payload["tool_input"]["dry_run"] = True
    r = _run_gate(payload)
    assert r.returncode == 0


def test_bulk_tool_blocked(tmp_path):
    r = _run_gate(
        {
            "tool_name": "mcp__openreview__send_reminders",
            "tool_input": {"venue_id": "ICLR.cc/2026/Conference", "dry_run": False},
            "cwd": str(tmp_path),
        }
    )
    assert r.returncode == 2
    assert "not allowed" in r.stderr


def test_pi_session_jsonl_approval_passes(tmp_path):
    body = "Please respond to the authors' rebuttal."
    _write_ledger(tmp_path, body)
    session = tmp_path / "pi-session.jsonl"
    session.write_text(
        "\n".join(
            [
                json.dumps({"type": "session", "version": 3, "id": "abc", "cwd": str(tmp_path)}),
                json.dumps(
                    {
                        "type": "message",
                        "id": "m1",
                        "parentId": None,
                        "message": {"role": "user", "content": "Looks good, please send p42_r1"},
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    payload = _valid_forum_payload(tmp_path, body)
    payload["transcript_path"] = str(session)
    r = _run_gate(payload)
    assert r.returncode == 0, r.stderr


def test_pi_session_env_var_fallback_passes(tmp_path):
    body = "Please respond to the authors' rebuttal."
    _write_ledger(tmp_path, body)
    session = tmp_path / "pi-session.jsonl"
    session.write_text(
        json.dumps(
            {
                "type": "message",
                "id": "m1",
                "parentId": None,
                "message": {"role": "user", "content": [{"type": "text", "text": "send p42_r1 now"}]},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    payload = _valid_forum_payload(tmp_path, body)
    r = _run_gate(payload, env_extra={"PI_SESSION_FILE": str(session)})
    assert r.returncode == 0, r.stderr


def test_user_texts_payload_from_pi_extension_passes_and_blocks(tmp_path):
    body = "Please respond to the authors' rebuttal."
    _write_ledger(tmp_path, body)
    payload = _valid_forum_payload(tmp_path, body)
    payload["user_texts"] = ["looks good, send p42_r1"]
    r = _run_gate(payload)
    assert r.returncode == 0, r.stderr

    payload["user_texts"] = ["looks good, hold off for now"]
    r2 = _run_gate(payload)
    assert r2.returncode == 2
    assert "p42_r1" in r2.stderr


def test_claude_transcript_still_passes(tmp_path):
    body = "Please respond to the authors' rebuttal."
    _write_ledger(tmp_path, body)
    transcript = tmp_path / "claude.jsonl"
    transcript.write_text(
        json.dumps({"type": "user", "message": {"content": "go ahead and send p42_r1"}}) + "\n",
        encoding="utf-8",
    )
    payload = _valid_forum_payload(tmp_path, body)
    payload["transcript_path"] = str(transcript)
    r = _run_gate(payload)
    assert r.returncode == 0, r.stderr
