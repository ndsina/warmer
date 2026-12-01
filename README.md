# warmer

Simple sitemap-based **cache warmer** in Python.

Crawls all `<loc>` URLs from a `sitemap.xml` (file or URL), including nested sitemap indexes, and hits them over HTTP(S) to warm reverse-proxy/CDN/application caches.

## Install

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
chmod +x warmer.py
```

## Usage

```bash
# local sitemap
./warmer.py -f /var/www/site/sitemap.xml -t 8 -v

# remote sitemap
./warmer.py -u https://example.com/sitemap.xml -t 10 -v

# replace domain in URLs (e.g. prod sitemap → staging host)
./warmer.py -u https://prod.example/sitemap.xml \
  -d https://prod.example -n https://stage.example -t 6 -v

# limit / timeout / skip TLS verify
./warmer.py -u https://example.com/sitemap.xml --limit 100 --timeout 20 --insecure -v
```

### Options

| Flag | Description |
|------|-------------|
| `-f` / `--file` | Local sitemap path |
| `-u` / `--url` | Sitemap URL |
| `-d` / `--oldDomain` | Replace this substring in URLs (needs `-n`) |
| `-n` / `--newDomain` | Replacement value |
| `-t` / `--threads` | Workers (default 10) |
| `-o` / `--output` | 404 list file (default `404.txt`) |
| `--output-ok` | Non-404 / errors log (default `status-ok.txt`) |
| `--timeout` | Request timeout seconds (default 30) |
| `--insecure` | Disable SSL verification |
| `--limit N` | Only first N URLs |
| `-v` | Progress on stderr |

## Output

- `404.txt` — URLs that returned HTTP 404
- `status-ok.txt` — other status codes and network errors (`ERR: ...`)
- Exit code `0` if no failures, `1` if any 4xx/5xx/network error

## Notes

- Sitemap indexes are followed recursively (depth limit 3).
- XML namespaces are handled via local tag names (`loc`, `sitemap`).
- Concurrent writes to result files are serialized with a lock.
- Response bodies are not kept in memory.
