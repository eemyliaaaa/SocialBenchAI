"""Instagram Business Discovery adapter using the official Meta API."""

import os
import re
from urllib.parse import urlencode

from .base import (
    CollectionBatch,
    CollectorError,
    CollectorUnavailable,
    PublicPost,
    api_json,
    normalize_username,
    optional_int,
    validate_social_url,
)


class InstagramCollector:
    platform = "instagram"

    def capability(self):
        configured = bool(
            os.environ.get("META_GRAPH_ACCESS_TOKEN", "").strip()
            and os.environ.get("META_IG_USER_ID", "").strip()
        )
        return {
            "platform": self.platform,
            "configured": configured,
            "status": (
                "Credentials set; professional-account access and Business Discovery must be approved and tested."
                if configured else
                "Unavailable for competitor accounts until a connected professional account and approved Meta access are configured."
            ),
            "can_collect_now": False,
        }

    def collect(self, *, business_name, account_name, account_url, post_url, limit):
        account = validate_social_url("instagram", account_url)
        post = validate_social_url("instagram", post_url)
        token = os.environ.get("META_GRAPH_ACCESS_TOKEN", "").strip()
        source_user_id = os.environ.get("META_IG_USER_ID", "").strip()
        if not token or not source_user_id:
            raise CollectorUnavailable(
                "Instagram Business Discovery needs META_GRAPH_ACCESS_TOKEN and "
                "META_IG_USER_ID for an Instagram professional account connected to your Meta app."
            )
        if not source_user_id.isdigit():
            raise CollectorError("META_IG_USER_ID must be a numeric Instagram professional account ID.")

        username = normalize_username(account_name)
        if not username and account:
            path_parts = [part for part in account.path.split("/") if part]
            if path_parts and path_parts[0].lower() not in {"p", "reel", "reels", "tv"}:
                username = path_parts[0].lstrip("@")
        if not username:
            raise CollectorError("Enter the competitor's public Instagram username.")
        if not re.fullmatch(r"[A-Za-z0-9._]{1,30}", username):
            raise CollectorError("Enter a valid Instagram username without @ or URL text.")

        version = os.environ.get("META_GRAPH_VERSION", "v27.0").strip()
        if not re.fullmatch(r"v\d+\.\d+", version):
            raise CollectorError("META_GRAPH_VERSION must look like v27.0.")
        fields = (
            f"business_discovery.username({username})"
            "{username,media.limit(100){id,caption,permalink,timestamp,like_count,comments_count,view_count}}"
        )
        payload = api_json(
            f"https://graph.facebook.com/{version}/{source_user_id}?"
            + urlencode({"fields": fields}),
            headers={"Authorization": f"Bearer {token}"},
            provider="Meta Instagram Business Discovery API",
        )
        discovery = payload.get("business_discovery") or {}
        media = (discovery.get("media") or {}).get("data", [])
        exact_url = _canonical_url(post_url) if post_url else None
        selected = [
            item for item in media
            if not exact_url or _canonical_url(item.get("permalink")) == exact_url
        ][:limit]

        batch = CollectionBatch(warnings=[
            "Meta Business Discovery provides public professional-account post metadata and aggregate comment counts; it does not return competitor comment text."
        ])
        for item in selected:
            media_id = str(item.get("id") or "")
            permalink = item.get("permalink") or post_url or ""
            if not media_id or not permalink:
                batch.warnings.append("Meta returned a media item without an ID or permalink; it was skipped.")
                continue
            batch.posts.append(PublicPost(
                external_id=media_id,
                post_url=permalink,
                account_name=discovery.get("username") or username,
                caption=item.get("caption"),
                published_at=item.get("timestamp"),
                likes=optional_int(item.get("like_count")),
                shares=None,
                views=optional_int(item.get("view_count")),
                comment_count=optional_int(item.get("comments_count")),
            ))
        if not batch.posts and post_url:
            batch.warnings.append(
                "The exact post was not included in recent Business Discovery media."
            )
        return batch


def _canonical_url(value):
    return (value or "").split("?", 1)[0].rstrip("/").lower()
