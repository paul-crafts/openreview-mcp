import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from openreview_mcp.server import (
    _meta_review_field_specs,
    _signature_allowed,
    _validate_meta_review_content,
    get_meta_review_form,
    submit_meta_review,
)

VENUE = "ICLR.cc/2027/Conference"
SIG = f"{VENUE}/Submission1234/Area_Chair_abcd"


def make_invitation(open_=True, readers=None, extra_content=None):
    now = time.time() * 1000
    content = {
        "metareview": {
            "order": 1,
            "description": "Your evaluation",
            "value": {"param": {"type": "string", "maxLength": 5000, "markdown": True}},
        },
        "recommendation": {
            "order": 2,
            "value": {"param": {"type": "string", "enum": ["Accept (Oral)", "Accept (Poster)", "Reject"]}},
        },
        "confidence": {
            "order": 3,
            "value": {
                "param": {
                    "type": "integer",
                    "enum": [{"value": 5, "description": "5: certain"}, {"value": 4, "description": "4: confident"}],
                }
            },
        },
    }
    content.update(extra_content or {})
    return SimpleNamespace(
        id=f"{VENUE}/Submission1234/-/Meta_Review",
        cdate=now - 1e6,
        duedate=None,
        expdate=(now + 1e6) if open_ else (now - 1e3),
        edit={
            "signatures": {
                "param": {
                    "items": [
                        {"prefix": f"{VENUE}/Submission1234/Area_Chair_.*", "optional": True},
                        {"value": f"{VENUE}/Program_Chairs", "optional": True},
                    ]
                }
            },
            "note": {
                "id": {"param": {"withInvitation": "x", "optional": True}},
                "forum": "FORUM1234AB",
                "replyto": "FORUM1234AB",
                "signatures": ["${3/signatures}"],
                "readers": readers
                or [f"{VENUE}/Program_Chairs", f"{VENUE}/Submission1234/Senior_Area_Chairs", "${5/signatures}"],
                "writers": [VENUE, "${3/signatures}"],
                "content": content,
            },
        },
    )


def make_sub(venueid=f"{VENUE}/Submission"):
    return SimpleNamespace(
        id="FORUM1234AB",
        forum="FORUM1234AB",
        number=1234,
        content={"title": {"value": "A paper"}, "venueid": {"value": venueid}},
    )


@pytest.fixture
def env():
    client = MagicMock()
    inv = make_invitation()
    client.get_invitation.return_value = inv
    client.get_notes.return_value = []
    client.post_note_edit.return_value = {"note": {"id": "NEWNOTE"}}
    sub = make_sub()
    with patch("openreview_mcp.server.get_client", return_value=client), patch(
        "openreview_mcp.server._resolve_submission", return_value=sub
    ), patch("openreview_mcp.server._discover_ac_signature", return_value=SIG):
        yield SimpleNamespace(client=client, inv=inv, sub=sub)


GOOD = {"metareview": "Text.", "recommendation": "Reject", "confidence": 4}


def test_field_specs_read_the_form():
    specs = {s["name"]: s for s in _meta_review_field_specs(make_invitation())}
    assert list(specs) == ["metareview", "recommendation", "confidence"]
    assert specs["metareview"]["max_length"] == 5000 and specs["metareview"]["required"]
    assert [o["value"] for o in specs["recommendation"]["options"]] == ["Accept (Oral)", "Accept (Poster)", "Reject"]
    assert [o["value"] for o in specs["confidence"]["options"]] == [5, 4]


def test_validate_ok_and_coerces_integer_strings():
    specs = _meta_review_field_specs(make_invitation())
    clean, errors, _ = _validate_meta_review_content(specs, {**GOOD, "confidence": "4"})
    assert errors == [] and clean["confidence"] == 4


