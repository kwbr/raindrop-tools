#!/usr/bin/env python3
"""Delete old bookmarks from a Raindrop collection.

Designed for periodic cleanup of stale items, especially untagged bookmarks.

Required env vars:
  RAINDROP_TOKEN              Personal access token for Raindrop API.

Examples:
  # Delete links older than 90 days (default: includes tagged)
  python3 raindrop_cleanup.py --collection "Inbox" --older-than-days 90

  # Preview only (no deletes)
  python3 raindrop_cleanup.py --collection "Inbox" --older-than-days 90 --dry-run

  # Restrict to untagged links only
  python3 raindrop_cleanup.py --collection "Inbox" --older-than-days 90 --untagged-only

  # Cap removals per run
  python3 raindrop_cleanup.py --collection "Inbox" --older-than-days 90 --limit 25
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
    request_timeout_seconds: float = 30.0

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
            with urllib.request.urlopen(req, timeout=self.request_timeout_seconds) as res:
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

    def delete_raindrop(self, raindrop_id: int) -> None:
        self._request("DELETE", f"/raindrop/{raindrop_id}")


def parse_created(value: str) -> dt.datetime:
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
        f"Collection '{raw}' not found. Tip: use --collection -1 for Unsorted or 0 for All bookmarks. "
        f"Available collections: {available}"
    )


def collect_old_items(
    client: RaindropClient,
    collection_id: int,
    cutoff: dt.datetime,
    untagged_only: bool,
    limit: Optional[int],
    max_pages: int,
) -> List[Dict[str, Any]]:
    items_to_delete: List[Dict[str, Any]] = []
    page = 0
    skipped_other_collections = 0
    seen_page_signatures = set()

    while page < max_pages:
        page_items = client.list_raindrops(collection_id, page=page, per_page=50, sort="created")
        if not page_items:
            break

        # Guard against API pagination quirks returning the same page repeatedly.
        first_id = page_items[0].get("_id")
        last_id = page_items[-1].get("_id")
        signature = (len(page_items), first_id, last_id)
        if signature in seen_page_signatures:
            print(
                f"warning: repeated page signature at page={page}; stopping scan early",
                file=sys.stderr,
            )
            break
        seen_page_signatures.add(signature)

        if page > 0 and page % 20 == 0:
            print(
                f"scan progress: page={page}, matched={len(items_to_delete)}",
                file=sys.stderr,
            )

        for item in page_items:
            # Safety guard: for special/system ids, API can return items
            # outside the requested collection. Never delete cross-collection items.
            item_collection_id = item.get("collection", {}).get("$id")
            if item_collection_id is not None and int(item_collection_id) != collection_id:
                skipped_other_collections += 1
                continue

            created_raw = item.get("created")
            if not created_raw:
                continue

            try:
                created = parse_created(created_raw)
            except ValueError:
                continue

            if created > cutoff:
                continue

            if untagged_only and item.get("tags"):
                continue

            items_to_delete.append(item)
            if limit is not None and len(items_to_delete) >= limit:
                return items_to_delete

        if len(page_items) < 50:
            break

        page += 1

    if skipped_other_collections:
        print(
            f"safety: skipped {skipped_other_collections} item(s) from other collections",
            file=sys.stderr,
        )

    if page >= max_pages:
        raise ValueError(
            f"Reached --max-pages={max_pages} while scanning collection {collection_id}. "
            "Use --limit for smaller batches, or raise --max-pages if expected."
        )

    return items_to_delete


def parse_args(argv: Iterable[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Delete old bookmarks from a Raindrop collection."
    )
    parser.add_argument(
        "--collection",
        required=True,
        help="Collection id or exact title",
    )
    parser.add_argument(
        "--older-than-days",
        type=int,
        default=90,
        help="Delete items created at least this many days ago (default: 90)",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--untagged-only",
        dest="untagged_only",
        action="store_true",
        help="Delete only items that have no tags",
    )
    group.add_argument(
        "--include-tagged",
        dest="untagged_only",
        action="store_false",
        help="Delete old items regardless of tag status (default)",
    )
    parser.set_defaults(untagged_only=False)
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Optional max number of deletions this run",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=5000,
        help="Safety cap for scan pagination (default: 5000)",
    )
    parser.add_argument(
        "--request-timeout",
        type=float,
        default=30.0,
        help="HTTP request timeout in seconds (default: 30)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be deleted without changing anything",
    )
    return parser.parse_args(list(argv))


def main(argv: Iterable[str]) -> int:
    args = parse_args(argv)

    token = os.getenv("RAINDROP_TOKEN")
    if not token:
        print("Error: RAINDROP_TOKEN environment variable is required.", file=sys.stderr)
        return 2

    if args.older_than_days <= 0:
        print("Error: --older-than-days must be > 0", file=sys.stderr)
        return 2

    if args.limit is not None and args.limit <= 0:
        print("Error: --limit must be > 0", file=sys.stderr)
        return 2

    if args.max_pages <= 0:
        print("Error: --max-pages must be > 0", file=sys.stderr)
        return 2

    if args.request_timeout <= 0:
        print("Error: --request-timeout must be > 0", file=sys.stderr)
        return 2

    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=args.older_than_days)
    client = RaindropClient(token=token, request_timeout_seconds=args.request_timeout)

    try:
        collection_id = resolve_collection_id(client, str(args.collection))
        print(
            f"Scanning collection {collection_id} for items older than {args.older_than_days} days...",
            file=sys.stderr,
        )
        items_to_delete = collect_old_items(
            client=client,
            collection_id=collection_id,
            cutoff=cutoff,
            untagged_only=args.untagged_only,
            limit=args.limit,
            max_pages=args.max_pages,
        )
    except (RaindropApiError, ValueError) as e:
        print(f"Error preparing cleanup: {e}", file=sys.stderr)
        return 1

    if not items_to_delete:
        print("No matching bookmarks found. Nothing to delete.")
        return 0

    print(
        f"Found {len(items_to_delete)} bookmark(s) to delete in collection {collection_id} "
        f"(older than {args.older_than_days} days, "
        f"{'untagged only' if args.untagged_only else 'including tagged'})."
    )

    deleted = 0
    for item in items_to_delete:
        rid = item.get("_id")
        title = item.get("title") or item.get("link") or "(untitled)"
        created = item.get("created", "unknown-date")

        if not rid:
            print(f"skip unknown-id: {title}", file=sys.stderr)
            continue

        if args.dry_run:
            print(f"[dry-run] would delete {rid}: {title} ({created})")
            continue

        try:
            client.delete_raindrop(int(rid))
            deleted += 1
            print(f"deleted {rid}: {title} ({created})")
        except (RaindropApiError, TypeError, ValueError) as e:
            print(f"failed {rid}: {title} -> {e}", file=sys.stderr)

    if args.dry_run:
        print("Dry run complete.")
    else:
        print(f"Done. Deleted {deleted}/{len(items_to_delete)} bookmark(s).")

    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
