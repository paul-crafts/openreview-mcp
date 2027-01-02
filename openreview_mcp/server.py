import os
import time
import re
import json
import hashlib
import html
import string
import datetime
from functools import wraps
from typing import Optional, List, Dict, Any
from mcp.server.fastmcp import FastMCP
from openreview.api import OpenReviewClient, Edge, Note
from openreview import OpenReviewException
import openreview.tools
import urllib.parse

from openreview_mcp.rate_limiter import (
    RateLimitingAdapter,
    OpenReviewIPBannedError,
    load_cached_token,
    save_cached_token,
    clear_cached_token,
)


# --- Rate Limit Handling ---


def _is_token_expired(e: Exception) -> bool:
    """True for OpenReview's 401 'TokenExpiredError' (login tokens last about a day)."""
    if isinstance(e, OpenReviewException):
        data = e.args[0] if e.args else {}
        return isinstance(data, dict) and (
            data.get("name") == "TokenExpiredError" or data.get("status") == 401
        )
    return False


def retry_on_429(max_retries: int = 5):
    """Decorator to automatically retry on OpenReview rate limits (429).

    Also re-authenticates once when the cached login token has expired: the
    cached client is dropped, so the retry logs in again with the configured
    credentials instead of failing until the server is restarted.
    """

    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            reauthenticated = False
            for i in range(max_retries):
                try:
                    return func(*args, **kwargs)
                except OpenReviewIPBannedError:
                    raise
                except Exception as e:
                    if not reauthenticated and _is_token_expired(e):
                        reauthenticated = True
                        _reset_client()
                        continue
                    # Check for OpenReviewException with 429 status
                    is_429 = False
                    msg = str(e)

                    if isinstance(e, OpenReviewException):
                        error_data = e.args[0] if e.args else {}
                        if (
                            isinstance(error_data, dict)
                            and error_data.get("status") == 429
                        ):
                            is_429 = True
                            msg = error_data.get("message", "")
                    elif "429" in msg or "Too Many Requests" in msg:
                        is_429 = True

                    if is_429:
                        # Try to parse "Please try again in X seconds"
                        match = re.search(r"try again in (\d+) seconds", msg)
                        wait_time = int(match.group(1)) + 1 if match else (30 * (2**i))

                        print(
                            f"Rate limited by OpenReview. Waiting {wait_time}s before retry {i + 1}/{max_retries}..."
                        )
                        time.sleep(wait_time)
                    else:
                        raise e
            return func(*args, **kwargs)

        return wrapper

    return decorator


# --- Client Management ---

# Initialize FastMCP
mcp = FastMCP("OpenReview MCP")

# Global client cache
_client_instance: Optional[OpenReviewClient] = None


def _reset_client() -> None:
    """Forget the cached client and token so the next get_client() logs in again."""
    global _client_instance
    _client_instance = None
    clear_cached_token()


@retry_on_429()
def get_client() -> OpenReviewClient:
    """Get the cached OpenReview API v2 client or create a new one with rate limiting and token caching."""
    global _client_instance

    if _client_instance is not None:
        return _client_instance

    try:
        from dotenv import load_dotenv

        load_dotenv()
    except ImportError:
        pass

    username = os.environ.get("OPENREVIEW_USERNAME")
    password = os.environ.get("OPENREVIEW_PASSWORD")
    baseurl = os.environ.get("OPENREVIEW_BASEURL", "https://api2.openreview.net")

    # 1. Try initializing client from OPENREVIEW_TOKEN or cached token first
    token = os.environ.get("OPENREVIEW_TOKEN") or load_cached_token(username, baseurl)
    if token:
        try:
            client = OpenReviewClient(baseurl=baseurl, token=token)
            adapter = RateLimitingAdapter()
            client.session.mount("https://", adapter)
            client.session.mount("http://", adapter)
            # Lightweight verification
            _ = client.profile.id
            _client_instance = client
            return _client_instance
        except Exception:
            clear_cached_token()

    if not username or not password:
        raise ValueError(
            "OPENREVIEW_USERNAME and OPENREVIEW_PASSWORD environment variables (or valid cached token) must be set."
        )

    # 2. Authenticate with username and password
    client = OpenReviewClient(
        baseurl=baseurl, username=username, password=password
    )
    adapter = RateLimitingAdapter()
    client.session.mount("https://", adapter)
    client.session.mount("http://", adapter)

    if getattr(client, "token", None):
        save_cached_token(username, baseurl, client.token)

    _client_instance = client
    return _client_instance


@mcp.tool()
@retry_on_429()
def get_profile() -> Dict[str, Any]:
    """Get the current user's OpenReview profile information."""
    client = get_client()
    profile = client.profile
    return profile.to_json()


@mcp.tool()
@retry_on_429()
def list_venues(active_only: bool = True) -> List[Dict[str, str]]:
    """
    List venues where the user has an active role.
    Set active_only=False to see historical venues.
    """
    client = get_client()
    my_id = client.profile.id
    groups = client.get_groups(member=my_id)

    import datetime

    current_year = datetime.datetime.now().year
    active_years = [str(current_year), str(current_year + 1), str(current_year - 1)]

    venues = []
    seen_venues = set()

    for group in groups:
        parts = group.id.split("/")
        if len(parts) >= 2:
            potential_venue = None
            role = parts[-1]
            if "Area_Chairs" in parts:
                potential_venue = "/".join(parts[: parts.index("Area_Chairs")])
            elif "Reviewers" in parts:
                potential_venue = "/".join(parts[: parts.index("Reviewers")])
            elif "Authors" in parts:
                potential_venue = "/".join(parts[: parts.index("Authors")])
            elif "Program_Chairs" in parts:
                potential_venue = "/".join(parts[: parts.index("Program_Chairs")])

            if potential_venue and potential_venue not in seen_venues:
                # Filter by year if active_only is True
                if active_only and not any(
                    year in potential_venue for year in active_years
                ):
                    continue

                venues.append({"id": potential_venue, "role": role})
                seen_venues.add(potential_venue)

    return venues


@mcp.tool()
@retry_on_429()
def search_venues(query: str) -> List[Dict[str, str]]:
    """Search for a venue by name or ID (e.g., 'ICLR')."""
    # Get all venues and filter by query
    all_venues = list_venues(active_only=False)
    query = query.lower()
    return [v for v in all_venues if query in v["id"].lower()]


# Venues name their handling-editor role differently: conferences use Area_Chairs,
# journals such as TMLR use Action_Editors. Both use the same Assignment-edge convention.
AC_ROLE_NAMES = ("Area_Chairs", "Action_Editors")


def _get_ac_role_and_edges(
    client, venue_id: str, my_id: str
) -> "tuple[Optional[str], List[Any]]":
    """(role, assignment edges) for the first of Area_Chairs / Action_Editors with edges."""
    for role in AC_ROLE_NAMES:
        edges = client.get_all_edges(
            invitation=f"{venue_id}/{role}/-/Assignment", tail=my_id
        )
        if edges:
            return role, edges
    return None, []


def _get_ac_assignment_edges(
    client, venue_id: str, my_id: str, assignment_invitation: Optional[str] = None
) -> List[Any]:
    """
    Assignment edges for the current user as Area Chair or, failing that, Action Editor.
    If assignment_invitation is given it is used verbatim instead of guessing.
    """
    if assignment_invitation:
        return client.get_all_edges(invitation=assignment_invitation, tail=my_id)
    return _get_ac_role_and_edges(client, venue_id, my_id)[1]


def _get_assigned_submissions(
    client, venue_id: str, role: str = "Area_Chairs"
) -> List[Any]:
    """
    Fetch the Note objects for every submission assigned to the current user under
    a given role (e.g. 'Area_Chairs', 'Reviewers'). This relies only on the
    Assignment-edge mechanic, which is a stable, platform-wide OpenReview convention
    (not something individual venues customize) — safe to keep deterministic.
    """
    my_id = client.profile.id
    if role in ("Area_Chairs", "Area_Chair", "AC"):
        assignments = _get_ac_assignment_edges(client, venue_id, my_id)
    else:
        assignments = client.get_all_edges(
            invitation=f"{venue_id}/{role}/-/Assignment", tail=my_id
        )
    submission_ids = [edge.head for edge in assignments]
    if not submission_ids:
        return []
    return [client.get_note(sid) for sid in submission_ids]


def _get_field(note: Any, field_name: str, default: Any = "") -> Any:
    """Helper to extract field value handling both v1 and v2 Note representations."""
    content = getattr(note, "content", {}) or {}
    val = content.get(field_name, default)
    if isinstance(val, dict):
        return val.get("value", default)
    return val if val is not None else default


def _is_withdrawn(note) -> bool:
    """
    Whether a submission Note has been withdrawn. Also a stable, platform-wide
    OpenReview convention (the default conference template marks withdrawals via a
    'Withdrawn_Submission' venue-group suffix on every venue that uses it), unlike
    venue-specific review-form conventions, which this codebase deliberately does not
    try to guess at in tool code (see dump_ac_batch_submissions).
    """
    return "Withdrawn_Submission" in str(_get_field(note, "venueid", ""))


def _sanitize_filename_component(text: str, max_len: int = 50) -> str:
    """Sanitize a string (e.g. a paper title) for safe use as part of a filename."""
    cleaned = re.sub(r"[^a-zA-Z0-9_\-\s]", "", text)
    return re.sub(r"\s+", "_", cleaned.strip())[:max_len]


@mcp.tool()
@retry_on_429()
def get_ac_submissions(
    venue_id: str, assignment_invitation: Optional[str] = None
) -> List[Dict[str, Any]]:
    """
    Get submissions assigned to the current user as an Area Chair or Action Editor.

    Args:
        venue_id: The venue ID (e.g. 'ICLR.cc/2027/Conference' or 'TMLR').
        assignment_invitation: Optional explicit assignment-edge invitation
            (e.g. 'TMLR/Action_Editors/-/Assignment'). If omitted, Area_Chairs and
            then Action_Editors are tried.
    """
    client = get_client()
    if assignment_invitation:
        edges = _get_ac_assignment_edges(
            client, venue_id, client.profile.id, assignment_invitation
        )
        submissions = [client.get_note(e.head) for e in edges]
    else:
        submissions = _get_assigned_submissions(client, venue_id, "Area_Chairs")

    return [
        {
            "id": s.id,
            "title": s.content.get("title", {}).get("value", "No Title"),
            "number": s.number,
            "forum": s.forum,
            "is_withdrawn": _is_withdrawn(s),
        }
        for s in submissions
    ]


@mcp.tool()
@retry_on_429()
def get_bidding_info(
    venue_id: str,
    role: str = "Reviewers",
    limit: int = 50,
    offset: int = 0,
    include_abstract: bool = True,
) -> Dict[str, Any]:
    """
    Get papers available for bidding and current bids for the user.
    Automatically detects personalized candidate pools (Bid_Range) used by large conferences
    (ICLR, NeurIPS) or falls back to direct venue submissions (CoLLAs, workshops).

    Args:
        venue_id: The ID of the venue (e.g., 'collas.org/2026/Conference' or 'ICLR.cc/2027/Conference').
        role: The role (default: 'Reviewers', can be 'Area_Chairs').
        limit: Max papers to return (default 50).
        offset: Pagination offset (default 0).
        include_abstract: Whether to include paper abstracts (default True).
    """
    client = get_client()
    my_id = client.profile.id

    inv_id = f"{venue_id}/{role}/-/Bid"

    # 1. Get bidding invitation for allowed labels
    labels = []
    try:
        invitation = client.get_invitation(inv_id)
        # Extract labels from invitation (v2 structure)
        edge_config = getattr(invitation, "edge", {})
        if edge_config and "label" in edge_config:
            labels = edge_config["label"].get("param", {}).get("enum", [])

        if not labels:
            edit_config = getattr(invitation, "edit", {})
            if edit_config and "label" in edit_config:
                labels = edit_config["label"].get("param", {}).get("enum", [])

        if not labels:
            # Fallback if structure is slightly different or it's v1-like
            content = getattr(invitation, "content", {})
            if "label" in content:
                label_val = content["label"].get("value", {})
                if isinstance(label_val, dict):
                    labels = label_val.get("param", {}).get("enum", [])

        if not labels:
            # Standard default labels if not found in invitation
            labels = ["Very High", "High", "Neutral", "Low", "Very Low", "Conflict"]
    except Exception as e:
        # If invitation is not found, bidding might not be open
        return {"error": f"Bidding invitation {inv_id} not found or not open. {str(e)}"}

    # 2. Get current bids
    try:
        current_bids = client.get_all_edges(invitation=inv_id, tail=my_id)
        bid_map = {edge.head: edge.label for edge in current_bids}
    except Exception:
        bid_map = {}

    # 3. Check for personalized candidate pool (Bid_Range) first
    candidate_edges = []
    try:
        candidate_edges = client.get_all_edges(
            invitation=f"{venue_id}/{role}/-/Bid_Range", tail=my_id
        )
        if not candidate_edges:
            candidate_edges = client.get_all_edges(
                invitation=f"{venue_id}/-/Bid_Range", tail=my_id
            )
    except Exception:
        candidate_edges = []

    if candidate_edges:
        # Sort by affinity score descending (if weight present)
        candidate_edges.sort(
            key=lambda e: getattr(e, "weight", 0.0) or 0.0, reverse=True
        )
        total_pool_size = len(candidate_edges)
        paged_edges = candidate_edges[offset : offset + limit]
        paged_heads = [e.head for e in paged_edges]
        affinity_map = {
            e.head: e.weight
            for e in paged_edges
            if getattr(e, "weight", None) is not None
        }

        # Batch fetch notes
        notes = []
        if paged_heads:
            try:
                notes = client.get_notes_by_ids(paged_heads)
            except Exception:
                for hid in paged_heads:
                    try:
                        n = client.get_note(hid)
                        if n:
                            notes.append(n)
                    except Exception:
                        pass

        notes_dict = {n.id: n for n in notes}
        ordered_notes = [notes_dict[hid] for hid in paged_heads if hid in notes_dict]

        papers = []
        for s in ordered_notes:
            paper_entry = {
                "id": s.id,
                "number": getattr(s, "number", None),
                "title": _get_field(s, "title", "No Title"),
                "current_bid": bid_map.get(s.id, "No Bid"),
                "forum_url": f"https://openreview.net/forum?id={getattr(s, 'forum', None) or s.id}",
            }
            if s.id in affinity_map:
                paper_entry["affinity_score"] = affinity_map[s.id]
            if include_abstract:
                paper_entry["abstract"] = _get_field(s, "abstract", "")
            keywords = _get_field(s, "keywords", [])
            if keywords:
                paper_entry["keywords"] = keywords
            primary_area = _get_field(s, "primary_area", "")
            if primary_area:
                paper_entry["primary_area"] = primary_area
            if _is_withdrawn(s):
                paper_entry["is_withdrawn"] = True
            papers.append(paper_entry)

        return {
            "venue_id": venue_id,
            "role": role,
            "bidding_mode": "bid_range",
            "total_pool_size": total_pool_size,
            "allowed_bids": labels,
            "papers": papers,
            "total_papers_returned": len(papers),
        }

    # 4. Fallback to direct submission venue (e.g., CoLLAs, workshops)
    sub_inv_patterns = [
        f"{venue_id}/-/Submission",
        f"{venue_id}/-/Submission_Note",
        f"{venue_id}/-/Blind_Submission",
    ]

    submissions = []
    error_msg = ""
    for pattern in sub_inv_patterns:
        try:
            submissions = client.get_notes(
                invitation=pattern, limit=limit, offset=offset
            )
            if submissions or limit == 0:
                break
        except Exception as e:
            error_msg = str(e)
            continue

    if not submissions and limit > 0:
        return {
            "error": f"Could not find any submissions for {venue_id}. Tried patterns: {sub_inv_patterns}. Last error: {error_msg}"
        }

    papers = []
    for s in submissions:
        paper_entry = {
            "id": s.id,
            "number": getattr(s, "number", None),
            "title": _get_field(s, "title", "No Title"),
            "current_bid": bid_map.get(s.id, "No Bid"),
            "forum_url": f"https://openreview.net/forum?id={getattr(s, 'forum', None) or s.id}",
        }
        if include_abstract:
            paper_entry["abstract"] = _get_field(s, "abstract", "")
        keywords = _get_field(s, "keywords", [])
        if keywords:
            paper_entry["keywords"] = keywords
        primary_area = _get_field(s, "primary_area", "")
        if primary_area:
            paper_entry["primary_area"] = primary_area
        if _is_withdrawn(s):
            paper_entry["is_withdrawn"] = True
        papers.append(paper_entry)

    return {
        "venue_id": venue_id,
        "role": role,
        "bidding_mode": "direct_submissions",
        "allowed_bids": labels,
        "papers": papers,
        "total_papers_returned": len(papers),
    }


@mcp.tool()
@retry_on_429()
def get_bid_invitation(venue_id: str, role: str = "Reviewers") -> Dict[str, Any]:
    """
    Get the bidding invitation configuration, including allowed labels.

    Args:
        venue_id: Venue ID.
        role: Role (default: 'Reviewers').
    """
    client = get_client()
    inv_id = f"{venue_id}/{role}/-/Bid"

    try:
        invitation = client.get_invitation(inv_id)
        return invitation.to_json()
    except Exception as e:
        return {"error": f"Bidding invitation {inv_id} not found. {str(e)}"}


@mcp.tool()
@retry_on_429()
def place_bid(
    venue_id: str, submission_id: str, bid: str, role: str = "Reviewers"
) -> Dict[str, Any]:
    """
    Place or update a bid for a specific submission. To remove/unbid a submission, pass 'No Bid' or 'none'.

    Args:
        venue_id: Venue ID.
        submission_id: Paper ID (Note ID).
        bid: The bid label (e.g., 'Very High', 'Neutral', 'Unwilling', or 'No Bid' to unbid).
        role: Role (default: 'Reviewers').
    """
    client = get_client()
    my_id = client.profile.id
    inv_id = f"{venue_id}/{role}/-/Bid"

    # Handle unbidding / clearing bid
    if not bid or str(bid).strip().lower() in ["no bid", "none", "", "clear", "unbid", "delete"]:
        try:
            client.delete_edges(invitation=inv_id, head=submission_id, tail=my_id)
            return {
                "status": "success",
                "action": "unbid",
                "bid": "No Bid",
                "submission_id": submission_id,
            }
        except Exception as e:
            return {
                "status": "error",
                "message": f"Failed to remove bid: {str(e)}",
                "submission_id": submission_id,
            }

    # Fetch invitation to get required readers/writers and validate label
    readers = None
    writers = None
    allowed_labels = []
    try:
        invitation = client.get_invitation(inv_id)
        # Check invitation.edge or invitation.edit for v2
        edge_config = getattr(invitation, "edge", {})
        if not edge_config:
            edge_config = getattr(invitation, "edit", {})

        # Extract allowed labels
        if edge_config and "label" in edge_config:
            allowed_labels = edge_config["label"].get("param", {}).get("enum", [])
        if not allowed_labels:
            content = getattr(invitation, "content", {})
            if "label" in content:
                label_val = content["label"].get("value", {})
                if isinstance(label_val, dict):
                    allowed_labels = label_val.get("param", {}).get("enum", [])

        # Validate label if allowed_labels is defined
        if allowed_labels and bid not in allowed_labels:
            return {
                "status": "error",
                "message": f"Invalid bid label '{bid}'. Allowed labels for {inv_id} are: {allowed_labels}",
                "allowed_bids": allowed_labels,
                "submission_id": submission_id,
            }

        def resolve_placeholders(val):
            # Extract list from potential dict structure in v2
            group_list = []
            if isinstance(val, list):
                group_list = val
            elif isinstance(val, dict):
                group_list = val.get("values", val.get("value", []))

            if not isinstance(group_list, list):
                return [venue_id, my_id]

            resolved = []
            for g in group_list:
                if g == "${2/tail}":
                    resolved.append(my_id)
                elif g == "${2/head}":
                    resolved.append(submission_id)
                elif isinstance(g, str):
                    resolved.append(g)
            return resolved

        if "readers" in edge_config:
            readers = resolve_placeholders(edge_config["readers"])
        if "writers" in edge_config:
            writers = resolve_placeholders(edge_config["writers"])

        # Fallback if resolve_placeholders didn't find anything or wasn't a list
        if not readers:
            readers = [venue_id, my_id]
        if not writers:
            writers = [venue_id, my_id]

    except Exception:
        # Fallback if invitation not found or structure unexpected
        readers = [venue_id, my_id]
        writers = [venue_id, my_id]

    # Standard v2 Edge construction
    edge = Edge(
        invitation=inv_id,
        head=submission_id,
        tail=my_id,
        label=bid,
        readers=readers,
        writers=writers,
        signatures=[my_id],
    )

    try:
        client.post_edge(edge)
    except Exception as e:
        return {
            "status": "error",
            "message": f"Failed to place bid: {str(e)}",
            "details": {
                "invitation": inv_id,
                "readers": readers,
                "writers": writers,
                "signatures": [my_id],
            },
            "tip": "Check if the readers/writers above match what the venue requires. Ensure you are using the correct role (Reviewers vs Area_Chairs).",
        }

    return {"status": "success", "action": "bid", "bid": bid, "submission_id": submission_id}


@mcp.tool()
@retry_on_429()
def get_bidding_status(venue_id: str, role: str = "Reviewers") -> Dict[str, Any]:
    """Summary of current bids and bidding pool for the venue."""
    client = get_client()
    my_id = client.profile.id
    inv_id = f"{venue_id}/{role}/-/Bid"

    try:
        bids = client.get_all_edges(invitation=inv_id, tail=my_id)
    except Exception:
        return {"error": f"Could not fetch bids for {inv_id}"}

    summary = {}
    high_interest = []

    for b in bids:
        label = b.label
        summary[label] = summary.get(label, 0) + 1
        if label in ["Very High", "High"]:
            high_interest.append(b.head)

    result: Dict[str, Any] = {
        "venue_id": venue_id,
        "role": role,
        "total_bids": len(bids),
        "summary": summary,
        "high_interest_paper_ids": high_interest,
    }

    # Check if this venue has a candidate pool (Bid_Range)
    candidate_edges = []
    try:
        candidate_edges = client.get_all_edges(
            invitation=f"{venue_id}/{role}/-/Bid_Range", tail=my_id
        )
        if not candidate_edges:
            candidate_edges = client.get_all_edges(
                invitation=f"{venue_id}/-/Bid_Range", tail=my_id
            )
    except Exception:
        candidate_edges = []

    if candidate_edges:
        pool_size = len(candidate_edges)
        result["total_papers_in_pool"] = pool_size
        result["total_unbid"] = pool_size - len(bids)

    return result


