"""Facebook Pages collector using the official Meta Graph API only."""

import os
import re
from urllib.parse import quote, urlencode

from .base import (
    CollectionBatch,
    CollectorError,
    CollectorUnavailable,
    PublicComment,
    PublicPost,
    RateLimitError,
    api_json,
    optional_int,
    validate_social_url,
)


class FacebookCollector:
    platform = "facebook"

    def capability(self):
        configured = bool(os.environ.get("META_GRAPH_ACCESS_TOKEN", "").strip())
        return {
            "platform": self.platform,
            "configured": configured,
            "status": (
                "Credentials set; Page Public Content Access must be approved and tested."
                if configured else
                "Unavailable until a Meta token and Page Public Content Access approval are configured."
            ),
            "can_collect_now": False,
        }

    def collect(self, *, business_name, account_name, account_url, post_url, limit):
        account = validate_social_url("facebook", account_url)
        post = validate_social_url("facebook", post_url)
        token = os.environ.get("META_GRAPH_ACCESS_TOKEN", "").strip()
        if not token:
            raise CollectorUnavailable(
                "Facebook collection is not configured. Add META_GRAPH_ACCESS_TOKEN "
                "from a Meta app approved for Page Public Content Access (PPCA)."
            )

        version = os.environ.get("META_GRAPH_VERSION", "v27.0").strip()
        if not re.fullmatch(r"v\d+\.\d+", version):
            raise CollectorError("META_GRAPH_VERSION must look like v27.0.")
        headers = {"Authorization": f"Bearer {token}"}
        page_username = (account_name or "").strip().lstrip("@")
        if not page_username and account:
            path_parts = [part for part in account.path.split("/") if part]
            if (len(path_parts) >= 3 and path_parts[0].lower() == "pages"
                    and path_parts[-1].isdigit()):
                page_username = path_parts[-1]
            elif path_parts and path_parts[0].lower() not in {"pages", "profile.php"}:
                page_username = path_parts[0]

        # Directly address a numeric Page_post ID when the public URL contains it.
        target_post_id = _extract_post_id(post_url)
        if target_post_id:
            posts = [self._get_post(version, target_post_id, headers)]
        else:
            if not page_username:
                raise CollectorError(
                    "Enter a Facebook Page username or a canonical post URL containing a numeric post ID."
                )
            if not re.fullmatch(r"[A-Za-z0-9.-]{1,100}", page_username):
                raise CollectorError("Enter a valid Facebook Page username or numeric Page ID.")
            page = api_json(
                f"https://graph.facebook.com/{version}/{quote(page_username, safe='')}?"
                + urlencode({"fields": "id,name"}),
                headers=headers,
                provider="Meta Graph API",
            )
            page_id = str(page.get("id") or "")
            if not page_id:
                raise CollectorError(
                    "Meta did not resolve this account as a public Facebook Page."
                )
            fields = (
                "id,message,created_time,permalink_url,shares,"
                "likes.summary(true),comments.summary(true)"
            )
            feed = api_json(
                f"https://graph.facebook.com/{version}/{page_id}/posts?"
                + urlencode({"fields": fields, "limit": min(limit, 100)}),
                headers=headers,
                provider="Meta Graph API",
            )
            posts = feed.get("data", [])

        batch = CollectionBatch()
        exact_url = _canonical_url(post_url) if post_url else None
        for item in posts[:limit]:
            permalink = item.get("permalink_url") or post_url or ""
            if exact_url and _canonical_url(permalink) != exact_url:
                continue
            post_id = str(item.get("id") or target_post_id or "")
            if not post_id:
                batch.warnings.append("Meta returned a Page post without an ID; it was skipped.")
                continue
            comment_count = _summary_count(item.get("comments"))
            record = PublicPost(
                external_id=post_id,
                post_url=permalink,
                account_name=page_username or account_name or None,
                caption=item.get("message"),
                published_at=item.get("created_time"),
                likes=_summary_count(item.get("likes")),
                shares=optional_int((item.get("shares") or {}).get("count")),
                views=None,
                comment_count=comment_count,
            )
            try:
                comments = api_json(
                    f"https://graph.facebook.com/{version}/{post_id}/comments?"
                    + urlencode({
                        "fields": "id,message,created_time",
                        "limit": min(limit, 100),
                    }),
                    headers=headers,
                    provider="Meta Graph API comments endpoint",
                ).get("data", [])
                record.comments = [
                    PublicComment(
                        text=str(comment.get("message") or "").strip(),
                        external_id=str(comment.get("id") or "") or None,
                        published_at=comment.get("created_time"),
                    )
                    for comment in comments
                    if str(comment.get("message") or "").strip()
                ]
            except CollectorError as error:
                if isinstance(error, RateLimitError):
                    raise
                batch.warnings.append(
                    f"Post {post_id}: comment text was unavailable ({error})."
                )
            batch.posts.append(record)

        if not batch.posts and post_url:
            batch.warnings.append(
                "The exact post was not returned. It may be unavailable to this approved app or outside the Page feed."
            )
        return batch

    @staticmethod
    def _get_post(version, post_id, headers):
        fields = (
            "id,message,created_time,permalink_url,shares,"
            "likes.summary(true),comments.summary(true)"
        )
        return api_json(
            f"https://graph.facebook.com/{version}/{post_id}?"
            + urlencode({"fields": fields}),
            headers=headers,
            provider="Meta Graph API",
        )


def _extract_post_id(parsed_url):
    if not parsed_url:
        return None
    query = dict(
        part.split("=", 1) for part in parsed_url.query.split("&") if "=" in part
    )
    page_id = query.get("id")
    post_id = query.get("story_fbid")
    if page_id and post_id and page_id.isdigit() and post_id.isdigit():
        return f"{page_id}_{post_id}"
    match = re.search(r"(?:^|/)(?:posts|videos|photos)/([0-9]{8,})(?:/|$)", parsed_url.path)
    return match.group(1) if match else None


def _summary_count(value):
    if not isinstance(value, dict):
        return None
    summary = value.get("summary")
    if isinstance(summary, dict):
        return optional_int(summary.get("total_count"))
    return optional_int(value.get("count"))


def _canonical_url(value):
    return (value or "").split("?", 1)[0].rstrip("/").lower()
