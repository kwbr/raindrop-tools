#!/usr/bin/env python3
"""Refresh old bookmarks into a Daily Review collection via clone+delete.

This script is designed to run once per day (cron, launchd, GitHub Actions, etc.).

Required env vars:
  RAINDROP_TOKEN              Personal access token for Raindrop API.

Source/target resolution:
  --source and --target accept either a numeric collection id or an exact collection title.

Examples:
  python scripts/raindrop_daily_review.py \
    --source "Very Old" \
    --target "Daily Review" \
    --count 10 \
    --older-than-days 365

  RAINDROP_TOKEN=... python scripts/raindrop_daily_review.py --source 123 --target 456 --dry-run
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional

API_BASE = "https://api.raindrop.io/rest/v1"


class RaindropApiError(RuntimeError):
    pass


@dataclass
class RaindropClient:
    token: str

    def _request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        body: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        query = f"?{urllib.parse.urlencode(params)}" if params else ""
        url = f"{API_BASE}{path}{query}"
        payload = None
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
        }
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url=url, method=method, headers=headers, data=payload)
        try:
            with urllib.request.urlopen(req) as res:
                data = res.read().decode("utf-8")
                return json.loads(data) if data else {}
        except urllib.error.HTTPError as e:
            details = e.read().decode("utf-8", errors="replace")
            raise RaindropApiError(f"{method} {path} failed ({e.code}): {details}") from e
        except urllib.error.URLError as e:
            raise RaindropApiError(f"{method} {path} failed: {e.reason}") from e

    def list_collections(self) -> List[Dict[str, Any]]:
        res = self._request("GET", "/collections")
        return list(res.get("items", []))

    def list_raindrops(
        self,
        collection_id: int,
        page: int = 0,
        per_page: int = 50,
        sort: str = "created",
    ) -> List[Dict[str, Any]]:
        res = self._request(
            "GET",
            f"/raindrops/{collection_id}",
            params={
                "page": page,
                "perpage": per_page,
                "sort": sort,
            },
        )
        return list(res.get("items", []))

    def create_raindrop(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self._request("POST", "/raindrop", body=payload)

    def delete_raindrop(self, raindrop_id: int) -> None:
        self._request("DELETE", f"/raindrop/{raindrop_id}")


def parse_created(value: str) -> dt.datetime:
    # Raindrop dates are ISO8601, often with trailing Z.
    iso = value.replace("Z", "+00:00")
    return dt.datetime.fromisoformat(iso)


def resolve_collection_id(client: RaindropClient, value: str) -> int:
    raw = str(value).strip()
    lowered = raw.lower()

    # Raindrop special/system collection aliases.
    if lowered in {"unsorted", "-1"}:
        return -1
    if lowered in {"all", "all bookmarks", "0"}:
        return 0

    if raw.lstrip("-").isdigit():
        return int(raw)

    collections = client.list_collections()

    # Prefer exact title match first.
    exact_matches = [c for c in collections if c.get("title") == raw]
    if len(exact_matches) == 1:
        return int(exact_matches[0]["_id"])
    if len(exact_matches) > 1:
        ids = ", ".join(str(c.get("_id")) for c in exact_matches)
        raise ValueError(
            f"Collection title '{raw}' is ambiguous. Matching ids: {ids}. Use numeric id instead."
        )

    # Fallback: case-insensitive title match.
    ci_matches = [
        c for c in collections if str(c.get("title", "")).strip().lower() == lowered
    ]
    if len(ci_matches) == 1:
        return int(ci_matches[0]["_id"])
    if len(ci_matches) > 1:
        ids = ", ".join(str(c.get("_id")) for c in ci_matches)
        raise ValueError(
            f"Collection title '{raw}' is ambiguous (case-insensitive). Matching ids: {ids}. "
            "Use numeric id instead."
        )

    available = ", ".join(sorted({c.get("title", "<untitled>") for c in collections}))
    raise ValueError(
        f"Collection '{raw}' not found. Tip: use collection id -1 for Unsorted or 0 for All bookmarks. "
        f"Available collections: {available}"
    )


def count_raindrops_up_to(client: RaindropClient, collection_id: int, limit: int) -> int:
    """Count items in a collection, stopping once `limit` is reached."""
    if limit <= 0:
        return 0

    seen = 0
    page = 0

    while seen < limit:
        per_page = min(50, limit - seen)
        items = client.list_raindrops(collection_id, page=page, per_page=per_page, sort="-created")
        if not items:
            break
        seen += len(items)
        if len(items) < per_page:
            break
        page += 1

    return seen


def collect_candidates(
    client: RaindropClient,
    source_id: int,
    max_count: int,
    older_than_days: Optional[int],
) -> List[Dict[str, Any]]:
    cutoff: Optional[dt.datetime] = None
    if older_than_days is not None:
        cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=older_than_days)

    candidates: List[Dict[str, Any]] = []
    page = 0
    stop_scan = False

    while len(candidates) < max_count and not stop_scan:
        items = client.list_raindrops(source_id, page=page, per_page=50, sort="created")
        if not items:
            break

        for item in items:
            created_raw = item.get("created")
            if not created_raw:
                continue

            try:
                created = parse_created(created_raw)
            except ValueError:
                continue

            if cutoff is not None and created > cutoff:
                # We query oldest-first; once we cross cutoff, later pages are newer.
                stop_scan = True
                break

            candidates.append(item)
            if len(candidates) >= max_count:
                break

        page += 1

    # Safety: sort locally in case API sort differs.
    candidates.sort(key=lambda i: parse_created(i.get("created", "9999-12-31T00:00:00+00:00")))
    return candidates[:max_count]


def build_review_stamp(created: str, run_date: str) -> str:
    return f"[Daily Review {run_date}; original created: {created}]"


def build_wayback_url(link: str) -> str:
    # Wayback expects the original URL in plain form here, not percent-encoded.
    cleaned = (link or "").strip()
    if cleaned and not cleaned.startswith(("http://", "https://")):
        cleaned = f"https://{cleaned}"
    return f"https://web.archive.org/web/*/{cleaned}"


def parse_args(argv: Iterable[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Move oldest bookmarks from one Raindrop collection into another."
    )
    parser.add_argument("--source", required=True, help="Source collection id or exact title")
    parser.add_argument("--target", required=True, help="Target collection id or exact title")
    parser.add_argument(
        "--count",
        type=int,
        default=10,
        help="Max number of bookmarks allowed in target collection",
    )
    parser.add_argument(
        "--older-than-days",
        type=int,
        default=None,
        help="Only move bookmarks created at least this many days ago",
    )
    parser.add_argument(
        "--stamp-field",
        choices=["note", "title"],
        default="note",
        help="Where to append the Daily Review date stamp on cloned bookmarks",
    )
    parser.add_argument(
        "--archive-link-field",
        choices=["none", "note", "title"],
        default="note",
        help="Where to add a Wayback Machine link for each cloned bookmark",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be cloned+deleted without changing anything",
    )
    return parser.parse_args(list(argv))


def main(argv: Iterable[str]) -> int:
    args = parse_args(argv)

    token = os.getenv("RAINDROP_TOKEN")
    if not token:
        print("Error: RAINDROP_TOKEN environment variable is required.", file=sys.stderr)
        return 2

    if args.count <= 0:
        print("Error: --count must be > 0", file=sys.stderr)
        return 2

    client = RaindropClient(token=token)

    try:
        source_id = resolve_collection_id(client, str(args.source))
        target_id = resolve_collection_id(client, str(args.target))
    except (RaindropApiError, ValueError) as e:
        print(f"Error resolving collections: {e}", file=sys.stderr)
        return 1

    if source_id == target_id:
        print("Error: source and target collections are the same.", file=sys.stderr)
        return 2

    try:
        existing_count = count_raindrops_up_to(client, target_id, args.count)
        remaining_slots = args.count - existing_count

        if remaining_slots <= 0:
            print(
                f"Target collection already has {existing_count} items (max {args.count}). Skipping move."
            )
            return 0

        candidates = collect_candidates(
            client,
            source_id=source_id,
            max_count=remaining_slots,
            older_than_days=args.older_than_days,
        )
    except RaindropApiError as e:
        print(f"Error fetching raindrops: {e}", file=sys.stderr)
        return 1

    if not candidates:
        print("No matching bookmarks found. Nothing to move.")
        return 0

    print(f"Found {len(candidates)} bookmarks to refresh from {source_id} -> {target_id}.")

    run_date = dt.datetime.now(dt.timezone.utc).date().isoformat()
    refreshed = 0
    cloned_only = 0

    for item in candidates:
        rid = item.get("_id")
        title = item.get("title") or item.get("link") or "(untitled)"
        created = item.get("created", "unknown-date")
        link = (item.get("link") or "").strip()

        if not rid:
            print(f"failed unknown-id: {title} -> missing _id", file=sys.stderr)
            continue

        print(f"candidate {rid}: {title} ({created})")

        if not link:
            print(f"failed {rid}: {title} -> missing link", file=sys.stderr)
            continue

        stamp = build_review_stamp(created=created, run_date=run_date)

        if args.dry_run:
            print(f"[dry-run] would clone+delete {rid}: {title}")
            continue

        try:
            new_title = title
            new_note = item.get("note") or ""
            if args.stamp_field == "title":
                new_title = f"{title} {stamp}"
            else:
                new_note = f"{new_note}\n\n{stamp}".strip()

            wayback_url = build_wayback_url(link)
            archive_line = f"Wayback: {wayback_url}"
            if args.archive_link_field == "title":
                new_title = f"{new_title} [{wayback_url}]"
            elif args.archive_link_field == "note":
                new_note = f"{new_note}\n\n{archive_line}".strip()

            payload: Dict[str, Any] = {
                "link": link,
                "title": new_title,
                "note": new_note,
                "collection": {"$id": target_id},
            }
            if item.get("tags"):
                payload["tags"] = item["tags"]

            created_item = client.create_raindrop(payload)
        except (RaindropApiError, TypeError, ValueError, KeyError) as e:
            print(f"failed {rid}: {title} -> clone failed: {e}", file=sys.stderr)
            continue

        try:
            client.delete_raindrop(int(rid))
            refreshed += 1
            print(f"cloned+deleted {rid}: {title}")
        except (RaindropApiError, TypeError, ValueError) as e:
            cloned_only += 1
            new_id = created_item.get("item", {}).get("_id")
            created_hint = f" (new clone id: {new_id})" if new_id else ""
            print(
                f"warning {rid}: cloned but source delete failed{created_hint} -> {e}",
                file=sys.stderr,
            )

    if args.dry_run:
        print("Dry run complete.")
    else:
        if cloned_only:
            print(
                f"Done. Refreshed {refreshed}/{len(candidates)} bookmarks; "
                f"{cloned_only} clone(s) need manual cleanup in source.",
                file=sys.stderr,
            )
        else:
            print(f"Done. Refreshed {refreshed}/{len(candidates)} bookmarks.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
