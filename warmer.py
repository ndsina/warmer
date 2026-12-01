#!/usr/bin/env python3
"""
Sitemap cache warmer.

Origin idea: https://gist.github.com/hn-support/bc7cc401e3603a848a4dec4b18f3a78d

Examples:
  ./warmer.py --threads 4 --file /data/web/public/sitemap.xml -v
  ./warmer.py -u https://site.com/sitemap.xml -t 8 -v
  ./warmer.py -u https://prod.example/sitemap.xml -d https://prod.example -n https://stage.example \\
      --user stage --password secret --exclude-regex '/admin|/cart' --rate 5 --json-report report.json -v
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Optional, Set, Tuple

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

DEFAULT_UA = "SitemapCacheWarmer/1.2"
LOC_TAG = "loc"
SITEMAP_TAG = "sitemap"


class RateLimiter:
    """Simple global rate limiter: max `rate` starts per second across threads."""

    def __init__(self, rate: float) -> None:
        self._rate = rate
        self._lock = threading.Lock()
        self._next = 0.0
        self._min_interval = (1.0 / rate) if rate > 0 else 0.0

    def wait(self) -> None:
        if self._rate <= 0:
            return
        with self._lock:
            now = time.monotonic()
            if now < self._next:
                delay = self._next - now
                self._next += self._min_interval
            else:
                delay = 0.0
                self._next = now + self._min_interval
        if delay > 0:
            time.sleep(delay)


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
        "--exclude-regex",
        action="append",
        default=[],
        metavar="PATTERN",
        help="Skip URLs matching regex (repeatable)",
    )
    parser.add_argument(
        "--header",
        action="append",
        default=[],
        metavar="Name:Value",
        help="Extra request header (repeatable), e.g. --header 'X-Debug: 1'",
    )
    parser.add_argument(
        "--user",
        help="HTTP Basic auth username",
    )
    parser.add_argument(
        "--password",
        default="",
        help="HTTP Basic auth password",
    )
    parser.add_argument(
        "--rate",
        type=float,
        default=0.0,
        metavar="RPS",
        help="Max requests per second across all threads (0 = unlimited)",
    )
    parser.add_argument(
        "--json-report",
        metavar="FILE",
        help="Write machine-readable JSON report to FILE",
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
    if args.rate < 0:
        parser.error("--rate must be >= 0")
    if args.password and not args.user:
        parser.error("--password requires --user")

    args.extra_headers = _parse_headers(args.header, parser)
    args.exclude_patterns = _compile_patterns(args.exclude_regex, parser)
    return args


def _parse_headers(items: List[str], parser: argparse.ArgumentParser) -> Dict[str, str]:
    headers: Dict[str, str] = {}
    for raw in items:
        if ":" not in raw:
            parser.error("Invalid --header %r (expected Name:Value)" % raw)
        name, value = raw.split(":", 1)
        name = name.strip()
        if not name:
            parser.error("Invalid --header %r (empty name)" % raw)
        headers[name] = value.strip()
    return headers


def _compile_patterns(patterns: List[str], parser: argparse.ArgumentParser) -> List[re.Pattern]:
    compiled: List[re.Pattern] = []
    for p in patterns:
        try:
            compiled.append(re.compile(p))
        except re.error as exc:
            parser.error("Invalid --exclude-regex %r: %s" % (p, exc))
    return compiled


def _local_name(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[-1]
    return tag


def _fetch_bytes(url: str, timeout: float, insecure: bool) -> bytes:
    session = requests.Session()
    session.headers.update(
        {"User-Agent": "Mozilla/5.0 (compatible; SitemapCacheWarmer/1.2)"}
    )
    r = session.get(url, timeout=timeout, verify=not insecure)
    r.raise_for_status()
    return r.content


def _parse_locs(xml_bytes: bytes) -> Tuple[List[str], bool]:
    root = ET.fromstring(xml_bytes)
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
    seen_sitemaps: Set[str] = set()
    page_urls: List[str] = []
    queue: List[Tuple[str, int, bool]] = []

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

    out: List[str] = []
    seen: Set[str] = set()
    for u in page_urls:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def filter_urls(urls: List[str], patterns: List[re.Pattern]) -> Tuple[List[str], int]:
    if not patterns:
        return urls, 0
    kept: List[str] = []
    skipped = 0
    for u in urls:
        if any(p.search(u) for p in patterns):
            skipped += 1
            continue
        kept.append(u)
    return kept, skipped


def build_session(
    timeout: float,
    insecure: bool,
    headers: Dict[str, str],
    user: Optional[str],
    password: str,
) -> requests.Session:
    session = requests.Session()
    session.headers.update({"User-Agent": DEFAULT_UA})
    session.headers.update(headers)
    if user is not None:
        session.auth = (user, password)
    retries = Retry(
        total=2,
        backoff_factor=0.3,
        status_forcelist=(502, 503, 504),
        allowed_methods=frozenset(["GET", "HEAD"]),
    )
    adapter = HTTPAdapter(max_retries=retries, pool_connections=32, pool_maxsize=32)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    session.verify = not insecure
    return session


def crawl_url(
    session: requests.Session,
    url: str,
    timeout: float,
    limiter: RateLimiter,
    lock: threading.Lock,
    f_404,
    f_ok,
    progress: dict,
    verbose: bool,
) -> dict:
    limiter.wait()
    t0 = time.monotonic()
    status = 0
    err = None
    ok = False
    try:
        resp = session.get(url, timeout=timeout, allow_redirects=True)
        status = resp.status_code
        ok = resp.ok
    except requests.RequestException as exc:
        err = str(exc)
        status = 0
        ok = False
    elapsed_ms = int((time.monotonic() - t0) * 1000)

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

    return {
        "url": url,
        "status": status,
        "ok": ok,
        "error": err,
        "time_ms": elapsed_ms,
    }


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

    urls, skipped = filter_urls(urls, args.exclude_patterns)

    if args.limit and args.limit > 0:
        urls = urls[: args.limit]

    if not urls:
        print("No URLs left to crawl after filters.", file=sys.stderr)
        return 1

    if args.verbose:
        print(
            "Crawling %s urls with %s threads (skipped by exclude: %s, rate: %s rps)\n[Please Wait!]"
            % (
                len(urls),
                args.threads,
                skipped,
                args.rate if args.rate > 0 else "unlimited",
            ),
            file=sys.stderr,
        )
        print("=" * 50, file=sys.stderr)

    lock = threading.Lock()
    progress = {"done": 0, "total": len(urls)}
    limiter = RateLimiter(args.rate)
    session = build_session(
        args.timeout,
        args.insecure,
        args.extra_headers,
        args.user,
        args.password,
    )

    results: List[dict] = []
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
                limiter,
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
                results.append(
                    {
                        "url": None,
                        "status": 0,
                        "ok": False,
                        "error": str(exc),
                        "time_ms": 0,
                    }
                )
                if args.verbose:
                    print("\nWorker error: %s" % exc, file=sys.stderr)
                continue
            results.append(item)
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

    elapsed = time.time() - t0
    elapsed_s = format(elapsed, ".4f")
    print(
        "Done in %ss — ok=%s 404=%s other_fail=%s skipped=%s total=%s"
        % (elapsed_s, stats["ok"], stats["404"], stats["other"], skipped, len(urls))
    )
    print("404 list: %s" % args.output)
    print("Other statuses: %s" % args.output_ok)

    if args.json_report:
        report = {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "elapsed_sec": round(elapsed, 4),
            "threads": args.threads,
            "rate_rps": args.rate,
            "skipped_exclude": skipped,
            "stats": {
                "ok": stats["ok"],
                "404": stats["404"],
                "other_fail": stats["other"],
                "total": len(urls),
            },
            "results": sorted(
                results,
                key=lambda r: (r.get("url") is None, r.get("url") or ""),
            ),
        }
        with open(args.json_report, "w", encoding="utf-8") as jf:
            json.dump(report, jf, ensure_ascii=False, indent=2)
        print("JSON report: %s" % args.json_report)

    return 1 if stats["err"] else 0


if __name__ == "__main__":
    sys.exit(main())