@mcp.tool()
@retry_on_429()
def get_review_status_report(venue_id: str) -> List[Dict[str, Any]]:
    """Get a report on review progress for AC-assigned submissions."""
    client = get_client()
    my_id = client.profile.id

    # 1. Get assigned submissions
    ac_role, ac_assignments = _get_ac_role_and_edges(client, venue_id, my_id)
    submission_ids = [edge.head for edge in ac_assignments]
    if not submission_ids:
        return []
    # Action-Editor venues (e.g. TMLR) have no Official_Review invitation: reviewers
    # submit a "Review" and/or an "Official_Recommendation". Area Chair venues are
    # unchanged and keep matching Official_Review only.
    is_action_editor = ac_role == "Action_Editors"

    # 2. Get all reviewer assignments for these submissions
    # We can filter by 'head' if the API supports it, or get all and filter locally
    reviewer_assignments = client.get_all_edges(
        invitation=f"{venue_id}/Reviewers/-/Assignment"
    )
    # Filter for our submissions
    reviewer_assignments = [a for a in reviewer_assignments if a.head in submission_ids]

    # 3. Get all notes for these submissions to find reviews
    # We fetch all notes in forums to handle per-submission invitations
    all_notes = []
    for sub_id in submission_ids:
        all_notes.extend(client.get_all_notes(forum=sub_id))

    # Map reviewers to their reviews per submission
    report = []

    # Cache for de-anonymizing signatures
    signature_cache = {}

    def resolve_signature(client, signature):
        if signature.startswith("~") or "@" in signature:
            return signature
        if signature in signature_cache:
            return signature_cache[signature]

        try:
            group = client.get_group(signature)
            if group.members:
                resolved = group.members[0]
                signature_cache[signature] = resolved
                return resolved
        except Exception:
            pass
        return signature

    for sub_id in submission_ids:
        sub_reviewers = [a.tail for a in reviewer_assignments if a.head == sub_id]
        # Filter for reviews in this forum
        sub_reviews = [
            n
            for n in all_notes
            if n.forum == sub_id
            and any(
                inv.endswith(("/-/Review", "/-/Official_Recommendation"))
                for inv in (getattr(n, "invitations", None) or [getattr(n, "invitation", "")])
            )
        ] if is_action_editor else [
            n
            for n in all_notes
            if n.forum == sub_id
            and any(
                ("Official_Review" in inv or inv.endswith("/Review"))
                for inv in (getattr(n, "invitations", None) or [getattr(n, "invitation", "")])
            )
        ]

        submitted_by = []
        for r in sub_reviews:
            if r.signatures:
                resolved = resolve_signature(client, r.signatures[0])
                submitted_by.append(resolved)

        missing = [rev for rev in sub_reviewers if rev not in submitted_by]
        if is_action_editor:
            # A reviewer may post both a review and a recommendation: count them once.
            sub_reviews = [rev for rev in set(submitted_by) if rev in sub_reviewers]

        report.append(
            {
                "submission_id": sub_id,
                "total_reviewers": len(sub_reviewers),
                "reviews_submitted": len(sub_reviews),
                "missing_reviewers": missing,
            }
        )

    return report


@mcp.tool()
@retry_on_429()
def identify_missing_reviews(venue_id: str) -> List[Dict[str, Any]]:
    """Identify reviewers who haven't submitted their assigned reviews."""
    # This is a refinement of the status report
    report = get_review_status_report(venue_id)
    missing = []
    for item in report:
        for rev in item["missing_reviewers"]:
            missing.append({"submission_id": item["submission_id"], "reviewer": rev})
    return missing


@mcp.tool()
@retry_on_429()
def get_missing_review_reminders_preview(venue_id: str) -> List[Dict[str, Any]]:
    """Identify which reviewers will receive a reminder (those who haven't submitted)."""
    client = get_client()
    report = get_review_status_report(venue_id)

    targets = []
    for item in report:
        if item["missing_reviewers"]:
            # Fetch submission title for better preview
            sub = client.get_note(item["submission_id"])
            title = sub.content.get("title", {}).get("value", "No Title")
            for rev in item["missing_reviewers"]:
                targets.append(
                    {
                        "reviewer": rev,
                        "submission_id": item["submission_id"],
                        "submission_title": title,
                    }
                )
    return targets


def _get_submission_contact_info(
    client, venue_id, submission_number, role="Area_Chair"
):
    """
    Helper to discover the correct signature and parent group for a submission.
    In v2, Area Chairs must often sign as their paper-specific anonymized group.
    """
    my_id = client.profile.id

    # 1. Discover the anonymized signature group for this paper
    # e.g., venue/Submission1/Area_Chair_xxxx
    sig = my_id
    try:
        groups = client.get_groups(
            prefix=f"{venue_id}/Submission{submission_number}/{role}_", signatory=my_id
        )
        if groups:
            sig = groups[0].id
    except Exception:
        pass

    # 2. Determine the parent group (usually the role group for that submission)
    # e.g., venue/Submission1/Reviewers
    parent = f"{venue_id}/Submission{submission_number}/Reviewers"

    return sig, parent


@mcp.tool()
@retry_on_429()
def send_reminders(
    venue_id: str,
    subject: str,
    message: str,
    reply_to: Optional[str] = None,
    signature: Optional[str] = None,
    dry_run: bool = True,
) -> Dict[str, Any]:
    """
    Identify reviewers who haven't submitted their assigned reviews and send them a reminder.

    HINT: This tool automatically handles the complex invitation, anonymized signature,
    and parent group requirements for each submission. It is the recommended way for
    Area Chairs to send reminders in v2 venues.

    Args:
        venue_id: The ID of the venue (e.g., 'collas.org/2026/Conference').
        subject: Subject line of the email.
        message: Body text of the email.
        reply_to: Optional email address for replies.
        signature: Optional signature. If not provided, it will be auto-discovered (e.g. anonymized AC group).
        dry_run: If True (default), only previews the messages without sending.
    """
    targets = get_missing_review_reminders_preview(venue_id)
    if not targets:
        return {
            "status": "success",
            "message": "No missing reviews found. No reminders sent.",
        }

    # Group targets by submission to send one message per paper
    from collections import defaultdict

    by_submission = defaultdict(list)
    for t in targets:
        by_submission[t["submission_id"]].append(t["reviewer"])

    results = []
    client = get_client()
    for sub_id, reviewers in by_submission.items():
        # Get the submission number to build the invitation
        try:
            sub = client.get_note(sub_id)
            number = sub.number

            # Auto-discover correct signature and parent group for this submission
            auto_sig, auto_parent = _get_submission_contact_info(
                client, venue_id, number
            )

            # Per-submission message invitation usually looks like this
            inv_pattern = f"{venue_id}/Submission{number}/-/Message"

            res = send_bulk_message(
                venue_id=venue_id,
                recipients=reviewers,
                subject=subject,
                message=message,
                reply_to=reply_to,
                invitation=inv_pattern,
                signature=signature or auto_sig,
                parent_group=auto_parent,
                dry_run=dry_run,
            )
            results.append(
                {
                    "submission_id": sub_id,
                    "submission_number": number,
                    "reviewers": reviewers,
                    "result": res,
                }
            )
        except Exception as e:
            results.append(
                {
                    "submission_id": sub_id,
                    "reviewers": reviewers,
                    "result": {"status": "error", "message": str(e)},
                }
            )

    return {
        "status": "success",
        "dry_run": dry_run,
        "reminders_sent": len(results),
        "details": results,
    }


@mcp.prompt()
def openreview_instructions() -> str:
    """
    Get the official prompting instructions and best practices for the OpenReview MCP.
    Agents should read this to understand role-based workflows and Pro Tips.
    """
    try:
        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        prompt_path = os.path.join(base_dir, "PROMPTING.md")
        with open(prompt_path, "r") as f:
            return f.read()
    except Exception as e:
        return f"Error reading PROMPTING.md: {e}"


@mcp.prompt()
def ac_meta_review_workflow() -> str:
    """
    Get the detailed workflow and JSON schema for synthesizing a structured,
    per-paper meta-review (grouped strengths/weaknesses, disagreements, and a
    verbatim-quote-backed action-item list ranked Critical/Medium/Low) from an
    AC's assigned batch, using dump_ac_batch_submissions, verify_quotes_in_batch,
    and render_meta_review_report. Call this ONLY when actually doing this task —
    for routine AC progress-monitoring, use 'openreview_instructions' instead.
    """
    try:
        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        doc_path = os.path.join(base_dir, "docs", "AC_META_REVIEW_WORKFLOW.md")
        with open(doc_path, "r") as f:
            return f.read()
    except Exception as e:
        return f"Error reading docs/AC_META_REVIEW_WORKFLOW.md: {e}"


@mcp.tool()
@retry_on_429()
def send_bulk_message(
    venue_id: str,
    recipients: List[str],
    subject: str,
    message: str,
    reply_to: Optional[str] = None,
    invitation: Optional[str] = None,
    signature: Optional[str] = None,
    parent_group: Optional[str] = None,
    dry_run: bool = True,
) -> Dict[str, Any]:
    """
    Send a message to a list of recipients.

    HINT: In v2 venues, invitations and signatures are often paper-specific.
    If invitation/signature are not provided, the tool will attempt to use
    the venue's meta-invitation. For paper-specific messages, it is recommended
    to use `send_reminders` or specify the params manually.

    Set dry_run=False to actually send the emails.
    """
    client = get_client()

    if dry_run:
        return {
            "status": "preview",
            "message": "This is a dry run. The following recipients would have received the email.",
            "recipients": recipients,
            "subject": subject,
            "reply_to": reply_to,
            "invitation": invitation or f"{venue_id}/-/Edit (default fallback)",
            "signature": signature or f"{client.profile.id} (default)",
            "parent_group": parent_group or venue_id,
            "body_preview": message[:100] + "..." if len(message) > 100 else message,
        }

    # Default to the meta-invitation if none is provided, as required by OpenReview API v2
    if not invitation:
        invitation = f"{venue_id}/-/Edit"

    try:
        response = client.post_message(
            subject=subject,
            recipients=recipients,
            message=message,
            replyTo=reply_to,
            invitation=invitation,
            signature=signature,
            parentGroup=parent_group or venue_id,
        )
        return {"status": "success", "response": response}
    except Exception as e:
        error_msg = str(e)
        if "MissingRequiredError" in error_msg and "invitation" in error_msg:
            return {
                "status": "error",
                "message": f"API error: {error_msg}. The default fallback ({venue_id}/-/Edit) might not exist. Please provide a specific invitation ID.",
            }
        return {"status": "error", "message": error_msg}


@mcp.tool()
@retry_on_429()
def get_submission_details(submission_id: str) -> Dict[str, Any]:
    """Get full details of a submission, including reviews and comments."""
    client = get_client()
    submission = client.get_note(submission_id)
    # Get all responses (reviews, comments, etc.)
    replies = client.get_all_notes(forum=submission_id)

    return {
        "submission": submission.to_json(),
        "replies": [r.to_json() for r in replies],
    }


@mcp.tool()
@retry_on_429()
def export_venue_submissions(
    venue_id: str,
    tab_or_venue_name: Optional[str] = None,
    score_fields: Optional[List[str]] = None,
    output_file: Optional[str] = None,
    output_format: str = "json",
    include_abstract: bool = True,
    max_workers: int = 3,
) -> Dict[str, Any]:
    """
    Export paper titles, abstracts, authors, links, and extracted reviewer scores for a venue or specific venue tab.
    Extracts reviewer score patterns (e.g. overall_recommendation, rating, soundness, presentation, confidence)
    without needing to download full forum HTML pages or load full forum threads into an LLM.

    Args:
        venue_id: The venue group ID (e.g., 'ICML.cc/2026/Conference').
        tab_or_venue_name: Optional tab name or venue string (e.g. 'accept-spotlight', 'ICML 2026 spotlight', 'accept-regular').
            If omitted, exports all submissions associated with venue_id.
        score_fields: List of content fields to extract from Official_Review notes.
            Defaults to ["overall_recommendation", "rating", "soundness", "presentation", "confidence"].
        output_file: Optional filepath to save the exported data (e.g., 'icml_spotlight_papers.json' or '.csv').
        output_format: Output format if saving to file: 'json', 'csv', or 'both' (default: 'json').
        include_abstract: Whether to include abstract text in output records (default: True).
        max_workers: Concurrent thread pool size for review extraction (default: 3).
    """
    client = get_client()

    if score_fields is None:
        score_fields = [
            "overall_recommendation",
            "rating",
            "soundness",
            "presentation",
            "confidence",
        ]

    # Resolve venue string if tab_or_venue_name is given
    venue_query = None
    if tab_or_venue_name:
        try:
            domain = client.get_group(venue_id)
            decision_map = (
                domain.content.get("decision_heading_map", {}).get("value", {})
            )
            if tab_or_venue_name in decision_map:
                venue_query = tab_or_venue_name
            else:
                norm_tab = (
                    tab_or_venue_name.lower()
                    .replace(" ", "-")
                    .replace("_", "-")
                    .replace("(", "")
                    .replace(")", "")
                )
                for v_str, heading in decision_map.items():
                    norm_h = (
                        heading.lower()
                        .replace(" ", "-")
                        .replace("_", "-")
                        .replace("(", "")
                        .replace(")", "")
                    )
                    norm_v = (
                        v_str.lower()
                        .replace(" ", "-")
                        .replace("_", "-")
                        .replace("(", "")
                        .replace(")", "")
                    )
                    if (
                        norm_tab == norm_h
                        or norm_tab == norm_v
                        or norm_tab in norm_h
                        or norm_tab in norm_v
                    ):
                        venue_query = v_str
                        break
        except Exception:
            pass

        if not venue_query:
            venue_query = tab_or_venue_name

    # Fetch submission notes
    if venue_query:
        notes = client.get_all_notes(content={"venue": venue_query})
    else:
        notes = client.get_all_notes(content={"venueid": venue_id})

    if not notes:
        return {
            "status": "success",
            "message": f"No submissions found for venue '{venue_id}' matching query '{venue_query or tab_or_venue_name}'.",
            "count": 0,
            "data": [],
        }

    valid_notes = notes

    def extract_val(field_val):
        if isinstance(field_val, dict):
            return field_val.get("value")
        return field_val

    def parse_numeric(val):
        if val is None:
            return None
        if isinstance(val, (int, float)):
            return val
        if isinstance(val, str):
            m = re.match(r"^(\d+(?:\.\d+)?)", val.strip())
            if m:
                num_str = m.group(1)
                return int(num_str) if num_str.isdigit() else float(num_str)
        return val

    # Helper function to fetch reviews for a submission
    def fetch_paper_data(note):
        number = note.number
        title = extract_val(note.content.get("title"))
        authors = extract_val(note.content.get("authors"))
        abstract = extract_val(note.content.get("abstract"))
        venue_str = extract_val(note.content.get("venue"))

        item: Dict[str, Any] = {
            "number": number,
            "id": note.id,
            "title": title,
            "authors": authors if isinstance(authors, list) else [authors]
            if authors
            else [],
            "venue": venue_str,
            "pdf_url": f"https://openreview.net/pdf?id={note.id}",
            "forum_url": f"https://openreview.net/forum?id={note.id}",
            "reviews_count": 0,
            "reviews": [],
        }

        if include_abstract:
            item["abstract"] = abstract

        # Attempt to fetch per-submission Official_Review notes
        inv_id = f"{venue_id}/Submission{number}/-/Official_Review"
        try:
            rev_notes = client.get_notes(invitation=inv_id)
        except Exception:
            rev_notes = []

        if rev_notes:
            item["reviews_count"] = len(rev_notes)
            for idx, r in enumerate(rev_notes):
                sig = r.signatures[0].split("/")[-1] if r.signatures else f"Reviewer_{idx+1}"
                r_content = r.content
                scores = {"reviewer": sig}
                for f in score_fields:
                    if f in r_content:
                        raw_v = extract_val(r_content[f])
                        scores[f] = raw_v
                item["reviews"].append(scores)

        # Calculate score summaries
        for f in score_fields:
            vals = []
            for r in item["reviews"]:
                if f in r and r[f] is not None:
                    parsed = parse_numeric(r[f])
                    if isinstance(parsed, (int, float)):
                        vals.append(parsed)
            if vals:
                item[f"{f}_scores"] = vals
                item[f"avg_{f}"] = round(sum(vals) / len(vals), 2)
                item[f"min_{f}"] = min(vals)
                item[f"max_{f}"] = max(vals)

        return item

    import csv
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        records = list(executor.map(fetch_paper_data, valid_notes))

    # Sort records by paper number
    records.sort(key=lambda x: x.get("number") or 0)

    saved_files = []
    if output_file:
        base_path, ext = os.path.splitext(output_file)
        fmt = output_format.lower()

        # Write JSON if requested or matching extension
        if fmt in ["json", "both"] or ext.lower() == ".json":
            json_path = output_file if ext.lower() == ".json" else f"{base_path}.json"
            os.makedirs(os.path.dirname(os.path.abspath(json_path)), exist_ok=True)
            with open(json_path, "w", encoding="utf-8") as f:
                json.dump(records, f, indent=2, ensure_ascii=False)
            saved_files.append(os.path.abspath(json_path))

        # Write CSV if requested or matching extension
        if fmt in ["csv", "both"] or ext.lower() == ".csv":
            csv_path = output_file if ext.lower() == ".csv" else f"{base_path}.csv"
            os.makedirs(os.path.dirname(os.path.abspath(csv_path)), exist_ok=True)
            if records:
                fieldnames = ["number", "id", "title", "authors", "venue", "pdf_url", "forum_url", "reviews_count"]
                if include_abstract:
                    fieldnames.append("abstract")

                # Add score summary fieldnames
                for f in score_fields:
                    fieldnames.extend([f"avg_{f}", f"{f}_scores"])

                with open(csv_path, "w", encoding="utf-8", newline="") as f:
                    writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
                    writer.writeheader()
                    for r in records:
                        row = dict(r)
                        if isinstance(row.get("authors"), list):
                            row["authors"] = "; ".join(row["authors"])
                        for f in score_fields:
                            scores_key = f"{f}_scores"
                            if isinstance(row.get(scores_key), list):
                                row[scores_key] = json.dumps(row[scores_key])
                        writer.writerow(row)
            saved_files.append(os.path.abspath(csv_path))

    return {
        "status": "completed",
        "venue_id": venue_id,
        "query": venue_query or tab_or_venue_name,
        "total_papers": len(records),
        "saved_files": saved_files,
        "sample": records[:2] if records else [],
    }



@mcp.tool()
@retry_on_429()
def dump_ac_batch_submissions(
    venue_id: str,
    output_dir: Optional[str] = None,
    delay: float = 1.0,
) -> Dict[str, Any]:
    """
    Batch-fetch every paper assigned to the user as an Area Chair and persist the
    full raw forum data (submission note + every reply, verbatim, exactly the shape
    get_submission_details returns) to one JSON file per paper. Use this instead of
    re-typing review text through a Write tool — that wastes tokens and this tool's
    response never contains review content, only a compact manifest.

    Deliberately does NOT try to identify which replies are official reviews, or
    parse rating/confidence/free-text fields out of review content — those are
    venue-customizable review-form details that vary across conferences and tracks,
    and guessing at them with a fixed heuristic is exactly the kind of assumption
    that silently breaks on a venue with a different template. Call the
    'ac_meta_review_workflow' prompt for the full guide on how an LLM should read
    these dumps and do that identification/extraction itself.

    Withdrawn submissions are excluded from dumping (no forum fetch is even made for
    them) but are still listed in 'excluded_withdrawn', including their raw venueid
    value, so the classification stays double-checkable rather than opaque.

    Args:
        venue_id: The ID of the venue (e.g., 'NeurIPS.cc/2026/Conference').
        output_dir: Directory where per-submission .json files will be written.
            Defaults to 'downloads/<sanitized_venue_id>/ac_review_dumps'.
        delay: Proactive delay in seconds between consecutive per-submission forum
            fetches, to avoid rate limits (default: 1.0s). Mirrors download_batch_pdfs.
    """
    client = get_client()
    all_submissions = _get_assigned_submissions(client, venue_id, "Area_Chairs")

    if not all_submissions:
        return {
            "status": "success",
            "message": f"No Area Chair assignments found for venue '{venue_id}'.",
            "output_dir": None,
            "dumped": [],
            "excluded_withdrawn": [],
            "failed": [],
        }

    active_submissions = []
    excluded_withdrawn = []
    for s in all_submissions:
        if _is_withdrawn(s):
            excluded_withdrawn.append(
                {
                    "id": s.id,
                    "number": s.number,
                    "title": s.content.get("title", {}).get("value", "No Title"),
                    "venueid": s.content.get("venueid", {}).get("value", ""),
                }
            )
        else:
            active_submissions.append(s)

    if not output_dir:
        safe_venue = re.sub(r"[^a-zA-Z0-9_\-]", "_", venue_id)
        output_dir = os.path.join("downloads", safe_venue, "ac_review_dumps")
    os.makedirs(output_dir, exist_ok=True)

    dumped = []
    failed = []

    for i, s in enumerate(active_submissions):
        title = s.content.get("title", {}).get("value", "No Title")
        number = s.number

        if i > 0 and delay > 0:
            time.sleep(delay)

        try:
            replies = client.get_all_notes(forum=s.id)

            # Purely descriptive tally over each reply's invitation suffixes — not a
            # classification of which replies "are" reviews, just a fast hint of
            # what's present so the LLM doesn't have to open the file to orient.
            tally: Dict[str, int] = {}
            for r in replies:
                for inv in getattr(r, "invitations", None) or []:
                    suffix = inv.rsplit("/", 1)[-1]
                    tally[suffix] = tally.get(suffix, 0) + 1

            clean_title = _sanitize_filename_component(title)
            ref = f"paper_{number}_{clean_title}"
            file_path = os.path.join(output_dir, f"{ref}.json")

            with open(file_path, "w") as f:
                json.dump(
                    {
                        "submission": s.to_json(),
                        "replies": [r.to_json() for r in replies],
                    },
                    f,
                    indent=2,
                )

            dumped.append(
                {
                    "ref": ref,
                    "id": s.id,
                    "number": number,
                    "title": title,
                    "file_path": os.path.abspath(file_path),
                    "note_count": len(replies),
                    "reply_invitation_tally": tally,
                }
            )
        except Exception as e:
            failed.append(
                {"id": s.id, "number": number, "title": title, "error": str(e)}
            )

    return {
        "status": "completed",
        "message": (
            f"Dumped {len(dumped)} submissions "
            f"({len(excluded_withdrawn)} withdrawn, excluded). Failed: {len(failed)}."
        ),
        "output_dir": os.path.abspath(output_dir),
        "dumped": dumped,
        "excluded_withdrawn": excluded_withdrawn,
        "failed": failed,
    }


def _load_searchable_text(file_path: str) -> str:
    """
    Load a file's content as one searchable text corpus. For '.json' files (the
    dump_ac_batch_submissions output), parses the JSON and flattens every string
    leaf value (recursively) into the corpus, joined by newlines — this correctly
    matches quotes against the *decoded* text (e.g. a quote containing a literal
    newline or double-quote character, which json.dump would otherwise escape),
    rather than against the raw escaped JSON bytes. This is a fully generic
    JSON-flattening operation with no assumptions about field meaning.
    """
    if file_path.endswith(".json"):
        with open(file_path, "r") as f:
            data = json.load(f)

        strings: List[str] = []

        def _walk(obj):
            if isinstance(obj, str):
                strings.append(obj)
            elif isinstance(obj, dict):
                for v in obj.values():
                    _walk(v)
            elif isinstance(obj, list):
                for v in obj:
                    _walk(v)

        _walk(data)
        return "\n".join(strings)

    with open(file_path, "r") as f:
        return f.read()


