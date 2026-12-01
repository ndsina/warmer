#!/usr/bin/env python3
"""
Sitemap cache warmer.

Origin idea: https://gist.github.com/hn-support/bc7cc401e3603a848a4dec4b18f3a78d

Examples:
  ./warmer.py --threads 4 --file /data/web/public/sitemap.xml -v
  ./warmer.py --threads 4 --url https://site.com/sitemap.xml -v
  ./warmer.py -u https://old.example/sitemap.xml -d https://old.example -n https://new.example -t 8
"""
from __future__ import annotations

import argparse
import os
import sys
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List, Optional, Set

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

DEFAULT_UA = "SitemapCacheWarmer/1.1"
LOC_TAG = "loc"
SITEMAP_TAG = "sitemap"


def parse_options() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Warm caches by crawling URLs from sitemap.xml (file or URL)."
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("-f", "--file", help="Path to local sitemap.xml")
    group.add_argument("-u", "--url", help="Sitemap URL")
    parser.add_argument(
        "-d",
        "--oldDomain",
        help="Substring/domain to replace in each URL (requires --newDomain)",
    )
    parser.add_argument(
        "-n",
        "--newDomain",
        help="Replacement for --oldDomain",
    )
    parser.add_argument(
        "-t",
        "--threads",
        type=int,
        default=10,
        help="Worker threads (default: 10)",
    )
    parser.add_argument(
        "-o",
        "--output",
        default="404.txt",
        help="File for 404 URLs (default: 404.txt)",
    )
    parser.add_argument(
        "--output-ok",
        default="status-ok.txt",
        help="File for non-404 responses (default: status-ok.txt)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="Per-request timeout seconds (default: 30)",
    )
    parser.add_argument(
        "--insecure",
        action="store_true",
        help="Disable TLS certificate verification",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Crawl at most N URLs (0 = all)",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Progress on stderr",
    )
    args = parser.parse_args()

    if args.file and not os.path.isfile(args.file):
        parser.error("Could not find sitemap file %s" % args.file)
    if bool(args.oldDomain) ^ bool(args.newDomain):
        parser.error("Use both --oldDomain and --newDomain together, or neither")
    if args.threads < 1:
        parser.error("--threads must be >= 1")
    return args


