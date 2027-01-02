from unittest.mock import MagicMock, patch

import pytest

from openreview_mcp.server import (
    download_submission_revisions,
    list_submission_revisions,
)


def _edit(edit_id, invitation, content):
    edit = MagicMock()
    edit.id = edit_id
    edit.tcdate = 1_790_000_000_000
    edit.invitation = f"TMLR/Paper1/-/{invitation}"
    edit.signatures = ["TMLR/Paper1/Authors"]
    edit.note.id = "sub1"
    edit.note.content = content
    return edit


@pytest.fixture
def client():
    with patch("openreview_mcp.server.get_client") as mock:
        client = MagicMock()
        client.baseurl = "https://api2.openreview.net"
        mock.return_value = client
        note = MagicMock()
        note.number = 1
        note.content = {"venueid": {"value": "TMLR/Decision_Pending"}}
        client.get_note.return_value = note
        client.get_note_edits.return_value = [
            _edit("e1", "Submission", {"pdf": {"value": "/pdf/a.pdf"}}),
            _edit("e2", "Under_Review", {"venue": {"value": "x"}}),
            _edit("e3", "Revision", {"pdf": {"value": "/pdf/b.pdf"}}),
            # Re-sends the same PDF, so it is not a new version.
            _edit("e4", "Edit", {"pdf": {"value": "/pdf/b.pdf"}}),
        ]
        yield client


def test_list_revisions_skips_edits_without_files(client):
    revisions = list_submission_revisions("sub1")["revisions"]

    assert [r["edit_id"] for r in revisions] == ["e1", "e3", "e4"]
    assert [r["changed"] for r in revisions] == [["pdf"], ["pdf"], []]
    assert revisions[1]["invitation"] == "Revision"


def test_download_each_distinct_version(client, tmp_path):
    client.session.get.side_effect = lambda url, params, headers: MagicMock(
        status_code=200, content=params["id"].encode()
    )

    res = download_submission_revisions("sub1", output_dir=str(tmp_path))

    assert res["status"] == "completed"
    assert [d["edit_id"] for d in res["downloaded"]] == ["e1", "e3"]
    with open(res["downloaded"][1]["file_path"], "rb") as f:
        assert f.read() == b"e3"
    url = client.session.get.call_args.args[0]
    assert url == "https://api2.openreview.net/notes/edits/attachment"


def test_download_reports_http_errors(client, tmp_path):
    response = MagicMock(status_code=404)
    response.json.return_value = {"name": "NotFoundError", "message": "gone"}
    client.session.get.return_value = response

    res = download_submission_revisions(
        "sub1", edit_ids=["e3"], output_dir=str(tmp_path)
    )

    assert res["status"] == "failed"
    assert "gone" in res["failed"][0]["error"]
    assert list(tmp_path.iterdir()) == []


def test_download_unknown_edit_id(client, tmp_path):
    res = download_submission_revisions(
        "sub1", edit_ids=["nope"], output_dir=str(tmp_path)
    )

    assert res["status"] == "not_found"
    assert res["available_edit_ids"] == ["e1", "e3", "e4"]
    client.session.get.assert_not_called()