@mcp.tool()
def verify_quotes_in_batch(
    quotes: List[Dict[str, str]], output_dir: str
) -> Dict[str, Any]:
    """
    Verify that each quote is a literal (grep -F equivalent) substring of the raw
    dump file it claims to come from. Use this to fact-check every attributed quote
    in a meta-review synthesis — including any external citation named in an Action
    Item (paper titles, table/figure/proposition numbers), as long as that text also
    appears verbatim in the dump — before calling render_meta_review_report.

    This tool touches no network and requires no OpenReview credentials — it is a
    pure local file-search step.

    Args:
        quotes: List of {"ref": str, "quote": str} pairs. 'ref' must match a 'ref'
            value from dump_ac_batch_submissions's manifest (the filename stem,
            with or without the '.json' extension) and resolves to
            '<output_dir>/<ref>.json'. 'quote' is checked as an exact literal
            substring — no normalization, no whitespace collapsing, no regex — so a
            paraphrase that isn't truly verbatim will correctly fail.
        output_dir: The output_dir returned by dump_ac_batch_submissions for this batch.

    Returns:
        Totals, plus full detail ONLY for failures, so an all-passing run over a
        large batch stays small regardless of how many quotes were checked.
    """
    text_cache: Dict[str, Optional[str]] = {}
    failures = []
    passed = 0

    for index, item in enumerate(quotes):
        ref = item.get("ref", "")
        quote = item.get("quote", "")
        file_name = ref if ref.endswith(".json") else f"{ref}.json"
        file_path = os.path.join(output_dir, file_name)

        if file_path not in text_cache:
            try:
                text_cache[file_path] = _load_searchable_text(file_path)
            except Exception:
                text_cache[file_path] = None

        text = text_cache[file_path]
        if text is None:
            failures.append(
                {
                    "index": index,
                    "ref": ref,
                    "quote": quote,
                    "reason": "file_not_found",
                    "file_path": file_path,
                }
            )
        elif quote in text:
            passed += 1
        else:
            failures.append(
                {
                    "index": index,
                    "ref": ref,
                    "quote": quote,
                    "reason": "quote_not_found",
                    "file_path": file_path,
                }
            )

    return {
        "total_checked": len(quotes),
        "passed": passed,
        "failed": len(failures),
        "all_passed": len(failures) == 0,
        "failures": failures,
    }


# --- Meta-Review Rendering ---
#
# Every function below is a pure rendering step over data the caller has already
# assembled (and ideally verified with verify_quotes_in_batch) -- no OpenReview
# API calls, no venue-specific interpretation. html.escape() is applied centrally,
# inside these shared helpers, to every reviewer/author-authored string (never at
# call sites) so it is structurally impossible to forget escaping on one path.


def _md_code_span(text: str) -> str:
    """Wrap text in Markdown inline code, using a longer backtick fence if the
    text itself contains a run of backticks that would otherwise end it early."""
    text = str(text)
    max_run = 0
    current = 0
    for ch in text:
        if ch == "`":
            current += 1
            max_run = max(max_run, current)
        else:
            current = 0
    fence = "`" * (max_run + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _item_who(item: Dict[str, Any]) -> List[str]:
    """Every leaf item (strength/weakness/disagreement/action-item) uses 'who'
    (a list); isolated points use 'reviewer' (a single string) since they are by
    definition ungrouped. Normalize both to a list for shared rendering code."""
    if item.get("who"):
        return list(item["who"])
    if item.get("reviewer"):
        return [item["reviewer"]]
    return []


def _md_item_block(item: Dict[str, Any]) -> str:
    claim = item.get("claim", "")
    who_str = f" ({', '.join(_item_who(item))})" if _item_who(item) else ""
    out = [f"**{claim}**{who_str}"]
    if item.get("note"):
        out.append(f"*{item['note']}*")
    for q in item.get("quotes") or []:
        out.append(f"- {q.get('reviewer', '')}: {_md_code_span(q.get('text', ''))}")
    return "\n".join(out)


def _md_isolated_inline(item: Dict[str, Any]) -> str:
    quote_bits = "; ".join(
        _md_code_span(q.get("text", "")) for q in (item.get("quotes") or [])
    )
    claim = item.get("claim", "")
    return f"{claim} — {quote_bits}" if quote_bits else claim


def _md_action_inline(item: Dict[str, Any]) -> str:
    who = _item_who(item)
    refs = f" *[{', '.join(who)}]*" if who else ""
    note = f" ({item['note']})" if item.get("note") else ""
    return f"{item.get('claim', '')}{note}{refs}"


def _build_markdown(synthesis: Dict[str, Any]) -> str:
    """Build the single source-of-truth Markdown report. Heading structure
    ('## Paper <ref>: ...') is matched by the HTML template's client-side JS to
    split this same text into per-paper chunks for the Copy/View-as-Markdown
    buttons -- keep the two in sync if this structure ever changes."""
    venue_title = synthesis.get("venue_display_name") or synthesis.get(
        "venue_id", "Untitled Venue"
    )
    generated_at = synthesis.get("generated_at") or (
        datetime.datetime.now(datetime.timezone.utc).isoformat()
    )

    lines = [
        f"# {venue_title} — Meta-Review Synthesis",
        "",
        f"Generated {generated_at}.",
        "",
    ]

    for paper in synthesis.get("papers", []):
        lines.append(f"## Paper {paper.get('ref', '')}: {paper.get('title', '')}")
        lines.append("")

        lines.append("### Strengths")
        lines.append("")
        strengths = paper.get("strengths") or []
        if strengths:
            for item in strengths:
                lines.append(_md_item_block(item))
                lines.append("")
        else:
            lines.append("*(none noted)*")
            lines.append("")

        lines.append("### Weaknesses")
        lines.append("")
        weaknesses = paper.get("weaknesses") or []
        if weaknesses:
            for item in weaknesses:
                lines.append(_md_item_block(item))
                lines.append("")
        else:
            lines.append("*(none noted)*")
            lines.append("")
        if paper.get("minor"):
            lines.append("#### Minor")
            lines.append("")
            for item in paper["minor"]:
                lines.append(_md_item_block(item))
                lines.append("")

        lines.append("### Disagreements / Conflicts")
        lines.append("")
        disagreements = paper.get("disagreements") or []
        if disagreements:
            for item in disagreements:
                lines.append(_md_item_block(item))
                lines.append("")
        else:
            lines.append("No explicit disagreements were identified among reviewers.")
            lines.append("")

        lines.append("### Isolated points")
        lines.append("")
        isolated = paper.get("isolatedPoints") or []
        if isolated:
            by_reviewer: Dict[str, List[Dict[str, Any]]] = {}
            for item in isolated:
                by_reviewer.setdefault(item.get("reviewer", "Unknown"), []).append(item)
            for reviewer, items in by_reviewer.items():
                lines.append(f"- **{reviewer}:**")
                for item in items:
                    lines.append(f"  - {_md_isolated_inline(item)}")
            lines.append("")
        else:
            lines.append("*(none noted)*")
            lines.append("")

        lines.append("### Action Items for Authors")
        lines.append("")
        action_items = paper.get("actionItems") or {}
        for tier_key, tier_label in (
            ("critical", "Critical"),
            ("medium", "Medium"),
            ("low", "Low"),
        ):
            tier_items = action_items.get(tier_key) or []
            lines.append(f"**{tier_label}**")
            if tier_items:
                for i, item in enumerate(tier_items, start=1):
                    lines.append(f"{i}. {_md_action_inline(item)}")
            else:
                lines.append("*(none)*")
            lines.append("")

        lines.append("---")
        lines.append("")

    excluded = synthesis.get("excludedWithdrawn") or []
    if excluded:
        lines.append("## Excluded (Withdrawn) Submissions")
        lines.append("")
        for e in excluded:
            lines.append(
                f"- #{e.get('number', '?')} {e.get('title', '')} (`{e.get('id', '')}`)"
            )
        lines.append("")
        lines.append("---")
        lines.append("")

    lines.append("## Verification Log")
    lines.append("")
    vlog = synthesis.get("verificationLog") or {}
    lines.append(
        f"Total quotes checked: {vlog.get('total_checked', 0)}. "
        f"Passed: {vlog.get('passed', 0)}. Failed: {vlog.get('failed', 0)}."
    )
    lines.append("")
    for f in vlog.get("failures") or []:
        lines.append(
            f"- **FAILED** `{f.get('ref', '')}` — "
            f"{_md_code_span(f.get('quote', ''))} ({f.get('reason', '')})"
        )
    lines.append("")

    return "\n".join(lines)


def _html_quotes(quotes: Optional[List[Dict[str, str]]]) -> str:
    items = []
    for q in quotes or []:
        reviewer = html.escape(str(q.get("reviewer", "")), quote=True)
        text = html.escape(str(q.get("text", "")), quote=True)
        items.append(
            f'<li><span class="rid">{reviewer}</span>'
            f'<span class="quote-text">&quot;{text}&quot;</span></li>'
        )
    return "\n".join(items)


def _html_point(item: Dict[str, Any], css_class: str) -> str:
    claim = html.escape(str(item.get("claim", "")), quote=True)
    who_html = ", ".join(html.escape(str(w), quote=True) for w in _item_who(item))
    who_span = f' <span class="point-who">({who_html})</span>' if who_html else ""
    note_html = (
        f'<p class="point-note">{html.escape(str(item["note"]), quote=True)}</p>'
        if item.get("note")
        else ""
    )
    return (
        f'<div class="point {css_class}">'
        f'<p class="point-claim">{claim}{who_span}</p>'
        f"{note_html}"
        f'<ul class="quotes">{_html_quotes(item.get("quotes"))}</ul>'
        f"</div>"
    )


def _html_group(
    items: List[Dict[str, Any]],
    css_class: str,
    heading_text: str,
    heading_class: str,
    empty_note: str,
) -> str:
    heading = f'<h3 class="section-heading {heading_class}">{heading_text}</h3>'
    if not items:
        return (
            heading
            + f'<p class="no-conflict-note">{html.escape(empty_note, quote=True)}</p>'
        )
    return heading + "\n".join(_html_point(it, css_class) for it in items)


def _html_isolated_points(items: List[Dict[str, Any]]) -> str:
    heading = '<h3 class="section-heading h-isolated">Isolated points</h3>'
    if not items:
        return heading + '<p class="no-conflict-note">None noted.</p>'
    by_reviewer: Dict[str, List[Dict[str, Any]]] = {}
    for item in items:
        by_reviewer.setdefault(item.get("reviewer", "Unknown"), []).append(item)
    groups = []
    for reviewer, group_items in by_reviewer.items():
        rid = html.escape(str(reviewer), quote=True)
        lis = []
        for it in group_items:
            claim = html.escape(str(it.get("claim", "")), quote=True)
            quote_bits = "; ".join(
                f"&quot;{html.escape(str(q.get('text', '')), quote=True)}&quot;"
                for q in (it.get("quotes") or [])
            )
            suffix = f" — {quote_bits}" if quote_bits else ""
            lis.append(f"<li>{claim}{suffix}</li>")
        groups.append(
            f'<div class="isolated-group"><h5>{rid}</h5><ul>{"".join(lis)}</ul></div>'
        )
    return heading + "\n".join(groups)


def _html_action_tier(
    items: List[Dict[str, Any]], tier_key: str, tier_label: str
) -> str:
    lis = []
    for item in items:
        text = html.escape(str(item.get("claim", "")), quote=True)
        refs_html = "".join(
            f'<span class="rid">{html.escape(str(w), quote=True)}</span>'
            for w in _item_who(item)
        )
        note_html = (
            f" — {html.escape(str(item['note']), quote=True)}"
            if item.get("note")
            else ""
        )
        lis.append(
            f'<li><p class="action-text">{text}</p>'
            f'<p class="action-refs">{refs_html}{note_html}</p></li>'
        )
    body = "".join(lis) if lis else "<li><em>None.</em></li>"
    return (
        f'<div class="action-tier tier-{tier_key}"><span class="tier-label">{tier_label}</span>'
        f'<ol class="action-list">{body}</ol></div>'
    )


def _html_paper_section(paper: Dict[str, Any]) -> str:
    ref = html.escape(str(paper.get("ref", "")), quote=True)
    number = html.escape(str(paper.get("number", "")), quote=True)
    title = html.escape(str(paper.get("title", "")), quote=True)

    reviewers = paper.get("reviewers")
    if not reviewers:
        seen: List[str] = []
        for group_key in ("strengths", "weaknesses", "minor", "disagreements"):
            for item in paper.get(group_key) or []:
                for q in item.get("quotes") or []:
                    r = q.get("reviewer")
                    if r and r not in seen:
                        seen.append(r)
        for item in paper.get("isolatedPoints") or []:
            r = item.get("reviewer")
            if r and r not in seen:
                seen.append(r)
        reviewers = [{"id": r} for r in seen]

    badges = "".join(
        '<span class="rbadge"><b>{}</b>{}</span>'.format(
            html.escape(str(r.get("id", "")), quote=True),
            f" · rating {html.escape(str(r['rating']), quote=True)}"
            if r.get("rating") is not None
            else "",
        )
        for r in reviewers
    )

    action_items = paper.get("actionItems") or {}
    minor_html = ""
    if paper.get("minor"):
        minor_body = "\n".join(_html_point(it, "weak") for it in paper["minor"])
        minor_html = f'<div class="minor-block"><p class="minor-label">Minor</p>{minor_body}</div>'

    return (
        f'<section class="submission" id="{ref}">'
        f'<h2><span class="sub-id">#{number}</span>{title}</h2>'
        f'<div class="reviewer-badges">{badges}</div>'
        f'<div class="md-actions">'
        f'<button class="md-btn" data-mdkey="{ref}" data-action="copy">📋 Copy as Markdown</button>'
        f'<button class="md-btn" data-mdkey="{ref}" data-action="view">👁 View Markdown</button>'
        f"</div>"
        f'<pre class="md-raw" id="md-raw-{ref}" hidden></pre>'
        + _html_group(
            paper.get("strengths") or [],
            "strength",
            "Strengths",
            "h-strengths",
            "No strengths noted.",
        )
        + _html_group(
            paper.get("weaknesses") or [],
            "weak",
            "Weaknesses",
            "h-weaknesses",
            "No weaknesses noted.",
        )
        + minor_html
        + _html_group(
            paper.get("disagreements") or [],
            "conflict",
            "Disagreements / Conflicts",
            "h-conflicts",
            "No explicit disagreements were identified among reviewers.",
        )
        + _html_isolated_points(paper.get("isolatedPoints") or [])
        + '<h3 class="section-heading h-actions">Action Items for Authors</h3>'
        + _html_action_tier(action_items.get("critical") or [], "critical", "Critical")
        + _html_action_tier(action_items.get("medium") or [], "medium", "Medium")
        + _html_action_tier(action_items.get("low") or [], "low", "Low")
        + "</section>"
    )


def _html_sidebar_nav(papers: List[Dict[str, Any]]) -> str:
    items = []
    for p in papers:
        ref = html.escape(str(p.get("ref", "")), quote=True)
        title = html.escape(str(p.get("title", "")), quote=True)
        number = html.escape(str(p.get("number", "")), quote=True)
        items.append(
            f'<li><a class="navlink" href="#{ref}" data-target="{ref}">'
            f"<span>#{number} {title}</span></a></li>"
        )
    return "\n".join(items)


def _html_excluded_withdrawn(excluded: List[Dict[str, Any]]) -> str:
    if not excluded:
        return ""
    lis = "".join(
        f"<li>#{html.escape(str(e.get('number', '')), quote=True)} "
        f"{html.escape(str(e.get('title', '')), quote=True)} "
        f"(<code>{html.escape(str(e.get('id', '')), quote=True)}</code>)</li>"
        for e in excluded
    )
    return (
        '<section class="submission" id="excluded-withdrawn">'
        "<h2>Excluded (Withdrawn) Submissions</h2>"
        f"<ul>{lis}</ul>"
        "</section>"
    )


def _html_verification_log(vlog: Dict[str, Any]) -> str:
    total = vlog.get("total_checked", 0)
    passed = vlog.get("passed", 0)
    failed = vlog.get("failed", 0)
    failures = vlog.get("failures") or []
    status_class = "pass" if failed == 0 else "fail"
    status_text = f"{passed}/{total} PASS" if failed == 0 else f"{failed} FAILED"
    failure_html = ""
    if failures:
        items = "".join(
            f"<li><code>{html.escape(str(f.get('ref', '')), quote=True)}</code>: "
            f"&quot;{html.escape(str(f.get('quote', '')), quote=True)}&quot; "
            f"({html.escape(str(f.get('reason', '')), quote=True)})</li>"
            for f in failures
        )
        failure_html = f"<ul>{items}</ul>"
    return (
        '<details class="vlog" open>'
        f'<summary><span>Quote verification</span><span class="{status_class}">{status_text}</span></summary>'
        f"<p>Total checked: {total}. Passed: {passed}. Failed: {failed}.</p>"
        f"{failure_html}"
        "</details>"
    )


def _escape_for_inline_script(text: str) -> str:
    """Make text safe to embed inside a <script type="text/plain"> block by
    splitting any literal '</script' sequence (case-insensitive) so it can never
    prematurely close the tag. Do not otherwise alter the text -- it must stay
    byte-identical to the standalone Markdown file for 'Copy as Markdown' parity."""
    return re.sub(r"(?i)</script", "<\\/script", text)


def _build_html(synthesis: Dict[str, Any], raw_markdown: str) -> str:
    template_path = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "templates",
        "meta_review_report.html.tmpl",
    )
    with open(template_path, "r") as f:
        template_text = f.read()

    venue_title = synthesis.get("venue_display_name") or synthesis.get(
        "venue_id", "Untitled Venue"
    )
    generated_at = synthesis.get("generated_at") or (
        datetime.datetime.now(datetime.timezone.utc).isoformat()
    )
    papers = synthesis.get("papers", [])

    return string.Template(template_text).substitute(
        venue_title=html.escape(str(venue_title), quote=True),
        generated_at=html.escape(str(generated_at), quote=True),
        sidebar_nav_html=_html_sidebar_nav(papers),
        papers_html="\n".join(_html_paper_section(p) for p in papers),
        excluded_withdrawn_html=_html_excluded_withdrawn(
            synthesis.get("excludedWithdrawn") or []
        ),
        verification_log_html=_html_verification_log(
            synthesis.get("verificationLog") or {}
        ),
        raw_markdown_escaped=_escape_for_inline_script(raw_markdown),
    )


@mcp.tool()
def render_meta_review_report(
    synthesis: Dict[str, Any],
    output_dir: str,
    filename_stem: str = "meta_review_report",
) -> Dict[str, Any]:
    """
    Render a per-paper meta-review synthesis into both a Markdown report and a
    single self-contained HTML report (sidebar nav with scroll-spy, color-coded
    strength/weakness/disagreement/action-item sections, collapsible verification
    log, and copy/view/download-as-markdown buttons), using the bundled template at
    openreview_mcp/templates/meta_review_report.html.tmpl.

    Call the 'ac_meta_review_workflow' prompt for the full synthesis JSON schema.
    This tool performs no network calls and requires no OpenReview credentials --
    it only renders data the caller has already assembled and (ideally) verified
    with verify_quotes_in_batch.

    Args:
        synthesis: The synthesis payload (see the JSON schema documented in the
            'ac_meta_review_workflow' prompt).
        output_dir: Directory to write '<filename_stem>.md' and
            '<filename_stem>.html' into. Created if missing.
        filename_stem: Base filename (without extension) for both outputs.

    Returns:
        Paths and counts only -- never the rendered content inline.
    """
    os.makedirs(output_dir, exist_ok=True)

    markdown_text = _build_markdown(synthesis)
    html_text = _build_html(synthesis, markdown_text)

    md_path = os.path.join(output_dir, f"{filename_stem}.md")
    html_path = os.path.join(output_dir, f"{filename_stem}.html")

    with open(md_path, "w") as f:
        f.write(markdown_text)
    with open(html_path, "w") as f:
        f.write(html_text)

    papers = synthesis.get("papers", [])
    counts = {
        "strengths": sum(len(p.get("strengths") or []) for p in papers),
        "weaknesses": sum(len(p.get("weaknesses") or []) for p in papers),
        "minor": sum(len(p.get("minor") or []) for p in papers),
        "disagreements": sum(len(p.get("disagreements") or []) for p in papers),
        "isolated_points": sum(len(p.get("isolatedPoints") or []) for p in papers),
        "action_items": {
            tier: sum(len((p.get("actionItems") or {}).get(tier) or []) for p in papers)
            for tier in ("critical", "medium", "low")
        },
    }

    return {
        "status": "success",
        "output_dir": os.path.abspath(output_dir),
        "markdown_path": os.path.abspath(md_path),
        "html_path": os.path.abspath(html_path),
        "paper_count": len(papers),
        "excluded_withdrawn_count": len(synthesis.get("excludedWithdrawn") or []),
        "counts": counts,
    }


# --- Reviewer Tools ---


@mcp.tool()
@retry_on_429()
def get_reviewer_assignments(venue_id: str) -> List[Dict[str, Any]]:
    """List submissions the user is assigned to review."""
    client = get_client()
    my_id = client.profile.id

    assignments = client.get_all_edges(
        invitation=f"{venue_id}/Reviewers/-/Assignment", tail=my_id
    )

    submission_ids = [edge.head for edge in assignments]
    if not submission_ids:
        return []

    submissions = [client.get_note(sid) for sid in submission_ids]
    results = []
    for s in submissions:
        data = s.to_json()
        data["is_withdrawn"] = "Withdrawn_Submission" in str(
            s.content.get("venueid", {}).get("value", "")
        )
        results.append(data)
    return results


# --- Author Tools ---


@mcp.tool()
@retry_on_429()
def get_my_submissions(venue_id: str) -> List[Dict[str, Any]]:
    """List all submissions where the user is an author."""
    client = get_client()
    my_id = client.profile.id

    # Try common author identification methods
    submissions = client.get_all_notes(
        invitation=f"{venue_id}/-/Submission", content={"authorids": my_id}
    )

    # If empty, try searching in authors list
    if not submissions:
        # Some venues might use a different filter
        pass

    return [s.to_json() for s in submissions]


@mcp.tool()
@retry_on_429()
def search_submissions(venue_id: str, query: str) -> List[Dict[str, Any]]:
    """Search for submissions in a venue by title or abstract keywords."""
    client = get_client()
    # Simple search by fetching and filtering
    submissions = client.get_all_notes(invitation=f"{venue_id}/-/Submission")

    results = []
    query = query.lower()
    for s in submissions:
        title = s.content.get("title", {}).get("value", "").lower()
        abstract = s.content.get("abstract", {}).get("value", "").lower()
        if query in title or query in abstract:
            results.append(s.to_json())

    return results


@mcp.tool()
@retry_on_429()
def get_venue_deadlines(venue_id: str) -> List[Dict[str, Any]]:
    """Get important deadlines for a venue."""
    client = get_client()
    invitations = client.get_all_invitations(prefix=f"{venue_id}/")

    deadlines = []
    for inv in invitations:
        if inv.duedate:
            # Convert timestamp to human readable
            import datetime

            dt = datetime.datetime.fromtimestamp(inv.duedate / 1000.0)
            deadlines.append(
                {
                    "invitation": inv.id,
                    "deadline": dt.isoformat(),
                    "name": inv.id.split("/")[-1],
                }
            )

    return deadlines


@mcp.tool()
@retry_on_429()
def get_venue_invitation_types(venue_id: str) -> List[str]:
    """
    Get all unique invitation suffixes (types) available for a venue.
    This helps discover the exact names of tasks (e.g., 'Review', 'Official_Comment', 'Rebuttal_Acknowledgement').
    """
    client = get_client()
    invitations = client.get_all_invitations(prefix=f"{venue_id}/")

    suffixes = set()
    for inv in invitations:
        parts = inv.id.split("/-/")
        if len(parts) > 1:
            suffixes.add(parts[-1])
        else:
            suffixes.add(inv.id.split("/")[-1])

    return sorted(list(suffixes))