def _local_name(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[-1]
    return tag


def _fetch_bytes(url: str, timeout: float, insecure: bool) -> bytes:
    # Lightweight fetch for sitemap XML (no session needed)
    session = requests.Session()
    session.headers.update({"User-Agent": "Mozilla/5.0 (compatible; SitemapCacheWarmer/1.1)"})
    r = session.get(url, timeout=timeout, verify=not insecure)
    r.raise_for_status()
    return r.content


def _parse_locs(xml_bytes: bytes) -> tuple[List[str], bool]:
    """Return (loc_urls, is_sitemap_index)."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        # Fallback: naive regex-free strip via utf-8 best effort text search is worse;
        # re-raise to caller with context
        raise

    locs: List[str] = []
    has_sitemap_child = False
    for el in root.iter():
        name = _local_name(el.tag)
        if name == SITEMAP_TAG:
            has_sitemap_child = True
        if name == LOC_TAG and el.text:
            locs.append(el.text.strip())
    return locs, has_sitemap_child


def _load_xml_from_file(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


def collect_urls(
    *,
    file: Optional[str],
    url: Optional[str],
    timeout: float,
    insecure: bool,
    max_depth: int = 3,
) -> List[str]:
    """
    Collect page URLs from a sitemap or sitemap index.
    Nested indexes are followed up to max_depth.
    """
    seen_sitemaps: Set[str] = set()
    page_urls: List[str] = []
    queue: List[tuple[str, int, bool]] = []  # (ref, depth, is_file)

    if file:
        queue.append((file, 0, True))
    else:
        assert url
        queue.append((url, 0, False))

    while queue:
        ref, depth, is_file = queue.pop(0)
        key = ("file:" + ref) if is_file else ref
        if key in seen_sitemaps:
            continue
        seen_sitemaps.add(key)

        try:
            raw = _load_xml_from_file(ref) if is_file else _fetch_bytes(ref, timeout, insecure)
            locs, is_index = _parse_locs(raw)
        except Exception as exc:
            print("Warning: skip sitemap %s: %s" % (ref, exc), file=sys.stderr)
            continue

        if is_index and depth < max_depth:
            for loc in locs:
                if loc not in seen_sitemaps:
                    queue.append((loc, depth + 1, False))
        else:
            page_urls.extend(locs)

    # de-dupe preserving order
    out: List[str] = []
    seen: Set[str] = set()
    for u in page_urls:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def build_session(timeout: float, insecure: bool) -> requests.Session:
    session = requests.Session()
    session.headers.update({"User-Agent": DEFAULT_UA})
    retries = Retry(
        total=2,
        backoff_factor=0.3,
        status_forcelist=(502, 503, 504),
        allowed_methods=frozenset(["GET", "HEAD"]),
    )
    adapter = HTTPAdapter(max_retries=retries, pool_connections=20, pool_maxsize=20)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    session.verify = not insecure
    # store default timeout on session via wrapper pattern in crawl
    session.request_timeout = timeout  # type: ignore[attr-defined]
    return session


def crawl_url(
    session: requests.Session,
    url: str,
    timeout: float,
    lock: threading.Lock,
    f_404,
    f_ok,
    progress: dict,
    verbose: bool,
) -> dict:
    status = 0
    err = None
    try:
        resp = session.get(url, timeout=timeout, allow_redirects=True)
        status = resp.status_code
        ok = resp.ok
    except requests.RequestException as exc:
        ok = False
        err = str(exc)
        status = 0

    with lock:
        if status == 404:
            f_404.write("404: %s\n" % url)
            f_404.flush()
        elif status:
            f_ok.write("%s: %s\n" % (status, url))
            f_ok.flush()
        else:
            f_ok.write("ERR: %s (%s)\n" % (url, err or "unknown"))
            f_ok.flush()

        progress["done"] += 1
        if verbose:
            done = progress["done"]
            total = progress["total"]
            pct = (done * 100 // total) if total else 100
            sys.stderr.write("%s/%s (%s%%)\r" % (done, total, pct))
            sys.stderr.flush()

    return {"url": url, "status": status, "ok": ok, "error": err}


def main() -> int:
    args = parse_options()
    t0 = time.time()

    urls = collect_urls(
        file=args.file,
        url=args.url,
        timeout=args.timeout,
        insecure=args.insecure,
    )

    if args.oldDomain and args.newDomain:
        urls = [u.replace(args.oldDomain, args.newDomain) for u in urls]

    if args.limit and args.limit > 0:
        urls = urls[: args.limit]

    if not urls:
        print("No URLs found in sitemap.", file=sys.stderr)
        return 1

    if args.verbose:
        print(
            "Crawling %s urls with %s threads\n[Please Wait!]"
            % (len(urls), args.threads),
            file=sys.stderr,
        )
        print("=" * 50, file=sys.stderr)

    lock = threading.Lock()
    progress = {"done": 0, "total": len(urls)}
    session = build_session(args.timeout, args.insecure)

    stats = {"ok": 0, "err": 0, "404": 0, "other": 0}

    with open(args.output, "w", encoding="utf-8") as f_404, open(
        args.output_ok, "w", encoding="utf-8"
    ) as f_ok, ThreadPoolExecutor(max_workers=args.threads) as pool:
        futures = [
            pool.submit(
                crawl_url,
                session,
                url,
                args.timeout,
                lock,
                f_404,
                f_ok,
                progress,
                args.verbose,
            )
            for url in urls
        ]
        for fut in as_completed(futures):
            try:
                item = fut.result()
            except Exception as exc:
                stats["err"] += 1
                if args.verbose:
                    print("\nWorker error: %s" % exc, file=sys.stderr)
                continue
            if item["status"] == 404:
                stats["404"] += 1
                stats["err"] += 1
            elif item["ok"]:
                stats["ok"] += 1
            else:
                stats["other"] += 1
                stats["err"] += 1

    if args.verbose:
        sys.stderr.write("\n")

    elapsed = format(time.time() - t0, ".4f")
    print(
        "Done in %ss — ok=%s 404=%s other_fail=%s total=%s"
        % (elapsed, stats["ok"], stats["404"], stats["other"], len(urls))
    )
    print("404 list: %s" % args.output)
    print("Other statuses: %s" % args.output_ok)
    return 1 if stats["err"] else 0


if __name__ == "__main__":
    sys.exit(main())