def test_validate_reports_every_problem():
    specs = _meta_review_field_specs(make_invitation())
    _, errors, _ = _validate_meta_review_content(
        specs, {"metareview": "x" * 5001, "recommendation": "Borderline", "extra": "y"}
    )
    text = " | ".join(errors)
    assert "over the limit of 5000" in text
    assert "'Borderline' is not an allowed option" in text
    assert "Unknown field 'extra'" in text
    assert "Missing required field 'confidence'" in text


def test_optional_field_may_be_left_out():
    inv = make_invitation(extra_content={"note": {"order": 4, "value": {"param": {"type": "string", "optional": True}}}})
    specs = _meta_review_field_specs(inv)
    clean, errors, _ = _validate_meta_review_content(specs, GOOD)
    assert errors == [] and "note" not in clean


def test_signature_allowed_by_prefix_and_value():
    inv = make_invitation()
    assert _signature_allowed(inv, SIG) is True
    assert _signature_allowed(inv, f"{VENUE}/Program_Chairs") is True
    assert _signature_allowed(inv, "~Some_One1") is False


def test_dry_run_previews_and_does_not_post(env):
    r = submit_meta_review(VENUE, 1234, content=GOOD)
    assert r["status"] == "preview" and r["action"] == "create"
    assert r["signature"] == SIG
    assert r["readers"] == [f"{VENUE}/Program_Chairs", f"{VENUE}/Submission1234/Senior_Area_Chairs", SIG]
    assert len(r["content_sha256"]) == 64
    env.client.post_note_edit.assert_not_called()


def test_dry_run_flags_invalid_content(env):
    r = submit_meta_review(VENUE, 1234, content={"metareview": "t", "recommendation": "Maybe", "confidence": 4})
    assert r["status"] == "invalid" and any("Maybe" in e for e in r["errors"])


def test_content_files_are_read_exactly(env, tmp_path):
    f = tmp_path / "mr.md"
    f.write_text("**Summary of the paper.** Text with `ids`.\n\n", encoding="utf-8")
    r = submit_meta_review(
        VENUE, 1234, content={"recommendation": "Reject", "confidence": 4}, content_files={"metareview": str(f)}
    )
    assert r["status"] == "preview"
    assert r["content"]["metareview"] == "**Summary of the paper.** Text with `ids`."


def test_field_in_content_and_file_is_refused(env, tmp_path):
    f = tmp_path / "mr.md"
    f.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match="both"):
        submit_meta_review(VENUE, 1234, content=GOOD, content_files={"metareview": str(f)})


def test_real_post_needs_the_dry_run_hash(env):
    with pytest.raises(ValueError, match="confirm_sha256"):
        submit_meta_review(VENUE, 1234, content=GOOD, dry_run=False)
    with pytest.raises(ValueError, match="confirm_sha256"):
        submit_meta_review(VENUE, 1234, content=GOOD, dry_run=False, confirm_sha256="0" * 64)
    env.client.post_note_edit.assert_not_called()


def test_real_post_sends_only_content_and_signature(env):
    digest = submit_meta_review(VENUE, 1234, content=GOOD)["content_sha256"]
    r = submit_meta_review(VENUE, 1234, content=GOOD, dry_run=False, confirm_sha256=digest)
    assert r["status"] == "success" and r["note_id"] == "NEWNOTE"
    kwargs = env.client.post_note_edit.call_args.kwargs
    assert kwargs["invitation"] == env.inv.id and kwargs["signatures"] == [SIG]
    note = kwargs["note"]
    assert note.content["recommendation"]["value"] == "Reject"
    assert note.content["confidence"]["value"] == 4
    # forum, replyto, readers and writers are fixed by the invitation: not sent
    assert not note.readers and not note.writers and not note.forum


def test_changed_text_changes_the_hash(env):
    a = submit_meta_review(VENUE, 1234, content=GOOD)["content_sha256"]
    b = submit_meta_review(VENUE, 1234, content={**GOOD, "metareview": "Other."})["content_sha256"]
    assert a != b
    with pytest.raises(ValueError, match="confirm_sha256"):
        submit_meta_review(VENUE, 1234, content={**GOOD, "metareview": "Other."}, dry_run=False, confirm_sha256=a)