@mcp.tool()
@retry_on_429()
def get_server_time() -> Dict[str, Any]:
    """
    Get the current time from the OpenReview server.
    Useful for synchronizing cron jobs or checking for clock drift.
    """
    client = get_client()
    # Use a simple, fast request
    response = client.session.get(client.baseurl + "/groups", params={"id": "public"})
    server_date_str = response.headers.get("Date")

    import datetime

    # Parse 'Mon, 04 May 2026 09:28:05 GMT'
    server_dt = datetime.datetime.strptime(server_date_str, "%a, %d %b %Y %H:%M:%S %Z")
    local_dt = datetime.datetime.now(datetime.timezone.utc)

    return {
        "server_time_gmt": server_date_str,
        "server_timestamp_ms": int(server_dt.timestamp() * 1000),
        "local_time_utc": local_dt.isoformat(),
        "drift_seconds": (
            server_dt.replace(tzinfo=datetime.timezone.utc) - local_dt
        ).total_seconds(),
    }


def _parse_since(since: Optional[str]) -> int:
    """Parse a time duration string (e.g. '1d', '2h', '30m') to a millisecond timestamp."""
    if not since:
        return 0
    import datetime
    import re

    now = datetime.datetime.now()
    match = re.match(r"(\d+)([dhmin]*)", since.lower())
    if not match:
        return 0

    value, unit = match.groups()
    value = int(value)
    if unit.startswith("d"):
        delta = datetime.timedelta(days=value)
    elif unit.startswith("h"):
        delta = datetime.timedelta(hours=value)
    elif unit.startswith("m"):
        delta = datetime.timedelta(minutes=value)
    else:
        delta = datetime.timedelta(days=value)

    return int((now - delta).timestamp() * 1000)


def _summarize_note(note: Any) -> Dict[str, Any]:
    """Create a token-savvy summary of a note."""
    summary_content = {}
    for k, v in note.content.items():
        val = v.get("value") if isinstance(v, dict) else v
        if isinstance(val, str) and len(val) > 500:
            val = val[:500] + "... [truncated]"
        summary_content[k] = val

    return {
        "id": note.id,
        "forum": note.forum,
        "replyto": note.replyto,
        "signatures": note.signatures,
        "invitations": getattr(note, "invitations", []),
        "readers": note.readers,
        "content": summary_content,
        "cdate": note.cdate,
    }


@mcp.tool()
@retry_on_429()
def get_ac_updates(
    venue_id: str, since: Optional[str] = None, limit: int = 20
) -> List[Dict[str, Any]]:
    """
    Get forum updates for papers where you are Area Chair.
    Filters for reviews, official comments, and rebuttals.
    'since' can be '1d', '2h', '30m' or a millisecond timestamp.
    """
    client = get_client()
    my_id = client.profile.id
    since_ts = _parse_since(since)

    # Get assigned submissions as AC
    assignments = _get_ac_assignment_edges(client, venue_id, my_id)
    forums = [e.head for e in assignments]
    if not forums:
        return []

    updates = []
    for forum_id in forums:
        notes = client.get_all_notes(forum=forum_id, mintcdate=since_ts)
        for n in notes:
            # We want almost everything in the forum as AC
            updates.append(_summarize_note(n))

    updates.sort(key=lambda x: x["cdate"] if x["cdate"] else 0, reverse=True)
    return updates[:limit]


@mcp.tool()
@retry_on_429()
def get_reviewer_updates(
    venue_id: str, since: Optional[str] = None, limit: int = 20
) -> List[Dict[str, Any]]:
    """
    Get updates for papers you are reviewing.
    Filters for AC comments, other reviewer comments (if visible), and author rebuttals.
    """
    client = get_client()
    my_id = client.profile.id
    since_ts = _parse_since(since)

    # Get assigned submissions as Reviewer
    assignments = client.get_all_edges(
        invitation=f"{venue_id}/Reviewers/-/Assignment", tail=my_id
    )
    forums = [e.head for e in assignments]
    if not forums:
        return []

    updates = []
    for forum_id in forums:
        notes = client.get_all_notes(forum=forum_id, mintcdate=since_ts)
        for n in notes:
            # Reviewers should see new comments/rebuttals
            invs = getattr(n, "invitations", [])
            if any(
                "Comment" in inv
                or "Rebuttal" in inv
                or "Decision" in inv
                or "Acknowledgement" in inv
                or "Acknowledgment" in inv
                for inv in invs
            ):
                updates.append(_summarize_note(n))

    updates.sort(key=lambda x: x["cdate"] if x["cdate"] else 0, reverse=True)
    return updates[:limit]


@mcp.tool()
@retry_on_429()
def get_author_updates(
    venue_id: str, since: Optional[str] = None, limit: int = 20
) -> List[Dict[str, Any]]:
    """
    Get updates for your own submissions.
    Filters for new reviews, AC comments, and official public comments.
    """
    client = get_client()
    my_id = client.profile.id
    since_ts = _parse_since(since)

    # Get my submissions
    submissions = client.get_all_notes(
        invitation=f"{venue_id}/-/Submission", content={"authorids": my_id}
    )
    forums = [s.forum for s in submissions]
    if not forums:
        return []

    updates = []
    for forum_id in forums:
        notes = client.get_all_notes(forum=forum_id, mintcdate=since_ts)
        for n in notes:
            # Authors care about reviews and comments
            invs = getattr(n, "invitations", [])
            if any(
                "Review" in inv or "Comment" in inv or "Decision" in inv for inv in invs
            ):
                updates.append(_summarize_note(n))

    updates.sort(key=lambda x: x["cdate"] if x["cdate"] else 0, reverse=True)
    return updates[:limit]


@mcp.tool()
@retry_on_429()
def get_discussion_updates(venue_id: str, limit: int = 10) -> List[Dict[str, Any]]:
    """Get the most recent comments/rebuttals in assigned forums (for ACs/Reviewers)."""
    # This is now a simplified version of get_ac_updates/get_reviewer_updates combined
    client = get_client()
    my_id = client.profile.id

    # Get all assigned submissions (AC or Reviewer)
    ac_assignments = _get_ac_assignment_edges(client, venue_id, my_id)
    rev_assignments = client.get_all_edges(
        invitation=f"{venue_id}/Reviewers/-/Assignment", tail=my_id
    )

    forums = list(set([e.head for e in ac_assignments + rev_assignments]))
    if not forums:
        return []

    # Get all notes in these forums, sorted by creation date
    all_notes = []
    for forum_id in forums:
        notes = client.get_all_notes(forum=forum_id)
        for n in notes:
            invs = getattr(n, "invitations", [])
            if any(
                "/-/" in inv
                and (
                    "Comment" in inv
                    or "Rebuttal" in inv
                    or "Acknowledgement" in inv
                    or "Acknowledgment" in inv
                )
                for inv in invs
            ):
                all_notes.append(n)

    # Sort by cdate descending
    all_notes.sort(key=lambda x: x.cdate if x.cdate else 0, reverse=True)

    return [_summarize_note(n) for n in all_notes[:limit]]


@mcp.tool()
@retry_on_429()
def get_submission_feedback(submission_id: str) -> Dict[str, Any]:
    """Get all visible reviews and comments for a submission (useful for Authors)."""
    # Reuse get_submission_details but we can filter or format specifically for authors
    return get_submission_details(submission_id)


@mcp.tool()
@retry_on_429()
def get_reviewer_emails(
    reviewer_ids: List[str], venue_id: Optional[str] = None
) -> Dict[str, str]:
    """
    Get the preferred emails for a list of reviewer profile IDs.

    This tool uses a multi-stage approach to unmask emails:
    1. Direct profile lookup using get_profiles.
    2. Lookup using Preferred_Email edges (v2 standard).
    3. Fallback to venue-specific Registration notes (v2).
    4. Fallback to Tilde group members.
    5. Fallback to recent message delivery logs.
    """
    client = get_client()
    results = {}

    def extract_email_from_val(val):
        """Helper to extract email from potential v2 nested value."""
        if isinstance(val, dict):
            val = val.get("value")

        if isinstance(val, list):
            for e in val:
                if e and isinstance(e, str) and "@" in e and "****" not in e:
                    return e
        elif val and isinstance(val, str) and "@" in val and "****" not in val:
            return val
        return None

    def extract_email(profile):
        """Helper to extract unmasked email from a profile object."""
        # Try different fields, handling both v1 and v2 (nested) formats
        fields = ["preferredEmail", "emailsConfirmed", "emails"]
        for field in fields:
            email = extract_email_from_val(profile.content.get(field))
            if email:
                return email
        return None

    # 1. Batch lookup profiles (using get_profiles)
    try:
        # split into batches of 50 to be safe
        for i in range(0, len(reviewer_ids), 50):
            batch = reviewer_ids[i : i + 50]
            # get_profiles is often more permissive than search_profiles for direct IDs
            profiles = client.get_profiles(id=batch)
            for p in profiles:
                email = extract_email(p)
                if email:
                    results[p.id] = email
                else:
                    results[p.id] = "Masked"
    except Exception:
        # Individual lookup fallback
        for rid in reviewer_ids:
            if rid not in results:
                try:
                    p = client.get_profile(rid)
                    email = extract_email(p)
                    results[rid] = email if email else "Masked"
                except Exception:
                    results[rid] = "Not found"

    # 2. Preferred_Email edges (v2 mechanism)
    # Some venues store preferred emails in edges readable by ACs
    masked_ids = [
        rid for rid, email in results.items() if email in ["Masked", "Not found"]
    ]
    if venue_id and masked_ids:
        try:
            # Invitation is typically venue_id/-/Preferred_Email
            # We try to get all edges and filter locally
            edges = client.get_all_edges(invitation=f"{venue_id}/-/Preferred_Emails")
            edge_map = {e.head: e.tail for e in edges if e.head in masked_ids}
            for rid, email in edge_map.items():
                if email and "@" in email:
                    results[rid] = email
        except Exception:
            pass

    # 3. If still masked and venue_id is provided, try Registration notes
    masked_ids = [
        rid for rid, email in results.items() if email in ["Masked", "Not found"]
    ]
    if venue_id and masked_ids:
        try:
            # Common registration invitation in v2
            for rid in masked_ids:
                # Registration notes usually have an 'email' field in content
                # and the reviewer is the signature.
                notes = client.get_all_notes(
                    invitation=f"{venue_id}/Reviewers/-/Registration", signature=rid
                )
                if not notes:
                    # Try general Registration if the above is too specific
                    notes = client.get_all_notes(
                        invitation=f"{venue_id}/-/Registration", signature=rid
                    )

                if notes:
                    reg_email = extract_email_from_val(notes[0].content.get("email"))
                    if reg_email:
                        results[rid] = reg_email
        except Exception:
            pass

    # 4. Tilde group members fallback
    # Tilde groups (~Name1) often contain the email in their members list
    masked_ids = [
        rid for rid, email in results.items() if email in ["Masked", "Not found"]
    ]
    for rid in masked_ids:
        if rid.startswith("~"):
            try:
                group = client.get_group(rid)
                for member in group.members:
                    if "@" in member and "****" not in member:
                        results[rid] = member
                        break
            except Exception:
                pass

    # 5. Final fallback: search message logs
    masked_ids = [
        rid for rid, email in results.items() if email in ["Masked", "Not found"]
    ]
    if venue_id and masked_ids:
        try:
            # Fetch recent messages. We check first 300 messages.
            for i in range(3):
                messages = client.get_messages(offset=i * 100, limit=100)
                if not messages:
                    break

                for msg in messages:
                    recipient_email = msg.get("content", {}).get("to")
                    if (
                        not recipient_email
                        or "@" not in recipient_email
                        or "****" in recipient_email
                    ):
                        continue

                    text = msg.get("content", {}).get("text", "")
                    subject = msg.get("content", {}).get("subject", "")

                    for rid in masked_ids:
                        # Check if message mentions the ID or was sent to it
                        if (
                            rid in text
                            or rid in subject
                            or rid == msg.get("signature")
                            or rid == msg.get("to")
                        ):
                            results[rid] = recipient_email
        except Exception:
            pass

    return results


@mcp.tool()
@retry_on_429()
def get_group_members(group_id: str) -> Dict[str, Any]:
    """
    Get the member IDs of any group the caller can read.

    Examples (ICLR 2027, paper 5963):
    - `ICLR.cc/2027/Conference/Submission5963/Reviewer_gHLx` -> that reviewer's
      `~Name1` profile ID (the handle-to-person mapping).
    - `ICLR.cc/2027/Conference/Submission5963/Reviewers` -> the anonymous group
      IDs (e.g. `.../Reviewer_gHLx`), usable as message recipients.

    The same lookup works for ACs, SACs, a paper's authors, etc.
    Use `get_profiles` to turn `~Name1` member IDs into names and emails.
    """
    client = get_client()
    group = client.get_group(group_id)
    return {"group_id": group.id, "members": list(group.members or [])}


def _profile_preferred_name(profile: Any) -> Optional[str]:
    """Preferred (else first) fullname from a v2 profile, or None."""
    names = (profile.content or {}).get("names") or []
    preferred = [n for n in names if isinstance(n, dict) and n.get("preferred")]
    chosen = preferred[0] if preferred else (names[0] if names else None)
    if isinstance(chosen, dict):
        return chosen.get("fullname") or None
    return None


def _profile_preferred_email(profile: Any) -> Optional[str]:
    """First unmasked email from a v2 profile, or None."""
    content = profile.content or {}
    for field in ("preferredEmail", "emailsConfirmed", "emails"):
        val = content.get(field)
        if isinstance(val, dict):
            val = val.get("value")
        candidates = val if isinstance(val, list) else [val]
        for e in candidates:
            if e and isinstance(e, str) and "@" in e and "****" not in e:
                return e
    return None


@mcp.tool()
@retry_on_429()
def get_profiles(profile_ids: List[str]) -> List[Dict[str, Any]]:
    """
    Get the display name and preferred email for a list of `~Name1` profile IDs.

    Generalizes `get_profile` (which only returns your own profile) to arbitrary
    IDs. Returns one entry per requested ID, in input order:
    `{"id", "name", "email"}`. `name`/`email` are null when the profile was not
    found or the email is masked; use `get_reviewer_emails` with a `venue_id` to
    attempt unmasking via fallbacks.
    """
    client = get_client()
    found: Dict[str, Any] = {}
    for i in range(0, len(profile_ids), 50):
        batch = profile_ids[i : i + 50]
        try:
            for p in client.get_profiles(id=batch):
                found[p.id] = p
        except Exception:
            # Fall back to one-by-one lookup so a bad ID doesn't sink the batch
            for pid in batch:
                try:
                    p = client.get_profile(pid)
                    found[p.id] = p
                except Exception:
                    pass

    results = []
    for pid in profile_ids:
        p = found.get(pid)
        results.append(
            {
                "id": pid,
                "name": _profile_preferred_name(p) if p else None,
                "email": _profile_preferred_email(p) if p else None,
            }
        )
    return results


@mcp.tool()
@retry_on_429()
def get_inbox_summary(
    venue_id: str, since: Optional[str] = None, limit: int = 50
) -> List[Dict[str, Any]]:
    """
    Get a dense summary of all recent activity in your assigned forums.
    Returns only the most critical information (who, what, paper #, snippet)
    to minimize token usage for automated agents.
    """
    client = get_client()
    my_id = client.profile.id
    since_ts = _parse_since(since)
    import time

    # Get all assigned forums (AC or Reviewer)
    ac_assignments = _get_ac_assignment_edges(client, venue_id, my_id)
    rev_assignments = client.get_all_edges(
        invitation=f"{venue_id}/Reviewers/-/Assignment", tail=my_id
    )
    forums = list(set([e.head for e in ac_assignments + rev_assignments]))
    if not forums:
        return []

    # Pre-fetch submission notes to get paper numbers
    submissions = client.get_notes_by_ids(ids=forums)
    forum_to_number = {s.id: s.number for s in submissions}

    summary_list = []
    for forum_id in forums:
        notes = client.get_all_notes(forum=forum_id, mintcdate=since_ts)
        for n in notes:
            # Exclude the submission note itself
            if n.id == forum_id:
                continue

            # Identify the type of message
            invs = getattr(n, "invitations", [])
            msg_type = "Comment"
            if any("Review" in inv for inv in invs):
                msg_type = "Review"
            elif any("Decision" in inv for inv in invs):
                msg_type = "Decision"
            elif any("Rebuttal" in inv for inv in invs):
                msg_type = "Rebuttal"

            # Get the content snippet
            content = n.content
            snippet = ""
            for field in ["comment", "review", "summary", "decision", "confirmation"]:
                val = (
                    content.get(field, {}).get("value")
                    if isinstance(content.get(field), dict)
                    else content.get(field)
                )
                if val:
                    snippet = (
                        str(val)[:200] + "..." if len(str(val)) > 200 else str(val)
                    )
                    break

            summary_list.append(
                {
                    "paper": forum_to_number.get(forum_id, "Unknown"),
                    "from": n.signatures[0].split("/")[-1],
                    "type": msg_type,
                    "snippet": snippet,
                    "date": (
                        time.strftime("%Y-%m-%d %H:%M", time.gmtime(n.cdate / 1000.0))
                        if n.cdate
                        else "Unknown"
                    ),
                }
            )

    summary_list.sort(key=lambda x: x["date"], reverse=True)
    return summary_list[:limit]


@mcp.tool()
@retry_on_429()
def get_invitation_status(
    venue_id: str, invitation_suffix: str, role: str = "Reviewers"
) -> List[Dict[str, Any]]:
    """
    Check which participants of a given role have completed a specific invitation.
    Useful for tracking 'Review_Confirmation', 'Official_Comment', etc.
    """
    client = get_client()
    my_id = client.profile.id

    # Get all papers assigned to me as AC
    assignments = _get_ac_assignment_edges(client, venue_id, my_id)
    forums = [e.head for e in assignments]
    if not forums:
        return []

    # Get submission details (titles and numbers)
    submissions = client.get_notes_by_ids(ids=forums)
    forum_to_info = {
        s.id: {
            "title": s.content.get("title", {}).get("value")
            if isinstance(s.content.get("title"), dict)
            else s.content.get("title"),
            "number": s.number,
        }
        for s in submissions
    }

    status_report = []
    for forum_id in forums:
        info = forum_to_info.get(forum_id, {"title": "Unknown", "number": "?"})

        # Get all participants of this role for this paper
        part_edges = client.get_all_edges(
            invitation=f"{venue_id}/{role}/-/Assignment", head=forum_id
        )
        assigned_participants = [e.tail for e in part_edges]

        # Get all notes for this invitation
        # We fetch all notes in the forum and filter locally to handle deeply nested
        # invitation paths (e.g., Submission5/Official_Review1/Rebuttal1/-/Rebuttal_Acknowledgement)
        try:
            all_forum_notes = client.get_all_notes(forum=forum_id)
            completed_notes = []
            for n in all_forum_notes:
                invs = getattr(n, "invitations", [])
                if any(f"/-/{invitation_suffix}" in inv for inv in invs):
                    completed_notes.append(n)
        except Exception:
            completed_notes = []

        completed_anonymous_groups = []
        for n in completed_notes:
            completed_anonymous_groups.extend(n.signatures)

        # Resolve anonymous groups to their members
        completed_members = []
        for anon_id in completed_anonymous_groups:
            try:
                # Cache results for performance? No, let's keep it simple for now
                g = client.get_group(anon_id)
                completed_members.extend(g.members)
            except Exception:
                continue

        # Identify missing
        missing = []
        for rid in assigned_participants:
            if rid not in completed_members:
                missing.append(rid)

        status_report.append(
            {
                "paper_number": info["number"],
                "title": info["title"],
                "total_assigned": len(assigned_participants),
                "completed_count": len(assigned_participants) - len(missing),
                "missing_participants": missing,
            }
        )

    return status_report


@mcp.tool()
@retry_on_429()
def get_rebuttal_acknowledgement_status(venue_id: str) -> List[Dict[str, Any]]:
    """
    Check which reviewers have completed the Rebuttal Acknowledgement.
    This is a convenience wrapper that automatically detects the correct
    invitation name (e.g., Rebuttal_Acknowledgement vs Rebuttal_Acknowledgment).
    """
    report1 = get_invitation_status(
        venue_id=venue_id, invitation_suffix="Rebuttal_Acknowledgement"
    )
    report2 = get_invitation_status(
        venue_id=venue_id, invitation_suffix="Rebuttal_Acknowledgment"
    )

    total_completed1 = sum(r.get("completed_count", 0) for r in report1)
    total_completed2 = sum(r.get("completed_count", 0) for r in report2)

    if total_completed2 > total_completed1:
        return report2
    return report1


@mcp.tool()
@retry_on_429()
def download_batch_pdfs(
    venue_id: str,
    role: str = "Reviewers",
    output_dir: Optional[str] = None,
    delay: float = 1.0,
) -> Dict[str, Any]:
    """
    Batch download all PDFs for papers assigned to the user as an Area Chair or Reviewer.
    Includes proactive delays between downloads to prevent hitting OpenReview rate limits.

    Args:
        venue_id: The ID of the venue (e.g., 'collas.org/2026/Conference').
        role: The role, either 'Reviewers' (default) or 'Area_Chairs' (also accepts 'Area_Chair', 'AC', 'Reviewer').
        output_dir: Directory where PDFs will be saved. Defaults to 'downloads/<venue_id>/<role>' under current workspace.
        delay: Proactive delay in seconds between consecutive PDF downloads (default: 1.0s).
    """
    client = get_client()

    # Normalize role
    normalized_role = role.lower().strip()
    if normalized_role in ["ac", "area_chair", "area_chairs"]:
        role_name = "Area_Chairs"
    elif normalized_role in ["reviewer", "reviewers"]:
        role_name = "Reviewers"
    else:
        role_name = role

    # Get assignments
    submissions = _get_assigned_submissions(client, venue_id, role_name)

    if not submissions:
        return {
            "status": "success",
            "message": f"No assignments found for role '{role_name}' in venue '{venue_id}'.",
            "downloaded": [],
            "failed": [],
        }

    # Resolve output directory
    if not output_dir:
        # Sanitize venue_id for folder naming
        safe_venue = re.sub(r"[^a-zA-Z0-9_\-]", "_", venue_id)
        output_dir = os.path.join("downloads", safe_venue, role_name)

    os.makedirs(output_dir, exist_ok=True)

    downloaded = []
    failed = []

    for i, s in enumerate(submissions):
        title = s.content.get("title", {}).get("value", "No Title")
        number = s.number

        # Sanitize title for filename
        clean_title = _sanitize_filename_component(title)
        filename = f"paper_{number}_{clean_title}.pdf"
        file_path = os.path.join(output_dir, filename)

        # Proactive delay to avoid rate limit
        if i > 0 and delay > 0:
            time.sleep(delay)

        try:
            # Download PDF binary content
            pdf_data = client.get_pdf(id=s.id)

            with open(file_path, "wb") as f:
                f.write(pdf_data)

            downloaded.append(
                {
                    "id": s.id,
                    "number": number,
                    "title": title,
                    "file_path": os.path.abspath(file_path),
                }
            )
        except Exception as e:
            failed.append(
                {"id": s.id, "number": number, "title": title, "error": str(e)}
            )

    return {
        "status": "completed",
        "message": f"Batch download completed. Successful: {len(downloaded)}, Failed: {len(failed)}",
        "output_dir": os.path.abspath(output_dir),
        "downloaded": downloaded,
        "failed": failed,
    }


def _parse_submission_id(submission_id_or_url: str) -> str:
    """Extract a submission or forum ID from a raw ID string or an OpenReview URL."""
    s = submission_id_or_url.strip()
    if "openreview.net" in s or "id=" in s:
        parsed = urllib.parse.urlparse(s)
        qs = urllib.parse.parse_qs(parsed.query)
        if "id" in qs and qs["id"]:
            return qs["id"][0]
    return s


