#!/usr/bin/env python3
"""Delete compile-cache objects older than --days from the sccache bucket.

sccache never rewrites an object it reads, so S3 cannot say when an entry
was last used, only when it was written. Age of write is what this prunes
by: an entry older than --days is deleted, and the next job that needs it
compiles it once and writes it again. Run it daily (a CronJob or a timer).

The bucket and key come from the environment, or from --env FILE (lines of
NAME=VALUE, as homelab-server writes ~/.config/garage/fswth-sccache.env):
SCCACHE_BUCKET, AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, and the endpoint
as SCCACHE_ENDPOINT or AWS_ENDPOINT_URL. The region is SCCACHE_REGION or
AWS_REGION (default garage). Requests are path-style and signed by curl
(--aws-sigv4); the key reaches curl on stdin, never on its command line.
"""

import argparse
import datetime
import os
import subprocess
import sys
import urllib.parse
import xml.etree.ElementTree as ET

S3 = "{http://s3.amazonaws.com/doc/2006-03-01/}"


def read_env(path):
    values = {}
    for line in open(path, encoding="utf-8").read().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            name, value = line.split("=", 1)
            values[name.strip()] = value.strip().strip('"')
    return values


def settings(environ):
    def first(*names, default=None):
        for name in names:
            if environ.get(name):
                return environ[name]
        if default is None:
            raise RuntimeError(f"set {' or '.join(names)}")
        return default

    return {
        "bucket": first("SCCACHE_BUCKET"),
        "endpoint": first("SCCACHE_ENDPOINT", "AWS_ENDPOINT_URL").rstrip("/"),
        "region": first("SCCACHE_REGION", "AWS_REGION", default="garage"),
        "key": first("AWS_ACCESS_KEY_ID"),
        "secret": first("AWS_SECRET_ACCESS_KEY"),
    }


def request(s3, method, path, query=""):
    config = f'user = "{s3["key"]}:{s3["secret"]}"\naws-sigv4 = "aws:amz:{s3["region"]}:s3"\n'
    url = f'{s3["endpoint"]}/{s3["bucket"]}{path}' + (f"?{query}" if query else "")
    done = subprocess.run(
        ["curl", "--fail", "--silent", "--show-error", "--config", "-", "-X", method, url],
        input=config.encode(),
        capture_output=True,
        timeout=300,
    )
    if done.returncode:
        raise RuntimeError(f"{method} {url}: {done.stderr.decode().strip()}")
    return done.stdout


def objects(s3):
    """(key, size, last modified) for every object, page by page."""
    token = None
    while True:
        query = "list-type=2&max-keys=1000"
        if token:
            query += "&continuation-token=" + urllib.parse.quote(token, safe="")
        page = ET.fromstring(request(s3, "GET", "/", query))
        for item in page.iter(f"{S3}Contents"):
            modified = item.findtext(f"{S3}LastModified").replace("Z", "+00:00")
            yield (
                item.findtext(f"{S3}Key"),
                int(item.findtext(f"{S3}Size")),
                datetime.datetime.fromisoformat(modified),
            )
        if page.findtext(f"{S3}IsTruncated") != "true":
            return
        token = page.findtext(f"{S3}NextContinuationToken")


def prune(s3, days, dry_run, now=None):
    now = now or datetime.datetime.now(datetime.timezone.utc)
    cutoff = now - datetime.timedelta(days=days)
    kept = removed = kept_bytes = removed_bytes = 0
    for key, size, modified in list(objects(s3)):
        if modified >= cutoff:
            kept, kept_bytes = kept + 1, kept_bytes + size
            continue
        if not dry_run:
            request(s3, "DELETE", "/" + urllib.parse.quote(key))
        removed, removed_bytes = removed + 1, removed_bytes + size
    verb = "would delete" if dry_run else "deleted"
    print(
        f"sccache-prune: {verb} {removed} objects ({removed_bytes >> 20} MiB) written before "
        f"{cutoff:%Y-%m-%d}; kept {kept} ({kept_bytes >> 20} MiB) in {s3['bucket']}"
    )
    return removed


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env", help="NAME=VALUE file with the bucket and key")
    parser.add_argument("--days", type=int, default=14)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    environ = dict(os.environ)
    if args.env:
        environ.update(read_env(args.env))
    prune(settings(environ), args.days, args.dry_run)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, ET.ParseError) as error:
        print(f"sccache-prune: {error}", file=sys.stderr)
        sys.exit(1)