def test_existing_meta_review_must_be_updated_by_id(env):
    existing = SimpleNamespace(
        id="OLD", signatures=[SIG], readers=[], mdate=None, content={"recommendation": {"value": "Reject"}}
    )
    env.client.get_notes.return_value = [existing]
    r = submit_meta_review(VENUE, 1234, content=GOOD)
    assert r["status"] == "invalid" and any("OLD" in e for e in r["errors"])
    assert r["existing_note"]["id"] == "OLD"

    r = submit_meta_review(VENUE, 1234, content=GOOD, note_id="OLD")
    assert r["status"] == "preview" and r["action"] == "update"
    digest = r["content_sha256"]
    submit_meta_review(VENUE, 1234, content=GOOD, note_id="OLD", dry_run=False, confirm_sha256=digest)
    assert env.client.post_note_edit.call_args.kwargs["note"].id == "OLD"

    r = submit_meta_review(VENUE, 1234, content=GOOD, note_id="OTHER")
    assert r["status"] == "invalid"


def test_closed_form_is_refused(env):
    env.client.get_invitation.return_value = make_invitation(open_=False)
    r = submit_meta_review(VENUE, 1234, content=GOOD)
    assert r["status"] == "invalid" and any("not open" in e for e in r["errors"])


@pytest.mark.parametrize("venueid", [f"{VENUE}/Withdrawn_Submission", f"{VENUE}/Desk_Rejected_Submission"])
def test_withdrawn_and_desk_rejected_are_refused(env, venueid):
    with patch("openreview_mcp.server._resolve_submission", return_value=make_sub(venueid)):
        r = submit_meta_review(VENUE, 1234, content=GOOD)
    assert r["status"] == "invalid" and any("withdrawn or desk rejected" in e for e in r["errors"])


def test_foreign_signature_is_refused(env):
    r = submit_meta_review(VENUE, 1234, content=GOOD, signature="~Some_One1")
    assert r["status"] == "invalid" and any("not allowed" in e for e in r["errors"])


def test_param_readers_form_requires_explicit_readers(env):
    inv = make_invitation()
    inv.edit["note"]["readers"] = {"param": {"items": [{"value": f"{VENUE}/Program_Chairs", "optional": False}]}}
    env.client.get_invitation.return_value = inv
    r = submit_meta_review(VENUE, 1234, content=GOOD)
    assert r["status"] == "invalid" and any("readers" in e for e in r["errors"])
    r = submit_meta_review(VENUE, 1234, content=GOOD, readers=[f"{VENUE}/Program_Chairs", SIG])
    assert r["status"] == "preview"
    digest = r["content_sha256"]
    submit_meta_review(VENUE, 1234, content=GOOD, readers=[f"{VENUE}/Program_Chairs", SIG], dry_run=False, confirm_sha256=digest)
    assert env.client.post_note_edit.call_args.kwargs["note"].readers == [f"{VENUE}/Program_Chairs", SIG]


def test_get_meta_review_form_one_paper(env):
    r = get_meta_review_form(VENUE, 1234)
    assert r["invitation"].endswith("/-/Meta_Review") and r["is_open"]
    assert [f["name"] for f in r["fields"]] == ["metareview", "recommendation", "confidence"]
    assert r["existing_notes"] == []


def test_get_meta_review_form_batch_skips_closed_papers(env):
    closed = make_sub(f"{VENUE}/Desk_Rejected_Submission")
    closed.number = 1235
    with patch("openreview_mcp.server._get_assigned_submissions", return_value=[env.sub, closed]):
        r = get_meta_review_form(VENUE)
    rows = {p["number"]: p for p in r["papers"]}
    assert rows[1234]["submitted"] is False and rows[1234]["is_open"] is True
    assert "skip" in rows[1235]["status"]