def _extract_note_attachments(note: Any) -> List[Dict[str, Any]]:
    """
    Discover all attachment fields from an OpenReview Note object.
    Detects attachments when content value contains '/attachment/' or '/pdf/'
    or has common file extensions.
    """
    attachments = []
    content = getattr(note, "content", {}) or {}
    for field_name, field_val in content.items():
        if isinstance(field_val, dict):
            val_str = str(field_val.get("value") or "")
        else:
            val_str = str(field_val or "")

        if not val_str:
            continue

        is_attachment = False
        if "/attachment/" in val_str or "/pdf/" in val_str:
            is_attachment = True
        elif field_name.lower() in [
            "rebuttal",
            "supplementary_material",
            "attachment",
            "rebuttal_file",
            "author_rebuttal",
            "rebuttal_attachment",
            "decision_file",
        ] and (
            re.search(
                r"\.(pdf|zip|tar|gz|tgz|bz2|7z|csv|tsv|docx?|pptx?)$",
                val_str,
                re.I,
            )
            or val_str.startswith("/")
        ):
            is_attachment = True

        if is_attachment:
            ext_match = re.search(r"\.([a-zA-Z0-9]+)(?:$|\?)", val_str)
            ext = ext_match.group(1).lower() if ext_match else "pdf"

            attachments.append(
                {
                    "note_id": note.id,
                    "field_name": field_name,
                    "value": val_str,
                    "ext": ext,
                    "invitations": getattr(note, "invitations", []),
                }
            )
    return attachments


def _download_attachment_data(
    client: Any, note_id: str, field_name: str, value: str = ""
) -> bytes:
    """Download attachment binary content from OpenReview client with fallbacks."""
    try:
        if hasattr(client, "get_attachment"):
            try:
                return client.get_attachment(field_name, id=note_id)
            except TypeError:
                return client.get_attachment(note_id, field_name)
    except Exception as e:
        if field_name == "pdf" or "/pdf/" in value:
            try:
                return client.get_pdf(id=note_id)
            except Exception:
                pass
        raise e

    if field_name == "pdf" or "/pdf/" in value:
        return client.get_pdf(id=note_id)

    raise ValueError(
        f"Unable to download attachment '{field_name}' for note '{note_id}'."
    )


@mcp.tool()
@retry_on_429()
def download_submission_attachments(
    submission_id_or_url: str,
    attachment_type: str = "rebuttal",
    output_dir: Optional[str] = None,
    include_replies: bool = True,
) -> Dict[str, Any]:
    """
    Download attached files (such as author rebuttals, supplementary material, etc.)
    for a specific OpenReview submission or forum.

    Args:
        submission_id_or_url: The OpenReview submission/forum ID (e.g. 'TmGjiyXgaq')
            or full forum URL (e.g. 'https://openreview.net/forum?id=TmGjiyXgaq&...').
        attachment_type: Filter for which attachment to download:
            - 'rebuttal' (default): downloads author rebuttal attachment(s).
            - 'supplementary_material': downloads supplementary material.
            - 'all': downloads all attached files found in the submission (and replies).
            - or any specific field name (e.g., 'pdf', 'code').
        output_dir: Target directory where files will be saved.
            Defaults to 'downloads/<sanitized_venue>/paper_<number>_attachments'.
        include_replies: If True (default), also searches reply notes in the forum
            (e.g., author rebuttal comment notes) for attachments.
    """
    client = get_client()
    sub_id = _parse_submission_id(submission_id_or_url)
    submission = client.get_note(sub_id)

    notes = [submission]
    if include_replies:
        try:
            replies = client.get_all_notes(forum=sub_id)
            for r in replies:
                if r.id != submission.id:
                    notes.append(r)
        except Exception:
            pass

    all_attachments = []
    for n in notes:
        all_attachments.extend(_extract_note_attachments(n))

    # Filter attachments
    filter_type = attachment_type.lower().strip()
    matching_attachments = []
    for att in all_attachments:
        fn = att["field_name"].lower()
        if filter_type == "all":
            matching_attachments.append(att)
        elif filter_type == "rebuttal":
            invs = [inv.lower() for inv in att.get("invitations", [])]
            if "rebuttal" in fn or any("rebuttal" in inv for inv in invs):
                matching_attachments.append(att)
        elif filter_type == fn:
            matching_attachments.append(att)

    title = ""
    if hasattr(submission, "content") and isinstance(submission.content, dict):
        title_val = submission.content.get("title")
        if isinstance(title_val, dict):
            title = str(title_val.get("value") or "No Title")
        else:
            title = str(title_val or "No Title")

    number = (
        submission.number
        if hasattr(submission, "number") and submission.number is not None
        else sub_id
    )

    if not matching_attachments:
        available = list({att["field_name"] for att in all_attachments})
        return {
            "status": "not_found",
            "message": (
                f"No attachments matching type '{attachment_type}' found for submission {sub_id}. "
                f"Available attachment fields: {available}"
            ),
            "submission_id": sub_id,
            "number": number,
            "title": title,
            "available_attachments": available,
            "downloaded": [],
            "failed": [],
        }

    # Resolve output directory
    if not output_dir:
        venue_id = ""
        if hasattr(submission, "content") and isinstance(submission.content, dict):
            venue_val = submission.content.get("venueid")
            if isinstance(venue_val, dict):
                venue_id = str(venue_val.get("value") or "")
            else:
                venue_id = str(venue_val or "")

        safe_venue = (
            re.sub(r"[^a-zA-Z0-9_\-]", "_", venue_id)
            if venue_id
            else "attachments"
        )
        output_dir = os.path.join("downloads", safe_venue, f"paper_{number}_attachments")

    os.makedirs(output_dir, exist_ok=True)

    clean_title = _sanitize_filename_component(title)
    downloaded = []
    failed = []

    for att in matching_attachments:
        fn = att["field_name"]
        ext = att["ext"]
        note_id = att["note_id"]

        # Filename construction
        if note_id == submission.id:
            filename = f"paper_{number}_{fn}_{clean_title}.{ext}"
        else:
            filename = f"paper_{number}_{fn}_{note_id[:8]}_{clean_title}.{ext}"

        file_path = os.path.join(output_dir, filename)

        try:
            data = _download_attachment_data(
                client, note_id=note_id, field_name=fn, value=att["value"]
            )
            with open(file_path, "wb") as f:
                f.write(data)

            downloaded.append(
                {
                    "note_id": note_id,
                    "field_name": fn,
                    "filename": filename,
                    "file_path": os.path.abspath(file_path),
                    "size_bytes": len(data),
                }
            )
        except Exception as e:
            failed.append(
                {
                    "note_id": note_id,
                    "field_name": fn,
                    "filename": filename,
                    "error": str(e),
                }
            )

    return {
        "status": "completed" if not failed else ("partial" if downloaded else "failed"),
        "message": f"Downloaded {len(downloaded)} attachment(s). Failed: {len(failed)}.",
        "submission_id": sub_id,
        "number": number,
        "title": title,
        "output_dir": os.path.abspath(output_dir),
        "downloaded": downloaded,
        "failed": failed,
    }


@retry_on_429()
def _get_edit_attachment(edit_id: str, field_name: str) -> bytes:
    """Download a file as it was in one note edit.

    `/attachment` and `/pdf` only serve the note's current file. Earlier
    versions are served per edit, which openreview-py does not wrap.
    """
    client = get_client()
    response = client.session.get(
        f"{client.baseurl}/notes/edits/attachment",
        params={"id": edit_id, "name": field_name},
        headers=client.headers,
    )
    if response.status_code != 200:
        try:
            error = response.json()
        except ValueError:
            error = {"message": response.text[:300]}
        error.setdefault("status", response.status_code)
        raise OpenReviewException(error)
    return response.content


def _file_revisions(client: Any, note_id: str) -> List[Dict[str, Any]]:
    """Edits of a note that set at least one file field, oldest first."""
    revisions: List[Dict[str, Any]] = []
    previous: Dict[str, str] = {}
    for edit in client.get_note_edits(note_id=note_id, sort="tcdate:asc"):
        files = {
            att["field_name"]: att["value"]
            for att in _extract_note_attachments(edit.note)
        }
        if not files:
            continue
        invitation = edit.invitation or ""
        revisions.append(
            {
                "edit_id": edit.id,
                "date": _ms_iso(edit.tcdate),
                "invitation": invitation.split("/-/")[-1],
                "signatures": edit.signatures,
                "files": files,
                "changed": [f for f, v in files.items() if previous.get(f) != v],
            }
        )
        previous.update(files)
    return revisions


@mcp.tool()
@retry_on_429()
def list_submission_revisions(submission_id_or_url: str) -> Dict[str, Any]:
    """
    List the file revisions of a submission, oldest first: when each PDF or
    attachment was uploaded, by whom, and under which invitation (e.g.
    'Submission', 'Revision', 'Camera_Ready_Revision').

    Args:
        submission_id_or_url: The OpenReview submission/forum ID or forum URL.

    Returns:
        Dict with `revisions`, each holding `edit_id`, `date`, `invitation`,
        `signatures`, `files` (field name to stored path) and `changed` (the
        fields whose file differs from the previous revision).
    """
    client = get_client()
    sub_id = _parse_submission_id(submission_id_or_url)
    return {"submission_id": sub_id, "revisions": _file_revisions(client, sub_id)}


