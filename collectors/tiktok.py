"""TikTok Research API adapter. Requires approved research access."""

from datetime import datetime, timedelta, timezone
import os
import re
from urllib.parse import urlencode

from .base import (
    CollectionBatch,
    CollectorError,
    CollectorUnavailable,
    PublicComment,
    PublicPost,
    RateLimitError,
    api_json,
    iso_from_epoch,
    normalize_username,
    optional_int,
    validate_social_url,
)


RESEARCH_API = "https://open.tiktokapis.com/v2/research"


class TikTokResearchCollector:
    platform = "tiktok"

    def capability(self):
        configured = bool(
            os.environ.get("TIKTOK_RESEARCH_CLIENT_KEY", "").strip()
            and os.environ.get("TIKTOK_RESEARCH_CLIENT_SECRET", "").strip()
        )
        return {
            "platform": self.platform,
            "configured": configured,
            "status": (
                "Credentials set; TikTok research approval is still required and has not been verified."
                if configured else
                "Unavailable without TikTok Research API approval and client credentials; Malaysia is not in the currently listed eligible regions."
            ),
            "can_collect_now": False,
        }

    def collect(self, *, business_name, account_name, account_url, post_url, limit):
        account = validate_social_url("tiktok", account_url)
        post = validate_social_url("tiktok", post_url)
        client_key = os.environ.get("TIKTOK_RESEARCH_CLIENT_KEY", "").strip()
        client_secret = os.environ.get("TIKTOK_RESEARCH_CLIENT_SECRET", "").strip()
        if not client_key or not client_secret:
            raise CollectorUnavailable(
                "TikTok collection needs an approved Research API project and "
                "TIKTOK_RESEARCH_CLIENT_KEY/TIKTOK_RESEARCH_CLIENT_SECRET."
            )

        username = normalize_username(account_name)
        if not username and account:
            match = re.search(r"/@([^/]+)", account.path)
            if match:
                username = match.group(1)
        video_id = _extract_video_id(post_url)
        if not username and not video_id:
            raise CollectorError("Enter a TikTok username or canonical video URL.")

        token_payload = api_json(
            "https://open.tiktokapis.com/v2/oauth/token/",
            method="POST",
            form_data={
                "client_key": client_key,
                "client_secret": client_secret,
                "grant_type": "client_credentials",
            },
            provider="TikTok Research API token endpoint",
        )
        access_token = str(token_payload.get("access_token") or "")
        if not access_token:
            raise CollectorError("TikTok did not return a Research API access token.")
        headers = {"Authorization": f"Bearer {access_token}"}

        today = datetime.now(timezone.utc).date()
        start = today - timedelta(days=29)
        condition = {
            "operation": "EQ",
            "field_name": "video_id" if video_id else "username",
            "field_values": [video_id if video_id else username],
        }
        fields = (
            "id,video_description,create_time,username,"
            "like_count,share_count,view_count,comment_count"
        )
        query = urlencode({"fields": fields})
        result = api_json(
            f"{RESEARCH_API}/video/query/?{query}",
            method="POST",
            headers=headers,
            body={
                "query": {"and": [condition]},
                "start_date": start.strftime("%Y%m%d"),
                "end_date": today.strftime("%Y%m%d"),
                "max_count": min(limit, 100),
            },
            provider="TikTok Research API",
        )
        videos = ((result.get("data") or {}).get("videos") or [])[:limit]
        batch = CollectionBatch(warnings=[
            "TikTok Research API only searches a rolling 30-day window in this adapter; older posts should be imported from an authorized export."
        ])

        for video in videos:
            item_id = str(video.get("id") or "")
            if not item_id:
                batch.warnings.append("TikTok returned a video without an ID; it was skipped.")
                continue
            canonical_post_url = (
                post_url if video_id and post_url else
                f"https://www.tiktok.com/@{video.get('username') or username}/video/{item_id}"
            )
            post_record = PublicPost(
                external_id=item_id,
                post_url=canonical_post_url,
                account_name=video.get("username") or username,
                caption=video.get("video_description"),
                published_at=iso_from_epoch(video.get("create_time")),
                likes=optional_int(video.get("like_count")),
                shares=optional_int(video.get("share_count")),
                views=optional_int(video.get("view_count")),
                comment_count=optional_int(video.get("comment_count")),
            )
            self._load_comments(
                item_id, post_record, headers, per_video_limit=min(limit, 100), batch=batch
            )
            batch.posts.append(post_record)
        if not batch.posts:
            batch.warnings.append("TikTok Research API returned no public videos for this query.")
        return batch

    @staticmethod
    def _load_comments(video_id, post, headers, *, per_video_limit, batch):
        cursor = 0
        while len(post.comments) < per_video_limit:
            page_size = min(100, per_video_limit - len(post.comments))
            try:
                payload = api_json(
                    f"{RESEARCH_API}/video/comment/list/?"
                    + urlencode({"fields": "id,video_id,text,create_time"}),
                    method="POST",
                    headers=headers,
                    body={
                        "video_id": int(video_id),
                        "max_count": page_size,
                        "cursor": cursor,
                    },
                    provider="TikTok Research API comments endpoint",
                )
            except CollectorError as error:
                if isinstance(error, RateLimitError):
                    raise
                batch.warnings.append(
                    f"Video {video_id}: comment text was unavailable ({error})."
                )
                return
            data = payload.get("data") or {}
            comments = data.get("comments") or []
            for comment in comments:
                text = str(comment.get("text") or "").strip()
                if text:
                    post.comments.append(PublicComment(
                        text=text,
                        external_id=str(comment.get("id") or "") or None,
                        published_at=iso_from_epoch(comment.get("create_time")),
                    ))
            if not data.get("has_more") or not comments:
                return
            cursor = int(data.get("cursor") or 0)