@mcp.tool()
@retry_on_429()
def download_submission_revisions(
    submission_id_or_url: str,
    field_name: str = "pdf",
    edit_ids: Optional[List[str]] = None,
    output_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Download earlier and current versions of a submission's file, e.g. to
    compare a camera-ready PDF with the revision that was reviewed.
    download_submission_attachments only returns the current version.

    Args:
        submission_id_or_url: The OpenReview submission/forum ID or forum URL.
        field_name: File field to download: 'pdf' (default),
            'supplementary_material', etc.
        edit_ids: Revisions to download, as returned by
            list_submission_revisions. Defaults to every revision in which the
            file changed.
        output_dir: Target directory. Defaults to
            'downloads/<sanitized_venue>/paper_<number>_revisions'.
    """
    client = get_client()
    sub_id = _parse_submission_id(submission_id_or_url)
    submission = client.get_note(sub_id)
    revisions = [
        r for r in _file_revisions(client, sub_id) if field_name in r["files"]
    ]

    if edit_ids:
        unknown = set(edit_ids) - {r["edit_id"] for r in revisions}
        selected = [r for r in revisions if r["edit_id"] in edit_ids]
    else:
        unknown = set()
        selected = [r for r in revisions if field_name in r["changed"]]

    if unknown or not selected:
        return {
            "status": "not_found",
            "message": (
                f"No '{field_name}' revision found for {sorted(unknown) or sub_id}."
            ),
            "submission_id": sub_id,
            "available_edit_ids": [r["edit_id"] for r in revisions],
            "downloaded": [],
            "failed": [],
        }

    number = submission.number if submission.number is not None else sub_id
    if not output_dir:
        venue_id = str(_get_field(submission, "venueid"))
        safe_venue = re.sub(r"[^a-zA-Z0-9_\-]", "_", venue_id) or "attachments"
        output_dir = os.path.join("downloads", safe_venue, f"paper_{number}_revisions")
    os.makedirs(output_dir, exist_ok=True)

    downloaded = []
    failed = []
    for rev in selected:
        value = rev["files"][field_name]
        ext = value.rsplit(".", 1)[-1] if "." in value else "pdf"
        day = (rev["date"] or "")[:10]
        filename = _sanitize_filename_component(
            f"paper_{number}_{field_name}_{day}_{rev['invitation']}_{rev['edit_id']}",
            max_len=150,
        )
        file_path = os.path.join(output_dir, f"{filename}.{ext}")
        entry = {k: rev[k] for k in ("edit_id", "date", "invitation")}
        try:
            data = _get_edit_attachment(rev["edit_id"], field_name)
            with open(file_path, "wb") as f:
                f.write(data)
            downloaded.append(
                {
                    **entry,
                    "file_path": os.path.abspath(file_path),
                    "size_bytes": len(data),
                }
            )
        except Exception as e:
            failed.append({**entry, "error": str(e)})

    return {
        "status": "completed" if not failed else ("partial" if downloaded else "failed"),
        "message": f"Downloaded {len(downloaded)} revision(s). Failed: {len(failed)}.",
        "submission_id": sub_id,
        "number": number,
        "output_dir": os.path.abspath(output_dir),
        "downloaded": downloaded,
        "failed": failed,
    }


@mcp.tool()
@retry_on_429()
def download_batch_attachments(
    venue_id: str,
    role: str = "Reviewers",
    attachment_type: str = "rebuttal",
    output_dir: Optional[str] = None,
    delay: float = 1.0,
) -> Dict[str, Any]:
    """
    Batch download attached files (e.g., rebuttals or supplementary materials)
    for papers assigned to the user as an Area Chair or Reviewer.
    Includes proactive delays between downloads to prevent hitting OpenReview rate limits.

    Args:
        venue_id: The ID of the venue (e.g., 'thecvf.com/WACV/2027/Conference_Round_2').
        role: The role, either 'Reviewers' (default) or 'Area_Chairs' (also accepts 'Area_Chair', 'AC', 'Reviewer').
        attachment_type: Type of attachment to download ('rebuttal' default, 'supplementary_material', or 'all').
        output_dir: Directory where attachments will be saved. Defaults to 'downloads/<venue_id>/<role>_<attachment_type>s'.
        delay: Proactive delay in seconds between consecutive downloads (default: 1.0s).
    """
    client = get_client()

    # Normalize role
    normalized_role = role.lower().strip()
    if normalized_role in ["ac", "area_chair", "area_chairs"]:
        role_name = "Area_Chairs"
    elif normalized_role in ["reviewer", "reviewers"]:
        role_name = "Reviewers"
    else:
        role_name = role

    # Get assignments
    submissions = _get_assigned_submissions(client, venue_id, role_name)

    if not submissions:
        return {
            "status": "success",
            "message": f"No assignments found for role '{role_name}' in venue '{venue_id}'.",
            "downloaded": [],
            "failed": [],
        }

    # Resolve output directory
    safe_venue = re.sub(r"[^a-zA-Z0-9_\-]", "_", venue_id)
    clean_att = re.sub(r"[^a-zA-Z0-9_\-]", "_", attachment_type.lower())
    if not output_dir:
        output_dir = os.path.join(
            "downloads", safe_venue, f"{role_name.lower()}_{clean_att}s"
        )

    os.makedirs(output_dir, exist_ok=True)

    downloaded = []
    failed = []

    for i, s in enumerate(submissions):
        if i > 0 and delay > 0:
            time.sleep(delay)

        sub_res = download_submission_attachments(
            submission_id_or_url=s.id,
            attachment_type=attachment_type,
            output_dir=output_dir,
            include_replies=True,
        )

        for d in sub_res.get("downloaded", []):
            d["submission_id"] = s.id
            d["number"] = s.number
            downloaded.append(d)

        for f in sub_res.get("failed", []):
            f["submission_id"] = s.id
            f["number"] = s.number
            failed.append(f)

    return {
        "status": "completed",
        "message": f"Batch download completed. Successful attachments: {len(downloaded)}, Failed: {len(failed)}.",
        "output_dir": os.path.abspath(output_dir),
        "downloaded": downloaded,
        "failed": failed,
    }


@mcp.tool()
@retry_on_429()
def get_top_10_emergency_reviewers(venue_id: str, forum_id: str) -> Dict[str, List[str]]:
    """
    Find the top-10 reviewers with the highest affinity for a given paper that haven't reached their reviewing quota.
    Returns a mapping of {reviewer_profile_id: [recent_paper_titles_from_openreview]}.

    NOTE: the load check below reads per-reviewer Assignment edges, which come back
    empty for most reviewers, so it never excludes anyone, and availability and
    pending reviews are ignored. For assignment decisions on TMLR-style venues use
    `get_reviewer_candidates`, which matches the assignment browser.
    """
    client = get_client()

    # 1. Fetch Affinity Scores for this paper
    affinity_edges = client.get_edges(
        invitation=f"{venue_id}/Reviewers/-/Affinity_Score",
        head=forum_id,
        limit=1000
    )
    
    if not affinity_edges:
        return {}
        
    affinity_edges.sort(key=lambda e: getattr(e, 'weight', 0) or 0, reverse=True)
    affinity_edges = affinity_edges[:100]

    # 2. Fetch Reviewer Quotas
    max_papers_edges = client.get_all_edges(
        invitation=f"{venue_id}/Reviewers/-/Custom_Max_Papers"
    )
    quota_map = {e.tail: int(e.weight) for e in max_papers_edges if e.weight is not None}
    DEFAULT_QUOTA = 5
    
    # Reviewers with a conflict edge on this paper cannot be invited
    conflict_edges = client.get_all_edges(
        invitation=f"{venue_id}/Reviewers/-/Conflict",
        head=forum_id
    )
    conflicted = {e.tail for e in conflict_edges}

    top_10_reviewers = []
    candidate_ids = [e.tail for e in affinity_edges if e.tail not in conflicted]

    for candidate_id in candidate_ids:
        if len(top_10_reviewers) >= 10:
            break

        assignments = client.get_edges(
            invitation=f"{venue_id}/Reviewers/-/Assignment",
            tail=candidate_id
        )
        current_load = len(assignments)
        candidate_quota = quota_map.get(candidate_id, DEFAULT_QUOTA)
        
        if current_load < candidate_quota:
            top_10_reviewers.append(candidate_id)
            
    if not top_10_reviewers:
        return {}
        
    # 3. Fetch profiles and recent publications
    profiles = openreview.tools.get_profiles(client, ids_or_emails=top_10_reviewers, with_publications=True)
    
    result = {}
    for profile in profiles:
        profile_id = profile.id
        pubs = profile.content.get('publications', [])
        # Sort by creation date or publication date
        pubs.sort(key=lambda x: getattr(x, 'cdate', 0) or getattr(x, 'pdate', 0) or 0, reverse=True)
        recent_pubs = pubs[:20]
        
        # Check if they have recent papers (from 2025 onwards)
        has_recent = False
        YEAR_2025_MS = 1735689600000
        for p in recent_pubs:
            if (getattr(p, 'cdate', None) or 0) >= YEAR_2025_MS or (getattr(p, 'pdate', None) or 0) >= YEAR_2025_MS:
                has_recent = True
                break
                
        def get_title(note):
            content = getattr(note, 'content', {})
            if isinstance(content, dict):
                title_field = content.get('title')
                if isinstance(title_field, dict):
                    return title_field.get('value', 'Unknown Title')
                return title_field or 'Unknown Title'
            return 'Unknown Title'
                
        titles = [get_title(p) for p in recent_pubs]
        
        # Fallback to Google Scholar if no recent papers
        if not has_recent:
            import urllib.parse
            import requests
            import time
            import re
            
            names = profile.content.get('names', [])
            if names:
                preferred = next((n for n in names if n.get('preferred')), names[0])
                first = preferred.get('first', '')
                last = preferred.get('last', '')
                author_query = f"{first} {last}".strip()
                
                if author_query:
                    url = f'https://scholar.google.com/scholar?hl=en&q=author:"{urllib.parse.quote_plus(author_query)}"&as_ylo=2025'
                    headers = {
                        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
                    }
                    try:
                        time.sleep(5)  # Big delay to avoid rate limits as requested
                        r = requests.get(url, headers=headers, timeout=10)
                        if r.status_code == 200:
                            for match in re.finditer(r'<h3 class="gs_rt".*?>(?:<a.*?>)?(.*?)(?:</a>)?</h3>', r.text):
                                clean_title = re.sub(r'<[^>]+>', '', match.group(1))
                                if "User profiles for author" not in clean_title and "[PDF]" not in clean_title:
                                    titles.append(f"[Scholar Fallback] {clean_title}")
                    except Exception as e:
                        print(f"Scholar fallback failed for {author_query}: {e}")

        result[profile_id] = titles

    return result


def _edges_by_tail(client: Any, invitation: str, **kwargs: Any) -> Dict[str, Any]:
    """Map tail -> edge for an edge invitation; {} if it does not exist for this venue.

    Some invitations (e.g. ``Pending_Reviews``, ``Assignment_Availability``) only
    exist on journal-style venues such as TMLR, so a 404 is not an error here.
    """
    try:
        edges = client.get_all_edges(invitation=invitation, **kwargs)
    except OpenReviewException as e:
        err = e.args[0] if e.args else {}
        if isinstance(err, dict) and (
            err.get("status") == 404 or err.get("name") == "NotFoundError"
        ):
            return {}
        raise
    return {e.tail: e for e in edges}


def _profile_current_position(profile: Any) -> Dict[str, Optional[str]]:
    """Current (open-ended, else most recent) position and institution of a v2 profile."""
    history = [h for h in ((profile.content or {}).get("history") or []) if isinstance(h, dict)]
    current = [h for h in history if not h.get("end")]
    pool = current or sorted(history, key=lambda h: h.get("end") or 0, reverse=True)
    if not pool:
        return {"position": None, "institution": None}
    h = pool[0]
    inst = h.get("institution") or {}
    name = inst.get("name")
    domain = inst.get("domain")
    return {
        "position": h.get("position"),
        "institution": f"{name} ({domain})" if name and domain else (name or domain),
    }


def _note_title(note: Any) -> Optional[str]:
    content = getattr(note, "content", None)
    if isinstance(content, dict):
        title = content.get("title")
        if isinstance(title, dict):
            title = title.get("value")
        return title or None
    return None


DEFAULT_REVIEWER_MAX_PAPERS = 6  # TMLR `reviewers_max_papers`; used when no Custom_Max_Papers edge
_REVIEWER_LOAD_TTL_S = 300
_REVIEWER_LOAD_CACHE: Dict[str, Any] = {}


def _venue_reviewer_load(client: Any, venue_id: str) -> Dict[str, Any]:
    """Venue-wide reviewer load tables, i.e. the data the assignment browser loads.

    These are independent of the paper, and downloading them costs ~15 throttled
    API requests, so they are cached for a few minutes: scoring several papers in
    a row downloads them once.
    """
    hit = _REVIEWER_LOAD_CACHE.get(venue_id)
    if hit and time.time() - hit[0] < _REVIEWER_LOAD_TTL_S:
        return hit[1]

    reviewers_id = f"{venue_id}/Reviewers"
    # Current pool members. Affinity edges outlive membership (removed or archived
    # reviewers keep theirs), and the assignment browser lists only members.
    try:
        members: Optional[set] = set(client.get_group(reviewers_id).members or [])
    except OpenReviewException:
        members = None  # unknown: do not filter
    load = {
        "members": members,
        "unavailable": set(
            _edges_by_tail(
                client, f"{reviewers_id}/-/Assignment_Availability", label="Unavailable"
            )
        ),
        "pending": {
            t: int(e.weight or 0)
            for t, e in _edges_by_tail(client, f"{reviewers_id}/-/Pending_Reviews").items()
        },
        "custom_max": {
            t: int(e.weight)
            for t, e in _edges_by_tail(client, f"{reviewers_id}/-/Custom_Max_Papers").items()
            if e.weight is not None
        },
        # Per-reviewer Assignment edges are not readable for most reviewers; the
        # grouped count is what the browser shows as "Assignments".
        "assignments": {
            g["id"]["tail"]: g["count"]
            for g in client.get_grouped_edges(
                invitation=f"{reviewers_id}/-/Assignment",
                groupby="tail",
                select="count",
                domain=venue_id,
            )
        },
    }
    _REVIEWER_LOAD_CACHE[venue_id] = (time.time(), load)
    return load


@mcp.tool()
@retry_on_429()
def get_reviewer_candidates(
    venue_id: str,
    forum_id: str,
    limit: int = 10,
    max_pending_reviews: Optional[int] = 0,
    include_unavailable: bool = False,
    include_at_quota: bool = False,
    recent_papers: int = 5,
) -> List[Dict[str, Any]]:
    """
    Reviewer candidates for one paper, in the same order and with the same
    numbers as the Action Editor / Area Chair "Assignments for <paper>" browser.

    Candidates are sorted by affinity score (descending). Like the browser's
    "Show reviewers available for assignment" box, reviewers are skipped when they
    have a conflict on this paper, are marked Unavailable, have more than
    `max_pending_reviews` pending reviews (default 0; None disables), or are at
    quota (assignments >= custom max papers). Use `include_unavailable` /
    `include_at_quota` to keep those. Pending-review and availability data exist
    only on journal venues such as TMLR; elsewhere those filters are no-ops.

    Each entry: `rank`, `id`, `name`, `position`, `institution`,
    `affinity_score`, `assignments` (the browser's "Assignments"),
    `custom_max_papers` (browser's "Custom Max Papers"; venue default if unset),
    `at_quota`, `pending_reviews`, `availability`, and `recent_papers` (up to
    `recent_papers` distinct titles, newest first; 0 skips the publication lookup).

    Venue-wide load tables are cached for 5 minutes (rate-limit friendly), so
    counts can lag a just-made assignment by up to that long. Unlike
    `get_top_10_emergency_reviewers`, this returns affinity scores and counts and
    applies the availability, pending-review and quota filters.
    """
    client = get_client()
    reviewers_id = f"{venue_id}/Reviewers"

    affinity_edges = client.get_all_edges(
        invitation=f"{reviewers_id}/-/Affinity_Score", head=forum_id
    )
    if not affinity_edges:
        return []
    affinity_edges.sort(key=lambda e: getattr(e, "weight", None) or 0, reverse=True)

    conflicted = {
        e.tail
        for e in client.get_all_edges(
            invitation=f"{reviewers_id}/-/Conflict", head=forum_id
        )
    }
    load = _venue_reviewer_load(client, venue_id)

    selected: List[Dict[str, Any]] = []
    for edge in affinity_edges:
        if len(selected) >= limit:
            break
        rid = edge.tail
        if rid in conflicted:
            continue
        if load["members"] is not None and rid not in load["members"]:
            continue
        is_unavailable = rid in load["unavailable"]
        if is_unavailable and not include_unavailable:
            continue
        n_pending = load["pending"].get(rid, 0)
        if max_pending_reviews is not None and n_pending > max_pending_reviews:
            continue
        n_assigned = load["assignments"].get(rid, 0)
        quota = load["custom_max"].get(rid, DEFAULT_REVIEWER_MAX_PAPERS)
        at_quota = n_assigned >= quota
        if at_quota and not include_at_quota:
            continue
        selected.append(
            {
                "rank": len(selected) + 1,
                "id": rid,
                "affinity_score": edge.weight,
                "assignments": n_assigned,
                "custom_max_papers": quota,
                "at_quota": at_quota,
                "pending_reviews": n_pending,
                "availability": "Unavailable" if is_unavailable else "Available",
            }
        )

    if not selected:
        return []

    profiles = {
        p.id: p
        for p in openreview.tools.get_profiles(
            client,
            ids_or_emails=[c["id"] for c in selected],
            with_publications=recent_papers > 0,
        )
    }
    for c in selected:
        p = profiles.get(c["id"])
        c["name"] = _profile_preferred_name(p) if p else None
        c.update(_profile_current_position(p) if p else {"position": None, "institution": None})
        if recent_papers > 0:
            pubs = list((p.content or {}).get("publications", [])) if p else []
            pubs.sort(
                key=lambda n: getattr(n, "cdate", 0) or getattr(n, "pdate", 0) or 0,
                reverse=True,
            )
            titles: List[str] = []
            seen = set()
            for n in pubs:
                t = _note_title(n)
                if t and t.lower() not in seen:
                    seen.add(t.lower())
                    titles.append(t)
                if len(titles) >= recent_papers:
                    break
            c["recent_papers"] = titles
    return selected


@mcp.tool()
@retry_on_429()
def assign_reviewer(
    venue_id: str,
    forum_id: str,
    reviewer_id: str,
    dry_run: bool = True,
    allow_at_quota: bool = False,
) -> Dict[str, Any]:
    """
    Assign a reviewer who is already in the venue's reviewer pool to a paper, on
    Action Editor venues such as TMLR. This is the "Assign" button of the
    assignment browser: it posts a `<venue>/Reviewers/-/Assignment` edge signed
    with your Action Editor group for the paper. The reviewer is notified by the
    venue. For people OUTSIDE the pool (external recruits) use `invite_reviewer`.

    ALWAYS run with `dry_run=True` (the default) first. The dry run performs every
    check and returns the exact edge that would be posted; nothing is written.

    Refuses (status "refused", with `reasons`) when: you are not the paper's
    Action Editor, the reviewer is not in the pool, is already assigned, has a
    conflict on this paper, is marked Unavailable, has pending reviews, or is at
    quota (assignments >= custom max papers; override with `allow_at_quota=True`).
    The venue re-checks conflicts, availability and pending reviews server-side.

    Returns `{"status": "dry_run" | "assigned" | "refused", "reasons", "checks", "edge"}`.
    """
    client = get_client()
    reviewers_id = f"{venue_id}/Reviewers"
    assignment_inv = f"{reviewers_id}/-/Assignment"
    reasons: List[str] = []

    note = client.get_note(forum_id)
    number = note.number

    # TMLR rejects assignments until the Action Editor approves the paper for review
    # (Review_Approval); until then the paper sits at <venue>/Assigned_AE.
    venueid = ((getattr(note, "content", None) or {}).get("venueid") or {}).get("value")
    if venueid == f"{venue_id}/Assigned_AE":
        reasons.append(
            "paper is still at 'Assigned AE': submit your Review Approval "
            "('Appropriate for Review') before assigning reviewers"
        )

    ae_groups = client.get_groups(
        prefix=f"{venue_id}/Paper{number}/Action_Editor_", signatory=client.profile.id
    )
    signature = ae_groups[0].id if ae_groups else None
    if not signature:
        reasons.append(
            f"no Action Editor signature group for you on Paper{number}: "
            "you are not this paper's Action Editor"
        )

    load = _venue_reviewer_load(client, venue_id)
    in_pool = load["members"] is None or reviewer_id in load["members"]
    if not in_pool:
        reasons.append(
            f"{reviewer_id} is not in {reviewers_id}; use invite_reviewer for outside reviewers"
        )
    if client.get_edges(invitation=assignment_inv, head=forum_id, tail=reviewer_id):
        reasons.append("already assigned to this paper")
    if client.get_edges(invitation=f"{reviewers_id}/-/Conflict", head=forum_id, tail=reviewer_id):
        reasons.append("conflict of interest with this paper")

    unavailable = reviewer_id in load["unavailable"]
    n_pending = load["pending"].get(reviewer_id, 0)
    n_assigned = load["assignments"].get(reviewer_id, 0)
    quota = load["custom_max"].get(reviewer_id, DEFAULT_REVIEWER_MAX_PAPERS)
    at_quota = n_assigned >= quota
    if unavailable:
        reasons.append("reviewer is marked Unavailable")
    if n_pending > 0:
        reasons.append(f"reviewer has {n_pending} pending review(s)")
    if at_quota and not allow_at_quota:
        reasons.append(
            f"reviewer is at quota ({n_assigned}/{quota}); pass allow_at_quota=True to override"
        )

    edge_fields = {
        "invitation": assignment_inv,
        "head": forum_id,
        "tail": reviewer_id,
        "weight": 1,
        "signatures": [signature] if signature else [],
    }
    result: Dict[str, Any] = {
        "status": "refused" if reasons else "dry_run",
        "paper_number": number,
        "reviewer": reviewer_id,
        "reasons": reasons,
        "checks": {
            "in_pool": in_pool,
            "assignments": n_assigned,
            "custom_max_papers": quota,
            "pending_reviews": n_pending,
            "availability": "Unavailable" if unavailable else "Available",
        },
        "edge": edge_fields,
    }
    if reasons or dry_run:
        return result

    client.post_edge(Edge(**edge_fields))
    # keep the cached load table honest without re-downloading it
    load["assignments"][reviewer_id] = n_assigned + 1
    result["status"] = "assigned"
    return result


@mcp.tool()
@retry_on_429()
def unassign_reviewer(
    venue_id: str,
    forum_id: str,
    reviewer_id: str,
    dry_run: bool = True,
) -> Dict[str, Any]:
    """
    Remove a reviewer's assignment from a paper on Action Editor venues such as
    TMLR (undo of `assign_reviewer`): re-posts the `<venue>/Reviewers/-/Assignment`
    edge with a deletion date, signed with your Action Editor group.

    ALWAYS run with `dry_run=True` (the default) first; nothing is written then.
    Best done soon after assigning, before the reviewer has acted on it.

    Refuses (status "refused", with `reasons`) when: you are not the paper's
    Action Editor, the reviewer is not currently assigned to the paper, or the
    reviewer has already posted a review (the venue forbids removing those).

    Returns `{"status": "dry_run" | "unassigned" | "refused", "reasons", "edge"}`.
    """
    client = get_client()
    reviewers_id = f"{venue_id}/Reviewers"
    assignment_inv = f"{reviewers_id}/-/Assignment"
    reasons: List[str] = []

    note = client.get_note(forum_id)
    number = note.number

    ae_groups = client.get_groups(
        prefix=f"{venue_id}/Paper{number}/Action_Editor_", signatory=client.profile.id
    )
    signature = ae_groups[0].id if ae_groups else None
    if not signature:
        reasons.append(
            f"no Action Editor signature group for you on Paper{number}: "
            "you are not this paper's Action Editor"
        )

    edges = client.get_edges(invitation=assignment_inv, head=forum_id, tail=reviewer_id)
    if not edges:
        reasons.append("reviewer is not currently assigned to this paper")

    # The venue refuses to remove an assignment whose reviewer already posted a review.
    reviews = client.get_notes(invitation=f"{venue_id}/Paper{number}/-/Review") if edges else []
    if reviews:
        anon = client.get_groups(
            prefix=f"{venue_id}/Paper{number}/Reviewer_", signatory=reviewer_id
        )
        if anon and any(r.signatures and r.signatures[0] == anon[0].id for r in reviews):
            reasons.append("reviewer has already posted a review; the venue forbids removing it")

    result: Dict[str, Any] = {
        "status": "refused" if reasons else "dry_run",
        "paper_number": number,
        "reviewer": reviewer_id,
        "reasons": reasons,
        "edge": {
            "invitation": assignment_inv,
            "head": forum_id,
            "tail": reviewer_id,
            "action": "delete (set ddate)",
            "signatures": [signature] if signature else [],
        },
    }
    if reasons or dry_run:
        return result

    edge = edges[0]
    edge.ddate = int(time.time() * 1000)
    edge.signatures = [signature]
    client.post_edge(edge)
    load = _REVIEWER_LOAD_CACHE.get(venue_id)
    if load:  # keep the cached counts honest without re-downloading
        counts = load[1]["assignments"]
        counts[reviewer_id] = max(0, counts.get(reviewer_id, 1) - 1)
    result["status"] = "unassigned"
    return result


@mcp.tool()
@retry_on_429()
def submit_review_approval(
    venue_id: str,
    forum_id: str,
    decision: str = "Appropriate for Review",
    comment: str = "",
    dry_run: bool = True,
    replace_existing: bool = False,
) -> Dict[str, Any]:
    """
    Submit the Action Editor's Review Approval for a paper on TMLR-style venues:
    decide whether it is "Appropriate for Review" or should be "Desk Reject"ed.
    Until this is submitted the paper stays at `<venue>/Assigned_AE` and reviewers
    cannot be assigned (`assign_reviewer` refuses).

    This is an editorial decision made in your name, and it is not reversible
    (the form accepts one reply). "Appropriate for Review" releases the approval
    to the authors and notifies them, moves the paper to Under Review and opens
    the review invitations. "Desk Reject" requires a `comment` for the authors
    and opens a desk-rejection approval task for the Editors in Chief.

    ALWAYS run with `dry_run=True` (the default) first; it checks everything and
    returns the exact note that would be posted, writing nothing. Only post for
    real after the user has explicitly chosen the decision for that paper.

    Refuses (status "refused", with `reasons`) when: the paper is not at
    `<venue>/Assigned_AE`, you have no Action Editor group on it, the
    invitation is missing or expired, an approval already exists (unless
    `replace_existing=True`), `decision` is not allowed, or a Desk Reject has no
    comment.

    `replace_existing=True` edits your existing approval note instead of
    refusing, e.g. to turn a Desk Reject into "Appropriate for Review" after the
    Editors in Chief resolved the problem (the paper must still be at
    `Assigned_AE`). An earlier comment is deleted unless you pass a new one, so
    a stale desk-reject text is never released to the authors with the approval.

    Returns `{"status": "dry_run" | "submitted" | "refused", "reasons", "decision", "effects", "note"}`.
    """
    client = get_client()
    reasons: List[str] = []

    note = client.get_note(forum_id)
    number = note.number
    content = getattr(note, "content", None) or {}
    title = (content.get("title") or {}).get("value")
    venueid = (content.get("venueid") or {}).get("value")
    inv_id = f"{venue_id}/Paper{number}/-/Review_Approval"

    if venueid != f"{venue_id}/Assigned_AE":
        reasons.append(
            f"paper is at '{venueid}', not '{venue_id}/Assigned_AE': there is nothing to approve"
        )

    try:
        inv = client.get_invitation(inv_id)
    except OpenReviewException as e:
        err = e.args[0] if e.args else {}
        if isinstance(err, dict) and (err.get("status") == 404 or err.get("name") == "NotFoundError"):
            inv = None
        else:
            raise
    allowed = ["Appropriate for Review", "Desk Reject"]
    if inv is None:
        reasons.append(f"invitation {inv_id} does not exist")
    else:
        try:
            allowed = inv.edit["note"]["content"]["under_review"]["value"]["param"]["enum"]
        except (KeyError, TypeError):
            pass
        expdate = getattr(inv, "expdate", None)
        if expdate and expdate < int(time.time() * 1000):
            reasons.append(f"invitation {inv_id} has expired")
    if decision not in allowed:
        reasons.append(f"decision must be one of {allowed}, got {decision!r}")
    if decision == "Desk Reject" and not comment.strip():
        reasons.append("a Desk Reject needs a comment explaining the decision to the authors")

    existing = client.get_notes(invitation=inv_id) if inv is not None else []
    previous = existing[0] if existing else None
    prev_content = (getattr(previous, "content", None) or {}) if previous else {}
    prev_decision = (prev_content.get("under_review") or {}).get("value")
    prev_comment = (prev_content.get("comment") or {}).get("value")
    if previous and not replace_existing:
        reasons.append(
            "a Review Approval already exists for this paper (the form accepts one reply); "
            "pass replace_existing=True to edit it"
        )
    if previous and replace_existing and prev_decision == decision and (prev_comment or "") == comment.strip():
        reasons.append("the existing Review Approval already has this decision and comment")

    ae_groups = client.get_groups(
        prefix=f"{venue_id}/Paper{number}/Action_Editor_", signatory=client.profile.id
    )
    signature = ae_groups[0].id if ae_groups else None
    if not signature:
        reasons.append(
            f"no Action Editor signature group for you on Paper{number}: "
            "you are not this paper's Action Editor"
        )

    if decision == "Desk Reject":
        effects = [
            "opens a desk-rejection approval task for the Editors in Chief (due in 3 days)",
            "the paper does not go under review unless that approval is declined",
        ]
    else:
        effects = [
            "releases this approval to the authors and notifies them",
            "moves the paper to Under Review and opens the review/comment invitations",
            "expires the Review_Approval form (one reply only), so it cannot be redone",
        ]

    note_content: Dict[str, Any] = {"under_review": {"value": decision}}
    if comment.strip():
        note_content["comment"] = {"value": comment}
    elif previous and prev_comment:
        note_content["comment"] = {"delete": True}  # never release a stale comment
    if previous and replace_existing:
        effects.insert(
            0,
            f"EDITS your existing approval note {previous.id} (currently '{prev_decision}')"
            + ("; its comment is deleted" if note_content.get("comment") == {"delete": True} else ""),
        )
    result: Dict[str, Any] = {
        "status": "refused" if reasons else "dry_run",
        "paper_number": number,
        "title": title,
        "decision": decision,
        "reasons": reasons,
        "effects": effects,
        "note": {
            "invitation": inv_id,
            "signatures": [signature] if signature else [],
            "content": note_content,
            **({"id": previous.id} if previous and replace_existing else {}),
        },
    }
    if reasons or dry_run:
        return result

    note_kwargs: Dict[str, Any] = {"content": note_content}
    if previous and replace_existing:
        note_kwargs["id"] = previous.id
        result["note"]["id"] = previous.id
    client.post_note_edit(
        invitation=inv_id, signatures=[signature], note=Note(**note_kwargs)
    )
    result["status"] = "submitted"
    return result


@mcp.tool()
@retry_on_429()
def invite_reviewer(venue_id: str, forum_id: str, reviewer_id: str) -> str:
    """
    Invite a specific reviewer to review a given paper using the Invite_Assignment edge.

    NOTE: on Action Editor venues (TMLR) this edge is for recruiting people OUTSIDE the
    reviewer pool, and the signature/readers below follow Area Chair naming. For a
    reviewer who is already in the pool, use `assign_reviewer` instead.
    """
    client = get_client()

    try:
        sub = client.get_note(forum_id)
        number = sub.number
        # Discover the correct Area Chair signature for this paper
        sig, parent = _get_submission_contact_info(client, venue_id, number)
    except Exception:
        # Fallback if note fetching fails
        sig = venue_id

    # OpenReview requires the paper-level AC/SAC groups (not the anonymous AC id)
    # in readers/writers; the anonymous id is only used as the signature.
    try:
        paper_prefix = f"{venue_id}/Submission{number}"
        paper_groups = [f"{paper_prefix}/Senior_Area_Chairs", f"{paper_prefix}/Area_Chairs"]
    except NameError:
        paper_groups = [sig]

    invite_edge = Edge(
        invitation=f"{venue_id}/Reviewers/-/Invite_Assignment",
        head=forum_id,
        tail=reviewer_id,
        label="Invitation Sent",
        weight=0,
        signatures=[sig],
        readers=[venue_id, *paper_groups, reviewer_id],
        writers=[venue_id, *paper_groups]
    )
    
    client.post_edge(invite_edge)
    return f"Successfully sent invitation to {reviewer_id} for forum {forum_id}."


def _resolve_submission(client: Any, venue_id: str, submission_id_or_number: Any) -> Any:
    """Helper to resolve a submission note from paper number, note ID, or OpenReview URL."""
    if hasattr(submission_id_or_number, "id") and hasattr(submission_id_or_number, "number"):
        return submission_id_or_number

    target_str = str(submission_id_or_number).strip()
    if not target_str:
        raise ValueError("submission_id_or_number cannot be empty.")

    # 1. If numeric, check assigned submissions first
    if target_str.isdigit():
        target_num = int(target_str)
        try:
            assigned = _get_assigned_submissions(client, venue_id, "Area_Chairs")
            for s in assigned:
                if s.number == target_num:
                    return s
        except Exception:
            pass

        # Fallback query
        try:
            notes = client.get_notes(content={"venueid": venue_id}, number=target_num)
            if notes:
                return notes[0]
        except Exception:
            pass

        try:
            notes = client.get_notes(invitation=f"{venue_id}/-/Submission", number=target_num)
            if notes:
                return notes[0]
        except Exception:
            pass
        raise ValueError(f"Could not find submission number {target_num} in venue '{venue_id}'.")

    # 2. If it's a URL or note ID
    target_id = _parse_submission_id(target_str)
    try:
        note = client.get_note(target_id)
        if note:
            return note
    except Exception:
        pass

    try:
        assigned = _get_assigned_submissions(client, venue_id, "Area_Chairs")
        for s in assigned:
            if s.id == target_id or s.id == target_str:
                return s
    except Exception:
        pass

    raise ValueError(f"Could not find submission '{submission_id_or_number}' in venue '{venue_id}'.")


@mcp.tool()
@retry_on_429()
def get_initial_check_status(
    venue_id: str, submission_id_or_number: Optional[Any] = None
) -> Dict[str, Any]:
    """
    Get the initial check status and form options for AC-assigned submissions.

    Area Chairs at conferences like ICLR are required to complete an 'Initial Check'
    for each assigned paper (e.g. checking formatting, anonymity, scope, and flagging
    for potential desk-rejection).

    Args:
        venue_id: The venue ID (e.g. 'ICLR.cc/2027/Conference').
        submission_id_or_number: Optional paper number (e.g. 5963 or '5963'), note ID, or URL.
                                  If omitted, checks all submissions assigned to the current AC.

    Returns:
        Dict containing venue info, counts, deadline/due date, allowed flags schema,
        and per-submission status details.
    """
    client = get_client()
    assigned = _get_assigned_submissions(client, venue_id, "Area_Chairs")

    if submission_id_or_number is not None:
        target_str = str(submission_id_or_number).strip()
        filtered = []
        if target_str.isdigit():
            filtered = [s for s in assigned if s.number == int(target_str)]
        else:
            tid = _parse_submission_id(target_str)
            filtered = [s for s in assigned if s.id == tid or s.id == target_str]

        if not filtered:
            sub = _resolve_submission(client, venue_id, submission_id_or_number)
            assigned = [sub]
        else:
            assigned = filtered

    if not assigned:
        return {
            "venue_id": venue_id,
            "total_submissions": 0,
            "submitted_count": 0,
            "pending_count": 0,
            "due_date": None,
            "allowed_flags": [],
            "submissions": [],
        }

    # Discover invitation and allowed options from the first submission
    first_sub = assigned[0]
    inv_id = f"{venue_id}/Submission{first_sub.number}/-/Initial_Check"
    due_date_str = None
    allowed_flags = []
    try:
        inv = client.get_invitation(inv_id)
        duedate = getattr(inv, "duedate", None)
        if duedate:
            try:
                dt = datetime.datetime.fromtimestamp(duedate / 1000, tz=datetime.timezone.utc)
                due_date_str = dt.isoformat()
            except Exception:
                due_date_str = str(duedate)

        items = (
            inv.edit.get("note", {})
            .get("content", {})
            .get("flag_for_desk_rejection", {})
            .get("value", {})
            .get("param", {})
            .get("items", [])
        )
        allowed_flags = [
            {"value": item["value"], "description": item.get("description", "")}
            for item in items
            if "value" in item
        ]
    except Exception:
        pass

    if not allowed_flags:
        allowed_flags = [
            {"value": "no_issue", "description": "No desk-rejection issue."},
            {"value": "out_of_scope", "description": "Yes. The paper is out of scope for ICLR."},
            {"value": "improperly_formatted", "description": "Yes. The paper is improperly formatted (uses the wrong template, exceeds the 9-page limit, or is missing the required AI use statement)."},
            {"value": "not_anonymous", "description": "Yes. The paper is not anonymous (it includes information about the authors' identity or institution)."},
            {"value": "incomprehensible_main_claims", "description": "Yes. The paper's main claims are incomprehensible."},
            {"value": "clearly_below_bar", "description": "Yes. Even assuming all the paper's main claims are true, it is clearly below the bar for ICLR (e.g. multiple reviewers are likely to give it a clear rejection)."},
            {"value": "other", "description": "Yes. Other (Please explain)."},
        ]

    results = []
    submitted_count = 0
    pending_count = 0

    for s in assigned:
        sub_inv_id = f"{venue_id}/Submission{s.number}/-/Initial_Check"
        notes = []
        try:
            notes = client.get_notes(invitation=sub_inv_id)
        except Exception:
            pass

        title = _get_field(s, "title", "No Title")
        if notes:
            note = notes[0]
            submitted_count += 1
            submitted_at_str = None
            cdate = getattr(note, "cdate", None) or getattr(note, "tcdate", None)
            if cdate:
                try:
                    dt = datetime.datetime.fromtimestamp(cdate / 1000, tz=datetime.timezone.utc)
                    submitted_at_str = dt.isoformat()
                except Exception:
                    submitted_at_str = str(cdate)

            results.append({
                "paper_number": s.number,
                "submission_id": s.id,
                "title": title,
                "status": "submitted",
                "flag_for_desk_rejection": _get_field(note, "flag_for_desk_rejection", []),
                "additional_details": _get_field(note, "additional_details", ""),
                "submitted_at": submitted_at_str,
                "note_id": note.id,
            })
        else:
            pending_count += 1
            results.append({
                "paper_number": s.number,
                "submission_id": s.id,
                "title": title,
                "status": "pending",
                "flag_for_desk_rejection": None,
                "additional_details": None,
                "submitted_at": None,
                "note_id": None,
            })

    return {
        "venue_id": venue_id,
        "total_submissions": len(assigned),
        "submitted_count": submitted_count,
        "pending_count": pending_count,
        "due_date": due_date_str,
        "allowed_flags": allowed_flags,
        "submissions": results,
    }


@mcp.tool()
@retry_on_429()
def submit_initial_check(
    venue_id: str,
    submission_id_or_number: Any,
    flag_for_desk_rejection: List[str],
    additional_details: str = "",
    dry_run: bool = False,
) -> Dict[str, Any]:
    """
    Fill and submit the Initial Check form for an AC-assigned paper.

    Args:
        venue_id: Venue ID (e.g. 'ICLR.cc/2027/Conference').
        submission_id_or_number: Paper number (e.g. 5963), note ID, or OpenReview URL.
        flag_for_desk_rejection: List of check flags. Allowed values:
            - 'no_issue': No desk-rejection issue.
            - 'out_of_scope': Yes. The paper is out of scope for ICLR.
            - 'improperly_formatted': Yes. The paper is improperly formatted.
            - 'not_anonymous': Yes. The paper is not anonymous.
            - 'incomprehensible_main_claims': Yes. The paper's main claims are incomprehensible.
            - 'clearly_below_bar': Yes. Even assuming claims are true, clearly below the bar.
            - 'other': Yes. Other (Please explain in additional_details).
        additional_details: Optional commentary explaining the recommendation. Required if 'other' is selected.
        dry_run: If True, previews the submission payload without posting to OpenReview. Defaults to False.

    Returns:
        Dict with status, action ('created' or 'updated'), submission details, and note ID.
    """
    client = get_client()

    # Validate flag_for_desk_rejection early
    if not isinstance(flag_for_desk_rejection, list) or not flag_for_desk_rejection:
        raise ValueError("`flag_for_desk_rejection` must be a non-empty list of flag strings.")

    if "no_issue" in flag_for_desk_rejection and len(flag_for_desk_rejection) > 1:
        raise ValueError("`no_issue` cannot be combined with other desk rejection flags.")

    target_sub = _resolve_submission(client, venue_id, submission_id_or_number)
    sub_num = target_sub.number
    sub_id = target_sub.id
    inv_id = f"{venue_id}/Submission{sub_num}/-/Initial_Check"

    # Fetch invitation to validate allowed values
    invitation = client.get_invitation(inv_id)

    items = (
        invitation.edit.get("note", {})
        .get("content", {})
        .get("flag_for_desk_rejection", {})
        .get("value", {})
        .get("param", {})
        .get("items", [])
    )
    allowed_flags = [item["value"] for item in items if "value" in item]
    if not allowed_flags:
        allowed_flags = [
            "no_issue",
            "out_of_scope",
            "improperly_formatted",
            "not_anonymous",
            "incomprehensible_main_claims",
            "clearly_below_bar",
            "other",
        ]

    for f in flag_for_desk_rejection:
        if f not in allowed_flags:
            raise ValueError(f"Invalid flag '{f}'. Allowed flags are: {allowed_flags}")

    if "other" in flag_for_desk_rejection and not (additional_details and additional_details.strip()):
        raise ValueError("When selecting 'other', `additional_details` must be provided explaining the reason.")

    # Discover AC signature
    sig, _ = _get_submission_contact_info(client, venue_id, sub_num)
    if sig == client.profile.id or "Area_Chair" not in sig:
        groups = client.get_groups(
            member=client.profile.id,
            prefix=f"{venue_id}/Submission{sub_num}/Area_Chair"
        )
        for g in groups:
            if re.search(r"Area_Chair.*", g.id) and not g.id.endswith("/Area_Chairs"):
                sig = g.id
                break

    # Existing note check
    existing_notes = client.get_notes(invitation=inv_id)
    existing_note_id = existing_notes[0].id if existing_notes else None

    note_content = {
        "flag_for_desk_rejection": {"value": flag_for_desk_rejection}
    }
    if additional_details or existing_note_id:
        note_content["additional_details"] = {
            "value": additional_details.strip() if additional_details else ""
        }

    note_kwargs = {
        "forum": target_sub.forum or sub_id,
        "replyto": sub_id,
        "signatures": [sig],
        "readers": invitation.edit.get("note", {}).get("readers") or [
            f"{venue_id}/Program_Chairs",
            f"{venue_id}/Submission{sub_num}/Senior_Area_Chairs",
            f"{venue_id}/Submission{sub_num}/Area_Chairs",
        ],
        "writers": [venue_id, sig],
        "content": note_content,
    }
    if existing_note_id:
        note_kwargs["id"] = existing_note_id

    title = _get_field(target_sub, "title", "No Title")

    if dry_run:
        return {
            "status": "preview",
            "paper_number": sub_num,
            "submission_id": sub_id,
            "title": title,
            "invitation": inv_id,
            "signature": sig,
            "flag_for_desk_rejection": flag_for_desk_rejection,
            "additional_details": additional_details,
            "is_update": bool(existing_note_id),
            "existing_note_id": existing_note_id,
            "message": "Dry run successful. The initial check form was validated but NOT submitted.",
        }

    note_obj = Note(**note_kwargs)
    edit_response = client.post_note_edit(
        invitation=inv_id,
        signatures=[sig],
        note=note_obj,
    )
    note_res = edit_response.get("note", {})
    return {
        "status": "success",
        "action": "updated" if existing_note_id else "created",
        "paper_number": sub_num,
        "submission_id": sub_id,
        "title": title,
        "note_id": note_res.get("id") or edit_response.get("id"),
        "invitation": inv_id,
        "flag_for_desk_rejection": flag_for_desk_rejection,
        "additional_details": additional_details,
    }


@mcp.tool()
@retry_on_429()
def batch_submit_initial_checks(
    venue_id: str,
    checks: List[Dict[str, Any]],
    dry_run: bool = False,
) -> Dict[str, Any]:
    """
    Submit initial checks for multiple assigned papers in batch.

    Each item in `checks` must contain:
        - 'submission_id_or_number': paper number (int or str) or submission ID
        - 'flag_for_desk_rejection': list of flags, e.g. ['no_issue']
        - 'additional_details' (optional): text explaining the recommendation

    Args:
        venue_id: Venue ID (e.g. 'ICLR.cc/2027/Conference').
        checks: List of check dicts to submit.
        dry_run: If True, validates and previews all checks without submitting. Defaults to False.
    """
    results = []
    errors = []

    for i, item in enumerate(checks):
        sub_ref = item.get("submission_id_or_number")
        flags = item.get("flag_for_desk_rejection", [])
        details = item.get("additional_details", "")

        try:
            res = submit_initial_check(
                venue_id=venue_id,
                submission_id_or_number=sub_ref,
                flag_for_desk_rejection=flags,
                additional_details=details,
                dry_run=dry_run,
            )
            results.append(res)
        except Exception as e:
            errors.append({
                "submission_id_or_number": sub_ref,
                "error": str(e),
            })

        # Pace requests to be extra cautious with rate limits
        if not dry_run and i < len(checks) - 1:
            time.sleep(1.0)

    return {
        "status": "success" if not errors else ("partial_success" if results else "error"),
        "total": len(checks),
        "succeeded_count": len(results),
        "failed_count": len(errors),
        "dry_run": dry_run,
        "results": results,
        "errors": errors,
    }


def _format_template(text: Optional[str], **kwargs) -> Optional[str]:
    """Format placeholders like {number}, {title} without failing on LaTeX or other braces."""
    if not text:
        return text
    result = text
    for k, v in kwargs.items():
        result = result.replace(f"{{{k}}}", str(v))
    return result


def _discover_ac_signature(client: Any, venue_id: str, submission_number: int) -> str:
    """Discover the paper-specific anonymized AC/AE signature for a submission."""
    for role_name in ["Area_Chair", "Action_Editor"]:
        sig, _ = _get_submission_contact_info(
            client, venue_id, submission_number, role=role_name
        )
        if sig != client.profile.id and (role_name in sig):
            return sig

    prefixes = [
        f"{venue_id}/Submission{submission_number}/Area_Chair",
        f"{venue_id}/Submission{submission_number}/Action_Editor",
        f"{venue_id}/Paper{submission_number}/Area_Chair",
        f"{venue_id}/Paper{submission_number}/Action_Editor",
    ]
    for pfx in prefixes:
        try:
            groups = client.get_groups(
                member=client.profile.id,
                prefix=pfx,
            )
            for g in groups:
                if re.search(r"(Area_Chair|Action_Editor).*", g.id) and not (
                    g.id.endswith("/Area_Chairs") or g.id.endswith("/Action_Editors")
                ):
                    return g.id
        except Exception:
            pass

    # Action Editors (e.g. TMLR) sign as {venue}/Paper<N>/Action_Editor_xxxx; the
    # groups they can sign with are found as signatory, not always as member.
    try:
        groups = client.get_groups(
            prefix=f"{venue_id}/Paper{submission_number}/Action_Editor_",
            signatory=client.profile.id,
        )
        if groups:
            return groups[0].id
    except Exception:
        pass
    return sig


def _get_comment_invitation(client: Any, venue_id: str, submission_number: int) -> Any:
    """Find the comment/official comment invitation for a submission."""
    candidates = [
        f"{venue_id}/Submission{submission_number}/-/Official_Comment",
        f"{venue_id}/Submission{submission_number}/-/Comment",
        # Journal-style venues (e.g. TMLR) name per-paper groups Paper<N>
        f"{venue_id}/Paper{submission_number}/-/Official_Comment",
        f"{venue_id}/Paper{submission_number}/-/Comment",
    ]
    for inv_id in candidates:
        try:
            inv = client.get_invitation(inv_id)
            if inv:
                return inv
        except Exception:
            continue

    # Fallback search
    try:
        for pfx in [
            f"{venue_id}/Submission{submission_number}/-/",
            f"{venue_id}/Paper{submission_number}/-/",
        ]:
            invs = client.get_invitations(prefix=pfx)
            for inv in invs:
                if "comment" in inv.id.lower():
                    return inv
    except Exception:
        pass

    raise ValueError(
        f"Could not find comment invitation for submission {submission_number} in venue '{venue_id}'."
    )


def _resolve_forum_readers(
    client: Any,
    venue_id: str,
    submission_number: int,
    readers: Optional[Any],
    invitation: Any,
) -> List[str]:
    """
    Resolve and validate readers for a forum comment Note.
    Guarantees that all mandatory readers from the invitation schema are included.
    Supports shortcuts: 'reviewers' / 'all_reviewers' / None, 'sac_only', 'authors', 'everyone'.
    Supports explicit group list or reviewer IDs.
    """
    inv_id = getattr(invitation, "id", "")
    if f"/Paper{submission_number}" in inv_id:
        sub_prefix = f"{venue_id}/Paper{submission_number}"
        is_paper_prefix = True
    else:
        sub_prefix = f"{venue_id}/Submission{submission_number}"
        is_paper_prefix = False

    # Extract mandatory reader definitions from invitation
    items = (
        invitation.edit.get("note", {})
        .get("readers", {})
        .get("param", {})
        .get("items", [])
    )
    mandatory = [
        item["value"]
        for item in items
        if item.get("optional") is False and "value" in item
    ]
    if not mandatory and not is_paper_prefix:
        mandatory = [
            f"{venue_id}/Program_Chairs",
            f"{sub_prefix}/Senior_Area_Chairs",
        ]

    item_values = [item.get("value") for item in items if "value" in item]
    has_action_editors = f"{sub_prefix}/Action_Editors" in item_values or "Action_Editors" in inv_id
    ac_group = f"{sub_prefix}/Action_Editors" if has_action_editors else f"{sub_prefix}/Area_Chairs"
    pc_or_eic = f"{venue_id}/Editors_In_Chief" if has_action_editors else f"{venue_id}/Program_Chairs"

    # Normalize readers input
    if (
        readers is None
        or readers == ""
        or readers == "all"
        or readers == "reviewers"
        or readers == "all_reviewers"
    ):
        resolved = list(mandatory)
        for opt in [ac_group, f"{sub_prefix}/Reviewers"]:
            if opt not in resolved:
                resolved.append(opt)
        if has_action_editors and pc_or_eic not in resolved and pc_or_eic in item_values:
            resolved.insert(0, pc_or_eic)
        return resolved

    if isinstance(readers, str):
        r_str = readers.strip().lower()
        if r_str == "everyone":
            return ["everyone"]
        elif r_str in ["sac_only", "private", "mandatory"]:
            resolved = list(mandatory)
            if ac_group not in resolved:
                resolved.append(ac_group)
            if has_action_editors and pc_or_eic not in resolved and pc_or_eic in item_values:
                resolved.insert(0, pc_or_eic)
            return resolved
        elif r_str in ["authors", "author", "public"]:
            if is_paper_prefix and "everyone" in item_values:
                return ["everyone"]
            resolved = list(mandatory)
            for opt in [
                ac_group,
                f"{sub_prefix}/Reviewers",
                f"{sub_prefix}/Authors",
            ]:
                if opt not in resolved:
                    resolved.append(opt)
            if has_action_editors and pc_or_eic not in resolved and pc_or_eic in item_values:
                resolved.insert(0, pc_or_eic)
            return resolved
        else:
            readers = [readers]

    resolved = list(mandatory)
    for r in readers:
        r = str(r).strip()
        if not r:
            continue
        if r == "everyone":
            if "everyone" not in resolved:
                resolved.append("everyone")
            continue
        if not r.startswith(venue_id) and "/" not in r:
            expanded = f"{sub_prefix}/{r}"
        elif r.startswith("Submission") or r.startswith("Paper"):
            expanded = f"{venue_id}/{r}"
        else:
            expanded = r

        if expanded not in resolved:
            resolved.append(expanded)

    if ac_group not in resolved and "everyone" not in resolved:
        resolved.append(ac_group)

    return resolved


@mcp.tool()
@retry_on_429()
def get_forum_message_options(
    venue_id: str,
    submission_id_or_number: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Get forum messaging (Official Comment) options, reader groups, and AC signature for an assigned paper or the AC batch.

    Args:
        venue_id: Venue ID (e.g. 'ICLR.cc/2027/Conference').
        submission_id_or_number: Optional paper number (e.g. 5963), note ID, or URL.
            If omitted, provides a summary of the AC batch and sample configuration.

    Returns:
        Dict with invitation ID, status, mandatory readers, optional readers, reviewer groups,
        AC signature, character limits, and allowed reader shortcuts.
    """
    client = get_client()

    if submission_id_or_number is not None:
        target_sub = _resolve_submission(client, venue_id, submission_id_or_number)
        sub_num = target_sub.number
        sub_id = target_sub.id
        title = _get_field(target_sub, "title", "No Title")

        inv = _get_comment_invitation(client, venue_id, sub_num)
        items = (
            inv.edit.get("note", {})
            .get("readers", {})
            .get("param", {})
            .get("items", [])
        )
        mandatory = [
            i["value"]
            for i in items
            if i.get("optional") is False and "value" in i
        ]
        optional = [
            i["value"]
            for i in items
            if i.get("optional") is True and "value" in i
        ]
        in_group = [i["inGroup"] for i in items if "inGroup" in i]

        rev_groups = [
            g.id
            for g in client.get_groups(
                prefix=f"{venue_id}/Submission{sub_num}/Reviewer_"
            )
        ] + [
            g.id
            for g in client.get_groups(
                prefix=f"{venue_id}/Paper{sub_num}/Reviewer_"
            )
        ]
        sig = _discover_ac_signature(client, venue_id, sub_num)

        now_ms = time.time() * 1000
        is_open = True
        if inv.cdate and now_ms < inv.cdate:
            is_open = False
        if inv.expdate and now_ms > inv.expdate:
            is_open = False

        cdate_str = (
            datetime.datetime.fromtimestamp(
                inv.cdate / 1000, tz=datetime.timezone.utc
            ).isoformat()
            if inv.cdate
            else None
        )
        expdate_str = (
            datetime.datetime.fromtimestamp(
                inv.expdate / 1000, tz=datetime.timezone.utc
            ).isoformat()
            if inv.expdate
            else None
        )

        return {
            "venue_id": venue_id,
            "paper_number": sub_num,
            "submission_id": sub_id,
            "title": title,
            "invitation_id": inv.id,
            "is_open": is_open,
            "start_date": cdate_str,
            "expiry_date": expdate_str,
            "ac_signature": sig,
            "mandatory_readers": mandatory,
            "optional_readers": optional,
            "in_group_readers": in_group,
            "reviewer_groups": sorted(rev_groups),
            "max_comment_length": 5000,
            "max_title_length": 500,
            "reader_shortcuts": {
                "reviewers (default)": "All assigned Reviewers + AC + SACs + Program Chairs",
                "sac_only": "Internal discussion between AC, SACs, and Program Chairs",
                "authors": "Visible to Authors as well (if allowed by conference stage)",
            },
        }

    # Batch summary when no paper is specified
    assigned = _get_assigned_submissions(client, venue_id, "Area_Chairs")
    active_submissions = [s for s in assigned if not _is_withdrawn(s)]

    sample_options = None
    if active_submissions:
        try:
            sample_sub = active_submissions[0]
            sample_options = get_forum_message_options(
                venue_id=venue_id, submission_id_or_number=sample_sub.number
            )
        except Exception:
            pass

    papers_summary = [
        {
            "number": s.number,
            "id": s.id,
            "title": _get_field(s, "title", "No Title"),
            "is_withdrawn": _is_withdrawn(s),
        }
        for s in assigned
    ]

    return {
        "venue_id": venue_id,
        "total_assigned_papers": len(assigned),
        "active_assigned_papers": len(active_submissions),
        "withdrawn_papers": len(assigned) - len(active_submissions),
        "sample_paper_options": sample_options,
        "papers": papers_summary,
    }


@mcp.tool()
@retry_on_429()
def post_forum_message(
    venue_id: str,
    submission_id_or_number: Any,
    comment: str,
    title: Optional[str] = None,
    readers: Optional[Any] = None,
    replyto: Optional[str] = None,
    signature: Optional[str] = None,
    comment_id: Optional[str] = None,
    dry_run: bool = True,
) -> Dict[str, Any]:
    """
    Post a forum message (Official Comment) to an assigned paper as Area Chair.

    HINT: For safety, dry_run defaults to True. Always preview the message first.
    Set dry_run=False ONLY after confirming the message content and audience.

    Args:
        venue_id: Venue ID (e.g. 'ICLR.cc/2027/Conference').
        submission_id_or_number: Paper number (e.g. 5963), note ID (e.g. 'QDwvThge4H'), or OpenReview URL.
        comment: Markdown text of the message (max 5000 characters).
        title: Optional summary or title for the comment (max 500 characters).
        readers: Who can read the comment. Options:
            - None or 'reviewers' / 'all_reviewers' (default): Visible to all assigned Reviewers, AC, SACs, and Program Chairs.
            - 'sac_only' or 'private': Visible only to AC, SACs, and Program Chairs.
            - 'authors': Visible to Authors as well (if allowed by conference stage).
            - List of groups or short names, e.g. ['Reviewer_6P8j'] to target a specific reviewer.
            Note: Mandatory readers (PCs, SACs) are always automatically included.
        replyto: Optional Note ID to reply to (e.g. a specific review or comment). If None, replies to the root submission.
        signature: Optional signature. If None, auto-discovers the paper's anonymized AC group.
        comment_id: Optional existing comment Note ID to edit/update an existing message instead of posting a new one.
        dry_run: If True (default), validates all inputs and previews the payload without posting to OpenReview.

    Returns:
        Dict with status ('preview' or 'success'), paper details, note ID, readers, and message preview.
    """
    client = get_client()

    if not comment or not comment.strip():
        raise ValueError("`comment` cannot be empty.")

    comment_clean = comment.strip()
    if len(comment_clean) > 5000:
        raise ValueError(
            f"`comment` exceeds 5000 characters (length: {len(comment_clean)})."
        )

    title_clean = title.strip() if title else None
    if title_clean and len(title_clean) > 500:
        raise ValueError(
            f"`title` exceeds 500 characters (length: {len(title_clean)})."
        )

    target_sub = _resolve_submission(client, venue_id, submission_id_or_number)
    sub_num = target_sub.number
    sub_id = target_sub.id
    paper_title = _get_field(target_sub, "title", "No Title")
    forum_id = target_sub.forum or sub_id
    target_replyto = (
        replyto.strip() if (replyto and str(replyto).strip()) else sub_id
    )

    inv = _get_comment_invitation(client, venue_id, sub_num)
    inv_id = inv.id

    sig = (
        signature.strip()
        if (signature and str(signature).strip())
        else _discover_ac_signature(client, venue_id, sub_num)
    )
    resolved_readers = _resolve_forum_readers(
        client, venue_id, sub_num, readers, inv
    )

    note_content: Dict[str, Any] = {"comment": {"value": comment_clean}}
    if title_clean:
        note_content["title"] = {"value": title_clean}

    if dry_run:
        return {
            "status": "preview",
            "action": "update" if comment_id else "create",
            "paper_number": sub_num,
            "submission_id": sub_id,
            "paper_title": paper_title,
            "invitation": inv_id,
            "signature": sig,
            "readers": resolved_readers,
            "replyto": target_replyto,
            "comment_title": title_clean,
            "comment_preview": comment_clean[:200]
            + ("..." if len(comment_clean) > 200 else ""),
            "full_comment": comment_clean,
            "is_update": bool(comment_id),
            "comment_id": comment_id,
            "message": "Dry run successful. Forum message was validated but NOT posted to OpenReview. Set dry_run=False to post.",
        }

    note_kwargs: Dict[str, Any] = {
        "forum": forum_id,
        "replyto": target_replyto,
        "signatures": [sig],
        "readers": resolved_readers,
        "writers": [venue_id, sig],
        "content": note_content,
    }
    if comment_id:
        note_kwargs["id"] = comment_id

    note_obj = Note(**note_kwargs)
    edit_response = client.post_note_edit(
        invitation=inv_id,
        signatures=[sig],
        note=note_obj,
    )
    note_res = edit_response.get("note", {})
    return {
        "status": "success",
        "action": "updated" if comment_id else "created",
        "paper_number": sub_num,
        "submission_id": sub_id,
        "paper_title": paper_title,
        "note_id": note_res.get("id") or edit_response.get("id"),
        "invitation": inv_id,
        "signature": sig,
        "readers": resolved_readers,
        "comment_title": title_clean,
    }


@mcp.tool()
@retry_on_429()
def batch_post_forum_messages(
    venue_id: str,
    comment: str,
    submissions: Optional[List[Any]] = None,
    title: Optional[str] = None,
    readers: Optional[Any] = None,
    dry_run: bool = True,
) -> Dict[str, Any]:
    """
    Post a forum message across multiple papers in the AC's batch.

    Supports templating in `comment` and `title` using:
        - {number}: Paper number (e.g. 5963)
        - {title}: Paper title
        - {paper_id}: OpenReview submission ID
        - {forum_url}: OpenReview forum URL

    HINT: For safety, dry_run defaults to True. Always preview the messages first.

    Args:
        venue_id: Venue ID (e.g. 'ICLR.cc/2027/Conference').
        comment: Markdown text of the message (can include template placeholders).
        submissions: List of paper numbers or note IDs. If None or empty, targets all
            active assigned papers for the current Area Chair in the venue.
        title: Optional title/summary for the comments (can include template placeholders).
        readers: Who can read the comment (e.g. 'reviewers' [default], 'sac_only', etc.).
        dry_run: If True (default), previews all messages without posting.
    """
    client = get_client()

    if not comment or not comment.strip():
        raise ValueError("`comment` cannot be empty.")

    if submissions is None or not submissions or submissions == "all":
        assigned = _get_assigned_submissions(client, venue_id, "Area_Chairs")
        targets = [s for s in assigned if not _is_withdrawn(s)]
    else:
        targets = []
        for s in submissions:
            targets.append(_resolve_submission(client, venue_id, s))

    if not targets:
        return {
            "status": "warning",
            "message": "No active submissions found to post forum messages.",
            "total": 0,
            "results": [],
            "errors": [],
        }

    results = []
    errors = []

    for idx, sub in enumerate(targets):
        paper_num = sub.number
        paper_title = _get_field(sub, "title", "No Title")
        forum_url = (
            f"https://openreview.net/forum?id={getattr(sub, 'forum', None) or sub.id}"
        )

        formatted_comment = _format_template(
            comment,
            number=paper_num,
            title=paper_title,
            paper_id=sub.id,
            forum_url=forum_url,
        )
        formatted_title = (
            _format_template(
                title,
                number=paper_num,
                title=paper_title,
                paper_id=sub.id,
                forum_url=forum_url,
            )
            if title
            else None
        )

        try:
            res = post_forum_message(
                venue_id=venue_id,
                submission_id_or_number=sub,
                comment=formatted_comment,
                title=formatted_title,
                readers=readers,
                dry_run=dry_run,
            )
            results.append(res)
        except Exception as e:
            errors.append({
                "paper_number": paper_num,
                "submission_id": sub.id,
                "title": paper_title,
                "error": str(e),
            })

        if not dry_run and idx < len(targets) - 1:
            time.sleep(1.0)

    return {
        "status": "success"
        if not errors
        else ("partial_success" if results else "error"),
        "dry_run": dry_run,
        "total": len(targets),
        "succeeded_count": len(results),
        "failed_count": len(errors),
        "results": results,
        "errors": errors,
    }


# --- Meta-review (the Area Chair's recommendation form) ---
#
# The form differs between venues (field names, recommendation options, confidence scales), so nothing
# here hard-codes ICLR: the fields, their types, options, limits, the signature and the readers are all
# read from the paper's Meta_Review invitation, and the caller passes a plain {field: value} dict.


def _get_meta_review_invitation(
    client: Any, venue_id: str, submission_number: int
) -> Any:
    """Find the paper's Meta_Review invitation (groups are Submission<N> or, for journals, Paper<N>)."""
    prefixes = [
        f"{venue_id}/Submission{submission_number}",
        f"{venue_id}/Paper{submission_number}",
    ]
    for pfx in prefixes:
        try:
            inv = client.get_invitation(f"{pfx}/-/Meta_Review")
            if inv:
                return inv
        except Exception:
            continue
    for pfx in prefixes:
        try:
            for inv in client.get_invitations(prefix=f"{pfx}/-/"):
                low = inv.id.lower().replace("_", "")
                if "metareview" in low and "revision" not in low:
                    return inv
        except Exception:
            continue
    raise ValueError(
        f"Could not find a Meta_Review invitation for submission {submission_number} in venue '{venue_id}'."
    )


def _meta_review_note_spec(inv: Any) -> Dict[str, Any]:
    return ((getattr(inv, "edit", None) or {}).get("note")) or {}


def _meta_review_field_specs(inv: Any) -> List[Dict[str, Any]]:
    """The form's fields as plain dicts: name, type, required, options, limits, description."""
    content = _meta_review_note_spec(inv).get("content") or {}
    specs: List[Dict[str, Any]] = []
    for name, spec in content.items():
        if not isinstance(spec, dict) or spec.get("delete"):
            continue
        value = spec.get("value")
        param = value.get("param") if isinstance(value, dict) else None
        entry: Dict[str, Any] = {
            "name": name,
            "order": spec.get("order", 999),
            "description": spec.get("description", "") or "",
        }
        if param is None or "const" in param:
            entry.update(
                type="fixed",
                required=False,
                fixed_value=param.get("const") if param else value,
            )
        else:
            raw_enum = param.get("enum") or []
            entry.update(
                type=param.get("type", "string"),
                required=not param.get("optional", False),
                options=[
                    e
                    if isinstance(e, dict) and "value" in e
                    else {"value": e, "description": ""}
                    for e in raw_enum
                ]
                or None,
                min_length=param.get("minLength"),
                max_length=param.get("maxLength"),
                regex=param.get("regex"),
                default=param.get("default"),
            )
        specs.append(entry)
    return sorted(specs, key=lambda s: (s["order"], s["name"]))


def _validate_meta_review_content(
    specs: List[Dict[str, Any]], content: Dict[str, Any]
) -> tuple:
    """Check `content` against the form. Returns (clean {field: value}, errors, warnings)."""
    errors: List[str] = []
    warnings: List[str] = []
    clean: Dict[str, Any] = {}
    by_name = {s["name"]: s for s in specs}
    for key in content:
        if key not in by_name or by_name[key]["type"] == "fixed":
            errors.append(
                f"Unknown field '{key}'. Fields of this form: "
                + ", ".join(s["name"] for s in specs if s["type"] != "fixed")
            )
    for s in specs:
        name, typ = s["name"], s["type"]
        if typ == "fixed":
            continue
        given = content.get(name)
        if given is None or given == "":
            if s.get("default") is not None:
                given = s["default"]
                warnings.append(f"'{name}' not given: the form's default {given!r} is used.")
            elif s["required"]:
                hint = (
                    " (one of: " + ", ".join(repr(o["value"]) for o in s["options"]) + ")"
                    if s.get("options")
                    else ""
                )
                errors.append(f"Missing required field '{name}'{hint}.")
                continue
            else:
                continue
        value = given
        if typ == "integer":
            if isinstance(value, str) and re.fullmatch(r"\s*-?\d+\s*", value):
                value = int(value)
            if isinstance(value, bool) or not isinstance(value, int):
                errors.append(f"'{name}' must be an integer (got {given!r}).")
                continue
        elif typ in ("float", "number"):
            try:
                value = float(value)
            except (TypeError, ValueError):
                errors.append(f"'{name}' must be a number (got {given!r}).")
                continue
        elif typ == "boolean":
            if not isinstance(value, bool):
                errors.append(f"'{name}' must be true or false (got {given!r}).")
                continue
        elif typ.endswith("[]"):
            if not isinstance(value, list):
                errors.append(f"'{name}' must be a list (got {type(value).__name__}).")
                continue
        elif typ == "string":
            if not isinstance(value, str):
                errors.append(f"'{name}' must be text (got {type(value).__name__}).")
                continue
        else:
            errors.append(f"'{name}' has type '{typ}', which this tool cannot submit.")
            continue
        if s.get("options"):
            allowed = [o["value"] for o in s["options"]]
            for item in value if typ.endswith("[]") else [value]:
                if item not in allowed:
                    errors.append(
                        f"'{name}' = {item!r} is not an allowed option. Allowed: "
                        + ", ".join(repr(a) for a in allowed)
                        + "."
                    )
        if isinstance(value, str):
            if s.get("max_length") is not None and len(value) > s["max_length"]:
                errors.append(
                    f"'{name}' is {len(value)} characters, over the limit of {s['max_length']}."
                )
            if s.get("min_length") is not None and len(value) < s["min_length"]:
                errors.append(
                    f"'{name}' is {len(value)} characters, under the minimum of {s['min_length']}."
                )
            if s.get("regex"):
                try:
                    if not re.search(s["regex"], value):
                        warnings.append(
                            f"'{name}' does not match the form's pattern {s['regex']!r} (checked with Python's regex dialect only, the server decides)."
                        )
                except re.error:
                    pass
        clean[name] = value
    return clean, errors, warnings


def _signature_allowed(inv: Any, sig: str) -> Optional[bool]:
    """Whether `sig` may sign this invitation's edits (None when the invitation does not say)."""
    spec = (getattr(inv, "edit", None) or {}).get("signatures")
    if isinstance(spec, list):
        return sig in spec
    param = spec.get("param") if isinstance(spec, dict) else None
    if not param:
        return None
    items = param.get("items")
    if items:
        for it in items:
            if it.get("value") == sig:
                return True
            if "prefix" in it:
                try:
                    if re.fullmatch(it["prefix"], sig) or sig.startswith(
                        it["prefix"].replace(".*", "")
                    ):
                        return True
                except re.error:
                    pass
        return False
    if param.get("regex"):
        try:
            return bool(re.fullmatch(param["regex"], sig))
        except re.error:
            return None
    return None


def _ms_iso(ms: Optional[float]) -> Optional[str]:
    if not ms:
        return None
    return datetime.datetime.fromtimestamp(
        ms / 1000, tz=datetime.timezone.utc
    ).isoformat()


def _is_closed_submission(sub: Any) -> bool:
    venueid = str(_get_field(sub, "venueid", ""))
    return _is_withdrawn(sub) or "Desk_Rejected" in venueid


def _meta_review_context(client: Any, venue_id: str, sub: Any) -> Dict[str, Any]:
    """Everything known about one paper's meta-review form: invitation, fields, signature, readers, existing note."""
    n = sub.number
    inv = _get_meta_review_invitation(client, venue_id, n)
    note_spec = _meta_review_note_spec(inv)
    sig = _discover_ac_signature(client, venue_id, n)
    now_ms = time.time() * 1000
    is_open = not (
        (inv.cdate and now_ms < inv.cdate) or (inv.expdate and now_ms > inv.expdate)
    )
    readers_spec = note_spec.get("readers")
    if isinstance(readers_spec, list):
        readers: Optional[List[str]] = [
            sig if isinstance(r, str) and r.startswith("${") and "signatures" in r else r
            for r in readers_spec
        ]
    else:
        readers = None  # the AC chooses them (param-based form)
    existing: List[Any] = []
    lookup_error = None
    try:
        existing = client.get_notes(invitation=inv.id, forum=sub.forum or sub.id)
    except Exception as e:  # reported, not fatal: the dry run shows it
        lookup_error = str(e)
    return {
        "number": n,
        "submission": sub,
        "invitation": inv,
        "note_spec": note_spec,
        "specs": _meta_review_field_specs(inv),
        "signature": sig,
        "signature_allowed": _signature_allowed(inv, sig),
        "is_open": is_open,
        "start_date": _ms_iso(inv.cdate),
        "due_date": _ms_iso(getattr(inv, "duedate", None)),
        "expiry_date": _ms_iso(inv.expdate),
        "readers": readers,
        "readers_param": readers is None,
        "nonreaders": note_spec.get("nonreaders") if isinstance(note_spec.get("nonreaders"), list) else None,
        "existing": existing,
        "lookup_error": lookup_error,
    }


def _note_summary(note: Any) -> Dict[str, Any]:
    content = getattr(note, "content", {}) or {}
    return {
        "id": note.id,
        "signatures": getattr(note, "signatures", None),
        "readers": getattr(note, "readers", None),
        "modified": _ms_iso(getattr(note, "mdate", None) or getattr(note, "tmdate", None)),
        "content": {
            k: (v.get("value") if isinstance(v, dict) else v) for k, v in content.items()
        },
    }


def _form_view(specs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    view = []
    for s in specs:
        row = {k: s[k] for k in ("name", "type", "required") if k in s}
        if s["type"] == "fixed":
            row["fixed_value"] = s.get("fixed_value")
        else:
            for k in ("options", "min_length", "max_length", "regex", "default"):
                if s.get(k) is not None:
                    row[k] = s[k]
        if s.get("description"):
            row["description"] = s["description"][:400]
        view.append(row)
    return view


def _meta_review_plan_hash(
    ctx: Dict[str, Any], content: Dict[str, Any], note_id: Optional[str]
) -> str:
    payload = {
        "invitation": ctx["invitation"].id,
        "signature": ctx["signature"],
        "note_id": note_id,
        "content": content,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def _load_content_files(content_files: Optional[Dict[str, str]]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for field, path in (content_files or {}).items():
        p = os.path.expanduser(str(path))
        if not os.path.isfile(p):
            raise ValueError(f"content_files['{field}']: no such file: {path}")
        if os.path.getsize(p) > 200_000:
            raise ValueError(f"content_files['{field}']: file is larger than 200 kB: {path}")
        with open(p, encoding="utf-8") as f:
            out[field] = f.read().strip()
    return out


@mcp.tool()
@retry_on_429()
def get_meta_review_form(
    venue_id: str,
    submission_id_or_number: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Show the Area Chair's meta-review form and the meta-review already submitted, if any.

    With a paper: the form's fields (type, required, allowed options, length limits), the signature
    the AC would sign with, who can read the note, the open and close dates, and the existing note
    (id and content). Without a paper: one row per assigned paper with the invitation status and the
    existing note's id and short values (for example the recommendation).

    Args:
        venue_id: Venue ID (e.g. 'ICLR.cc/2027/Conference').
        submission_id_or_number: Optional paper number (e.g. 5963), note ID, or URL.
    """
    client = get_client()
    if submission_id_or_number is None:
        rows = []
        for s in _get_assigned_submissions(client, venue_id, "Area_Chairs"):
            row: Dict[str, Any] = {
                "number": s.number,
                "id": s.id,
                "title": _get_field(s, "title", "No Title"),
            }
            if _is_closed_submission(s):
                row["status"] = "withdrawn or desk rejected: skip"
                rows.append(row)
                continue
            try:
                ctx = _meta_review_context(client, venue_id, s)
                row.update(
                    invitation=ctx["invitation"].id,
                    is_open=ctx["is_open"],
                    expiry_date=ctx["expiry_date"],
                    submitted=bool(ctx["existing"]),
                    note_id=ctx["existing"][0].id if ctx["existing"] else None,
                    short_values={
                        k: v
                        for k, v in (
                            _note_summary(ctx["existing"][0])["content"] if ctx["existing"] else {}
                        ).items()
                        if not isinstance(v, str) or len(v) <= 60
                    },
                )
            except Exception as e:
                row["error"] = str(e)
            rows.append(row)
        return {"venue_id": venue_id, "papers": rows}

    sub = _resolve_submission(client, venue_id, submission_id_or_number)
    ctx = _meta_review_context(client, venue_id, sub)
    return {
        "venue_id": venue_id,
        "paper_number": ctx["number"],
        "submission_id": sub.id,
        "title": _get_field(sub, "title", "No Title"),
        "closed_submission": _is_closed_submission(sub),
        "invitation": ctx["invitation"].id,
        "is_open": ctx["is_open"],
        "start_date": ctx["start_date"],
        "due_date": ctx["due_date"],
        "expiry_date": ctx["expiry_date"],
        "signature": ctx["signature"],
        "signature_allowed": ctx["signature_allowed"],
        "readers": ctx["readers"] if ctx["readers"] is not None else "chosen by the AC (pass `readers`)",
        "nonreaders": ctx["nonreaders"],
        "fields": _form_view(ctx["specs"]),
        "existing_notes": [_note_summary(n) for n in ctx["existing"]],
        "lookup_error": ctx["lookup_error"],
    }


@mcp.tool()
@retry_on_429()
def submit_meta_review(
    venue_id: str,
    submission_id_or_number: Any,
    content: Optional[Dict[str, Any]] = None,
    content_files: Optional[Dict[str, str]] = None,
    note_id: Optional[str] = None,
    readers: Optional[List[str]] = None,
    signature: Optional[str] = None,
    dry_run: bool = True,
    confirm_sha256: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Submit (or update) the Area Chair's meta-review for one paper, through the paper's Meta_Review form.

    The form is read from the venue, so this works for any conference: pass the fields as a plain
    {field: value} dict (use get_meta_review_form to see the field names, types and allowed options).
    Long texts can be read from local files with `content_files` ({field: path}) so the exact verified
    text is posted without retyping it.

    Two-step safety: the call is a dry run by default and returns `content_sha256` with the full text,
    the signature, the readers, whether the form is open, and any problems. To post, repeat the same
    call with dry_run=False and confirm_sha256 set to that value (it binds the paper, the signature
    and every field, so a changed text cannot slip through). This is visible to the program chairs and
    senior area chairs: only post after the user has approved the previewed text.

    A paper allows one meta-review. If one exists, the dry run reports its id and a new post is refused
    unless `note_id` is that id (then the existing note is edited).

    Rate limits: call this for one paper at a time, never in parallel, and leave about 45 seconds
    between real posts. Stop on the first error instead of retrying.

    Args:
        venue_id: Venue ID (e.g. 'ICLR.cc/2027/Conference').
        submission_id_or_number: Paper number (e.g. 5963), note ID, or URL.
        content: {field: value} for the form's fields (e.g. {"metareview": "...", "recommendation": "Reject", "confidence": 4}).
        content_files: {field: local file path} for text fields; read as UTF-8 and stripped. A field may be in either `content` or `content_files`, not both.
        note_id: Id of the existing meta-review note, to update it instead of creating one.
        readers: Only for forms that let the AC choose readers; otherwise the invitation fixes them.
        signature: Optional signature group. If None, the paper's anonymized AC group is discovered.
        dry_run: If True (default), validate and preview without posting.
        confirm_sha256: Required when dry_run is False: the `content_sha256` of the approved dry run.

    Returns:
        Dict with status ('preview', 'invalid' or 'success'), the form check, and the note id when posted.
    """
    client = get_client()
    file_content = _load_content_files(content_files)
    both = set(file_content) & set(content or {})
    if both:
        raise ValueError(f"Fields given in both `content` and `content_files`: {sorted(both)}")
    merged = {**(content or {}), **file_content}

    sub = _resolve_submission(client, venue_id, submission_id_or_number)
    ctx = _meta_review_context(client, venue_id, sub)
    if signature and signature.strip():
        ctx["signature"] = signature.strip()
        ctx["signature_allowed"] = _signature_allowed(ctx["invitation"], ctx["signature"])
    clean, errors, warnings = _validate_meta_review_content(ctx["specs"], merged)

    if _is_closed_submission(sub):
        errors.append("This submission is withdrawn or desk rejected: do not submit a meta-review.")
    if not ctx["is_open"]:
        errors.append(
            f"The Meta_Review form is not open (starts {ctx['start_date']}, closes {ctx['expiry_date']})."
        )
    if ctx["signature_allowed"] is False:
        errors.append(
            f"Signature '{ctx['signature']}' is not allowed by the invitation (are you this paper's Area Chair?)."
        )
    existing_ids = [n.id for n in ctx["existing"]]
    if ctx["lookup_error"]:
        warnings.append(f"Could not check for an existing meta-review: {ctx['lookup_error']}")
    if existing_ids and not note_id:
        errors.append(
            f"A meta-review already exists ({existing_ids[0]}). Pass note_id='{existing_ids[0]}' to update it."
        )
    if note_id and existing_ids and note_id not in existing_ids:
        errors.append(f"note_id '{note_id}' is not the existing meta-review ({existing_ids[0]}).")
    if note_id and not existing_ids and not ctx["lookup_error"]:
        errors.append(f"note_id '{note_id}' was not found under {ctx['invitation'].id}.")
    note_spec = ctx["note_spec"]
    resolved_readers = None
    if ctx["readers_param"]:
        if not readers:
            errors.append("This form lets the AC choose the readers: pass `readers`.")
        else:
            resolved_readers = list(readers)
    elif readers:
        warnings.append("`readers` ignored: the invitation fixes the readers of this note.")

    digest = _meta_review_plan_hash(ctx, clean, note_id)
    report = {
        "paper_number": ctx["number"],
        "submission_id": sub.id,
        "paper_title": _get_field(sub, "title", "No Title"),
        "invitation": ctx["invitation"].id,
        "action": "update" if note_id else "create",
        "note_id": note_id,
        "signature": ctx["signature"],
        "readers": resolved_readers or ctx["readers"],
        "is_open": ctx["is_open"],
        "expiry_date": ctx["expiry_date"],
        "content": clean,
        "content_sha256": digest,
        "existing_note": _note_summary(ctx["existing"][0]) if ctx["existing"] else None,
        "warnings": warnings,
        "errors": errors,
    }
    if dry_run:
        report["status"] = "invalid" if errors else "preview"
        report["message"] = (
            "Problems found, nothing posted." if errors else
            "Dry run successful. Nothing was posted. To post, repeat the call with dry_run=False and "
            f"confirm_sha256='{digest}'."
        )
        return report
    if errors:
        raise ValueError("Not submitted: " + " | ".join(errors))
    if confirm_sha256 != digest:
        raise ValueError(
            "confirm_sha256 does not match this submission (content_sha256 is "
            f"{digest}). Run the dry run again and confirm its hash."
        )

    note_kwargs: Dict[str, Any] = {
        "content": {k: {"value": v} for k, v in clean.items()}
    }
    if note_id:
        note_kwargs["id"] = note_id
    # Only the fields the invitation leaves to the poster: forum, replyto, readers and writers are
    # normally fixed by the invitation, and sending them anyway can be rejected.
    if isinstance(note_spec.get("forum"), dict):
        note_kwargs["forum"] = sub.forum or sub.id
    if isinstance(note_spec.get("replyto"), dict):
        note_kwargs["replyto"] = sub.id
    if resolved_readers:
        note_kwargs["readers"] = resolved_readers
    if isinstance(note_spec.get("writers"), dict):
        note_kwargs["writers"] = [venue_id, ctx["signature"]]
    edit_response = client.post_note_edit(
        invitation=ctx["invitation"].id,
        signatures=[ctx["signature"]],
        note=Note(**note_kwargs),
    )
    note_res = edit_response.get("note", {}) if isinstance(edit_response, dict) else {}
    report.update(
        status="success",
        note_id=note_res.get("id") or (edit_response.get("id") if isinstance(edit_response, dict) else None),
        message="Meta-review posted. Run get_meta_review_form to read it back.",
    )
    return report


if __name__ == "__main__":
    import sys

    # Check for SSE transport request
    if len(sys.argv) > 1 and sys.argv[1] == "sse":
        port = 8000
        if len(sys.argv) > 2:
            try:
                port = int(sys.argv[2])
            except ValueError:
                print(f"Invalid port: {sys.argv[2]}. Using default 8000.")

        import uvicorn

        print(f"Starting OpenReview MCP server on port {port} using SSE...")
        uvicorn.run(mcp.sse_app, host="127.0.0.1", port=port)
    else:
        # Default to stdio
        mcp.run(transport="stdio")
