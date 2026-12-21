"""Clean-room HTTP 206 byte-range metadata and unseen-feature scanner for remote `.gdb` files.

Fetches the 512-byte header first, then fetches the complete pre-blob metadata
region (`0 .. blob_region_start`) so symbol tables are never truncated, and uses
the blob directory (`docs/spec.md` section 2.2) to fetch every live
administrative blob (`?|IPJ_*`, `__dbreg`, `Database Extension Objects`,
`__<n>`, `__dbmeta`) via coalesced HTTP 206 byte-range requests. Reassembles a
compact valid `.gdb` (full metadata + live admin blobs) and runs `pygdb`'s own
parsers and `pygdb.unseen` checks verbatim without downloading multi-gigabyte
survey data blobs.

For compact files (`<= --full-threshold`, default 4 MB), fetches the whole file
in a single request so data-blob headers (`check_blobs`) are also checked.

Larger files are only partly checked: no data blob is read, so a feature that
shows up only in a data blob's header cannot be found. Every result carries a
``coverage`` column saying how much was checked (``full``, ``admin_only`` or
``admin_incomplete``) and an ``admin_skipped`` column naming each
administrative blob that could not be fetched. An empty ``unseen_features`` on a
row that is not ``full`` means "nothing seen in the part that was checked", not
"nothing there".

Supports three subcommands:
- ``url``:  Probe one or more direct ``.gdb`` URLs and print structured results.
- ``csv``:  Enrich a CSV catalog of ``.gdb`` URLs in parallel and write a summary report.
- ``ckan``: Harvest ``.gdb`` resources from a CKAN portal (such as Queensland GSQ
            using its official ``download_url`` field) and optionally probe them.

Zero third-party dependencies beyond ``pygdb`` itself.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import json
import pathlib
import struct
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import warnings
from collections import Counter

import pygdb
from pygdb import gdb_reader, unseen

KNOWN_PROJ_METHOD_CODES = frozenset({1, 3, 11, 14})
DEFAULT_USER_AGENT = "pygdb-remote-scanner/2.0"
DIRECTORY_OFFSET = 280
# Caps on the administrative blobs fetched from a large file. The largest in
# the 118 sample files is 557 KB (and 4.03 MB for one file's whole set), so
# these leave a wide margin. The format itself allows up to 65,535 pages per
# blob (the directory's uint16 n_pages, docs/spec.md section 2.2).
MAX_ADMIN_BLOB_BYTES = 8_000_000
DEFAULT_MAX_ADMIN_BYTES = 16_000_000
SCAN_COLUMNS = [
    "scan_status",
    "actual_size_mb",
    "fetched_kb",
    "scanned_full",
    "coverage",
    "admin_skipped",
    "comp_level",
    "hdr_w4",
    "n_lines",
    "n_channels",
    "n_admin_blobs",
    "line_prefixes",
    "proj_method_codes",
    "proj_names",
    "datums",
    "has_dbmeta",
    "unseen_features",
    "wishlist_tags",
    "pygdb_unseen",
]


def _http_range(
    url: str, start: int, end_inclusive: int, timeout: float
) -> tuple[bytes, int | None]:
    """Fetch ``bytes=start-end_inclusive`` via HTTP Range; return ``(data, total_size)``."""
    req = urllib.request.Request(
        url,
        headers={
            "Range": f"bytes={start}-{end_inclusive}",
            "User-Agent": DEFAULT_USER_AGENT,
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = resp.read()
        content_range = resp.headers.get("Content-Range") or ""
        total_size = None
        if "/" in content_range:
            tail = content_range.rsplit("/", 1)[1].strip()
            if tail.isdigit():
                total_size = int(tail)
        if total_size is None:
            cl = resp.headers.get("Content-Length")
            if cl and cl.isdigit() and resp.status == 200:
                total_size = int(cl)
        return payload, total_size


def _coalesce_ranges(
    items: list[tuple[int, int, int, int]],
    *,
    max_gap: int = 65_536,
    max_span: int = 2_000_000,
) -> list[tuple[int, int, list[tuple[int, int, int, int]]]]:
    """Merge nearby ``(offset, length, slot, n_pages)`` admin-blob spans into
    fewer HTTP Range requests."""
    if not items:
        return []
    ordered = sorted(items, key=lambda x: x[0])
    groups: list[tuple[int, int, list[tuple[int, int, int, int]]]] = []
    g_start, first_len = ordered[0][0], ordered[0][1]
    g_end = g_start + first_len
    g_items = [ordered[0]]
    for item in ordered[1:]:
        off, length, _slot, _np = item
        end = off + length
        if off - g_end <= max_gap and end - g_start <= max_span:
            g_end = max(g_end, end)
            g_items.append(item)
        else:
            groups.append((g_start, g_end, g_items))
            g_start, g_end, g_items = off, end, [item]
    groups.append((g_start, g_end, g_items))
    return groups


def _fetch_admin_blobs_and_assemble(
    url: str,
    prefix: bytes,
    hf: dict[str, int | None],
    blob_start: int,
    total_size: int,
    *,
    max_admin_bytes: int,
    timeout: float,
) -> tuple[bytes, int, int, list[str]]:
    """Use the blob directory (`docs/spec.md` section 2.2) to Range-fetch all
    live administrative blobs and append them after ``prefix`` (updating their
    6-byte directory slots and header word 112 so every ``pygdb`` reader sees a
    consistent compact `.gdb`).

    Returns ``(assembled_bytes, n_admin_blobs_fetched, extra_bytes_fetched,
    skipped)``. ``skipped`` has one entry per live administrative blob that was
    not fetched (``"directory_unreadable"`` when the directory itself could not
    be read), so the caller can report an incomplete scan.
    """
    data_slots = hf.get("data_slots")
    blobs_max = hf.get("blobs_max")
    page_size = hf.get("page_size")
    if data_slots is None or blobs_max is None or not page_size or blobs_max <= 0:
        return prefix, 0, 0, ["directory_unreadable"]

    dir_start = DIRECTORY_OFFSET + 6 * data_slots
    dir_end = dir_start + 6 * blobs_max
    if dir_end > len(prefix):
        return prefix, 0, 0, ["directory_unreadable"]

    skipped: list[str] = []
    # Collect live admin blob spans from directory slots [data_slots, data_slots + blobs_max)
    spans: list[tuple[int, int, int, int]] = []
    for slot in range(blobs_max):
        word, n_pages = struct.unpack_from("<IH", prefix, dir_start + 6 * slot)
        if not (word & 0x80000000) or n_pages <= 0:
            continue
        rel_page = word & 0x3FFFFFFF
        off = blob_start + rel_page * page_size
        length = n_pages * page_size
        if off + length > total_size:
            skipped.append(f"past_end(slot {slot})")
            continue
        if length > MAX_ADMIN_BLOB_BYTES:
            skipped.append(f"too_large(slot {slot}, {length} bytes)")
            continue
        spans.append((off, length, slot, n_pages))

    if not spans:
        return prefix, 0, 0, skipped

    groups = _coalesce_ranges(spans)
    out = bytearray(prefix)
    # Zero out all directory entries first so no dangling pointer lands outside
    # the assembled file; we rewrite the fetched live admin slots below.
    index_slots = hf.get("index_slots") or (data_slots + blobs_max)
    dir_bytes_end = min(len(out), DIRECTORY_OFFSET + 6 * index_slots)
    if dir_bytes_end > DIRECTORY_OFFSET:
        out[DIRECTORY_OFFSET:dir_bytes_end] = bytes(dir_bytes_end - DIRECTORY_OFFSET)

    cur_rel_page = 0
    fetched_blobs = 0
    extra_bytes = 0
    for g_start, g_end, g_items in groups:
        span_len = g_end - g_start
        if extra_bytes + span_len > max_admin_bytes:
            # Over the byte budget: leave this group out, and say so.
            skipped.extend(f"over_budget(slot {item[2]})" for item in g_items)
            continue
        chunk, _ = _http_range(url, g_start, g_end - 1, timeout=timeout)
        extra_bytes += len(chunk)
        for off, length, slot, n_pages in g_items:
            rel_off = off - g_start
            blob_bytes = chunk[rel_off : rel_off + length]
            if len(blob_bytes) != length or blob_bytes[:4] != gdb_reader.BLOB_MAGIC:
                skipped.append(f"bad_blob(slot {slot})")
                continue
            out.extend(blob_bytes)
            struct.pack_into(
                "<IH",
                out,
                dir_start + 6 * slot,
                0x80000000 | cur_rel_page,
                n_pages,
            )
            cur_rel_page += n_pages
            fetched_blobs += 1

    # Update header word 112 (number of pages in the blob region) to match.
    if len(out) >= 116:
        struct.pack_into("<i", out, 112, cur_rel_page)

    return bytes(out), fetched_blobs, extra_bytes, skipped


def scan_remote_gdb(
    url: str,
    *,
    full_threshold: int = 4_000_000,
    max_prefix_bytes: int = 32_000_000,
    max_admin_bytes: int = DEFAULT_MAX_ADMIN_BYTES,
    timeout: float = 30.0,
    tmp_dir: pathlib.Path | None = None,
) -> dict[str, object]:
    """Probe a remote ``.gdb`` URL using HTTP 206 byte-range requests and ``pygdb``."""
    res: dict[str, object] = {col: "" for col in SCAN_COLUMNS}
    res["scan_status"] = "ok"
    res["scanned_full"] = False
    res["has_dbmeta"] = False

    base_tmp = tmp_dir or pathlib.Path(tempfile.gettempdir())
    tmp_path = base_tmp / f"pygdb_scan_{threading.get_ident()}_{time.time_ns()}.gdb"
    try:
        header, total_size = _http_range(url, 0, 511, timeout=timeout)
        fetched_bytes = len(header)
        if total_size is None:
            total_size = len(header)
        res["actual_size_mb"] = round(total_size / (1024 * 1024), 3)

        if not header.startswith(b"!CBD"):
            res["scan_status"] = f"not_gdb({header[:4].hex()})"
            res["fetched_kb"] = round(fetched_bytes / 1024, 1)
            return res

        hf = pygdb.header_fields(header)
        res["comp_level"] = hf.get("comp_level")
        w4 = header[4:8].hex()
        res["hdr_w4"] = "" if w4 == "00000000" else w4

        blob_start = gdb_reader.blob_region_start(header)
        if blob_start is None or blob_start <= 0 or blob_start > total_size:
            res["scan_status"] = f"bad_blob_start({blob_start})"
            res["fetched_kb"] = round(fetched_bytes / 1024, 1)
            return res

        if total_size <= full_threshold:
            raw, _ = _http_range(url, 0, total_size - 1, timeout=max(timeout, 45.0))
            fetched_bytes += len(raw)
            res["scanned_full"] = True
            res["n_admin_blobs"] = "full"
            res["coverage"] = "full"
            assembled = raw
        else:
            if blob_start > max_prefix_bytes:
                res["scan_status"] = f"prefix_too_large({blob_start})"
                res["fetched_kb"] = round(fetched_bytes / 1024, 1)
                return res
            prefix, _ = _http_range(url, 0, blob_start - 1, timeout=max(timeout, 60.0))
            fetched_bytes += len(prefix)
            assembled, n_admin, extra_b, skipped = _fetch_admin_blobs_and_assemble(
                url,
                prefix,
                hf,
                blob_start,
                total_size,
                max_admin_bytes=max_admin_bytes,
                timeout=timeout,
            )
            fetched_bytes += extra_b
            res["n_admin_blobs"] = n_admin
            res["coverage"] = "admin_incomplete" if skipped else "admin_only"
            res["admin_skipped"] = "; ".join(skipped[:8]) + (
                f"; ... ({len(skipped)} in all)" if len(skipped) > 8 else ""
            )

        res["fetched_kb"] = round(fetched_bytes / 1024, 1)
        tmp_path.write_bytes(assembled)

        findings: list[unseen.Finding] = []
        token = unseen._collector.set(findings)
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                db = pygdb.GDB(str(tmp_path))
                try:
                    chans = db.channels
                    lines = db.lines
                    if res["scanned_full"]:
                        _ = db._ensure_blob_index()
                    else:
                        # GDB.__init__ already ran check_header and check_admin_objects;
                        # db.channels ran check_channels + check_users; db.lines ran check_lines.
                        pass
                finally:
                    db.close()
                projs = pygdb.find_projection_parameters(str(tmp_path))
        finally:
            unseen._collector.reset(token)

        res["n_lines"] = len(lines)
        res["n_channels"] = len(chans)

        special_prefixes = sorted(
            {
                ln.name[0]
                for ln in lines
                if ln.name and ln.name[0] in ("B", "S", "R", "P", "D")
            }
        )
        res["line_prefixes"] = ",".join(special_prefixes)

        mcodes = sorted(
            {p.method_code for p in (projs or {}).values() if p.method_code is not None}
        )
        pnames = sorted(
            {
                f"{p.name} ({p.method or p.method_code})"
                for p in (projs or {}).values()
                if p.name
            }
        )
        datums = sorted({p.datum_name for p in (projs or {}).values() if p.datum_name})
        res["proj_method_codes"] = ",".join(str(m) for m in mcodes)
        res["proj_names"] = " | ".join(pnames[:4])
        res["datums"] = ",".join(datums[:4])
        res["has_dbmeta"] = b"__dbmeta" in assembled[:blob_start]

        features: list[str] = []
        snippets: list[str] = []
        seen_keys: set[tuple[str, str]] = set()
        for finding in findings:
            key = (finding.feature, finding.evidence[:100])
            if key in seen_keys:
                continue
            seen_keys.add(key)
            if finding.feature not in features:
                features.append(finding.feature)
            snippets.append(f"{finding.feature}: {finding.evidence[:160]}")
        res["unseen_features"] = ", ".join(features)
        res["pygdb_unseen"] = " || ".join(snippets[:4])

        tags: list[str] = []
        new_codes = [m for m in mcodes if m not in KNOWN_PROJ_METHOD_CODES]
        if new_codes:
            tags.append(f"NEW_PROJ_CODE({new_codes})")
        if features:
            tags.append(f"UNSEEN({','.join(features)})")
        if any(p in ("B", "S", "R", "P") for p in special_prefixes):
            bsrp = "".join(p for p in special_prefixes if p in "BSRP")
            tags.append(f"LINE_BSRP({bsrp})")
        if res["coverage"] != "full":
            tags.append(f"PARTIAL_SCAN({res['coverage']})")
        if res["comp_level"] == 0:
            tags.append("PLAIN_COMP_0")
        if res["hdr_w4"]:
            tags.append(f"HDR_W4({res['hdr_w4']})")
        if res["has_dbmeta"]:
            tags.append("HAS___dbmeta")
        res["wishlist_tags"] = "; ".join(tags)
    except (OSError, ValueError, RuntimeError, struct.error) as exc:
        res["scan_status"] = f"err:{type(exc).__name__}:{str(exc)[:80]}"
    finally:
        tmp_path.unlink(missing_ok=True)
    return res


def harvest_ckan_gdbs(
    portal_url: str,
    *,
    query: str = "gdb",
    rows_per_page: int = 200,
    timeout: float = 30.0,
) -> list[dict[str, str]]:
    """Query a CKAN portal's ``package_search`` API for direct ``.gdb`` resources.

    Prefers the portal's official ``download_url`` field when present (required
    on Queensland GSQ Open Data Portal where direct S3 ``url`` links return 403).
    """
    base = portal_url.rstrip("/")
    records: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    start = 0
    total = None
    while total is None or start < total:
        params = urllib.parse.urlencode(
            {"q": query, "rows": rows_per_page, "start": start}
        )
        api_url = f"{base}/api/3/action/package_search?{params}"
        req = urllib.request.Request(
            api_url, headers={"User-Agent": DEFAULT_USER_AGENT}
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        result = payload.get("result") or {}
        total = int(result.get("count") or 0)
        packages = result.get("results") or []
        if not packages:
            break
        for pkg in packages:
            ds_id = str(pkg.get("name") or pkg.get("id") or "")
            title = str(pkg.get("title") or "")
            for res in pkg.get("resources") or []:
                raw_url = str(res.get("url") or "")
                dl_url = str(res.get("download_url") or raw_url)
                fmt = str(res.get("format") or "")
                rname = str(res.get("name") or "")
                if not (
                    raw_url.lower().endswith(".gdb")
                    or dl_url.lower().endswith(".gdb")
                    or fmt.upper() == "GDB"
                ):
                    continue
                if not dl_url or dl_url in seen_urls:
                    continue
                seen_urls.add(dl_url)
                records.append(
                    {
                        "dataset_id": ds_id,
                        "title": title,
                        "resource_name": rname,
                        "format": fmt,
                        "size_label": str(
                            res.get("resource:size") or res.get("size") or ""
                        ),
                        "portal_url": f"{base}/dataset/{ds_id}",
                        "download_url": dl_url,
                    }
                )
        start += len(packages)
    return records


def _scan_batch(
    rows: list[dict[str, str]],
    *,
    url_col: str,
    workers: int,
    full_threshold: int,
    max_prefix_bytes: int,
    max_admin_bytes: int,
    timeout: float,
) -> list[dict[str, object]]:
    unique_urls: list[str] = []
    seen: set[str] = set()
    for row in rows:
        u = (row.get(url_col) or "").strip()
        if u and u not in seen:
            seen.add(u)
            unique_urls.append(u)

    tmp_dir = pathlib.Path(tempfile.mkdtemp(prefix="pygdb_remote_scan_"))
    results_by_url: dict[str, dict[str, object]] = {}
    t0 = time.perf_counter()
    done = 0
    lock = threading.Lock()

    def _work(u: str) -> tuple[str, dict[str, object]]:
        nonlocal done
        res = scan_remote_gdb(
            u,
            full_threshold=full_threshold,
            max_prefix_bytes=max_prefix_bytes,
            max_admin_bytes=max_admin_bytes,
            timeout=timeout,
            tmp_dir=tmp_dir,
        )
        with lock:
            done += 1
            if done % 50 == 0 or done == len(unique_urls):
                dt = time.perf_counter() - t0
                rate = done / max(dt, 0.1)
                eta = (len(unique_urls) - done) / max(rate, 0.01)
                print(
                    f"  Scanned {done:4d}/{len(unique_urls)} ({dt:5.1f}s elapsed, ~{eta:4.0f}s left)",
                    file=sys.stderr,
                    flush=True,
                )
        return u, res

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            for u, res in ex.map(_work, unique_urls):
                results_by_url[u] = res
    finally:
        try:
            tmp_dir.rmdir()
        except OSError:
            pass

    merged: list[dict[str, object]] = []
    for row in rows:
        out: dict[str, object] = dict(row)
        u = (row.get(url_col) or "").strip()
        if u in results_by_url:
            out.update(results_by_url[u])
        merged.append(out)
    return merged


def _write_csv(path: pathlib.Path, rows: list[dict[str, object]]) -> None:
    if not rows:
        return
    fieldnames: list[str] = []
    for row in rows:
        for k in row:
            if k not in fieldnames:
                fieldnames.append(k)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def _print_summary(rows: list[dict[str, object]]) -> None:
    # Deduplicate by download_url / url if present
    by_url: dict[str, dict[str, object]] = {}
    for idx, r in enumerate(rows):
        key = str(r.get("download_url") or r.get("url") or idx)
        if key not in by_url:
            by_url[key] = r
    uniq = list(by_url.values())
    c_status = Counter(str(r.get("scan_status") or "") for r in uniq)
    c_comp = Counter(
        str(r.get("comp_level")) for r in uniq if r.get("scan_status") == "ok"
    )
    c_cover = Counter(
        str(r.get("coverage") or "") for r in uniq if r.get("scan_status") == "ok"
    )
    c_unseen: Counter[str] = Counter()
    c_mcodes: Counter[str] = Counter()
    c_zero_ch = 0
    c_zero_ln = 0
    for r in uniq:
        if r.get("scan_status") != "ok":
            continue
        if r.get("n_channels") in (0, "0"):
            c_zero_ch += 1
        if r.get("n_lines") in (0, "0"):
            c_zero_ln += 1
        uf = str(r.get("unseen_features") or "")
        if uf:
            for part in uf.split(", "):
                c_unseen[part] += 1
        mc = str(r.get("proj_method_codes") or "")
        if mc:
            for part in mc.split(","):
                c_mcodes[part] += 1
    print(f"Unique URLs: {len(uniq)} | Status: {dict(c_status)}")
    print(f"Compression levels: {dict(c_comp)}")
    print(f"Coverage: {dict(c_cover)}")
    print(f"Zero-channel files: {c_zero_ch} | Zero-line files: {c_zero_ln}")
    print(f"Projection method codes: {dict(c_mcodes)}")
    print(f"Unseen features: {dict(c_unseen)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="HTTP 206 byte-range metadata and unseen-feature scanner for remote .gdb files."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_url = sub.add_parser("url", help="Probe one or more direct .gdb URLs.")
    p_url.add_argument("urls", nargs="+", help="Direct .gdb URL(s) to probe.")
    p_url.add_argument("--full-threshold", type=int, default=4_000_000)
    p_url.add_argument("--max-prefix-bytes", type=int, default=32_000_000)
    p_url.add_argument("--max-admin-bytes", type=int, default=DEFAULT_MAX_ADMIN_BYTES)
    p_url.add_argument("--timeout", type=float, default=30.0)

    p_csv = sub.add_parser("csv", help="Probe URLs from an existing CSV file.")
    p_csv.add_argument("input_csv", type=pathlib.Path)
    p_csv.add_argument("-o", "--output", type=pathlib.Path, required=True)
    p_csv.add_argument("--url-column", default="download_url")
    p_csv.add_argument("--workers", type=int, default=6)
    p_csv.add_argument("--full-threshold", type=int, default=4_000_000)
    p_csv.add_argument("--max-prefix-bytes", type=int, default=32_000_000)
    p_csv.add_argument("--max-admin-bytes", type=int, default=DEFAULT_MAX_ADMIN_BYTES)
    p_csv.add_argument("--timeout", type=float, default=30.0)

    p_ckan = sub.add_parser(
        "ckan",
        help="Harvest .gdb resources from a CKAN portal and optionally probe them.",
    )
    p_ckan.add_argument(
        "--portal",
        default="https://geoscience.data.qld.gov.au",
        help="CKAN portal base URL (default: Queensland GSQ).",
    )
    p_ckan.add_argument("--query", default="gdb")
    p_ckan.add_argument("-o", "--output", type=pathlib.Path, required=True)
    p_ckan.add_argument(
        "--probe",
        action="store_true",
        help="Also live-probe every harvested .gdb URL via HTTP 206 Range.",
    )
    p_ckan.add_argument(
        "--limit", type=int, default=0, help="Limit probed URLs (0 = all)."
    )
    p_ckan.add_argument("--workers", type=int, default=6)
    p_ckan.add_argument("--full-threshold", type=int, default=4_000_000)
    p_ckan.add_argument("--max-prefix-bytes", type=int, default=32_000_000)
    p_ckan.add_argument("--max-admin-bytes", type=int, default=DEFAULT_MAX_ADMIN_BYTES)
    p_ckan.add_argument("--timeout", type=float, default=30.0)

    args = parser.parse_args(argv)

    if args.cmd == "url":
        results = [
            {
                "url": u,
                **scan_remote_gdb(
                    u,
                    full_threshold=args.full_threshold,
                    max_prefix_bytes=args.max_prefix_bytes,
                    max_admin_bytes=args.max_admin_bytes,
                    timeout=args.timeout,
                ),
            }
            for u in args.urls
        ]
        print(json.dumps(results, indent=2))
        return 0

    if args.cmd == "csv":
        with args.input_csv.open(encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        merged = _scan_batch(
            rows,
            url_col=args.url_column,
            workers=args.workers,
            full_threshold=args.full_threshold,
            max_prefix_bytes=args.max_prefix_bytes,
            max_admin_bytes=args.max_admin_bytes,
            timeout=args.timeout,
        )
        _write_csv(args.output, merged)
        _print_summary(merged)
        return 0

    if args.cmd == "ckan":
        rows = harvest_ckan_gdbs(args.portal, query=args.query, timeout=args.timeout)
        print(
            f"Harvested {len(rows)} unique .gdb resource(s) from {args.portal}",
            file=sys.stderr,
        )
        if args.limit > 0:
            rows = rows[: args.limit]
        if args.probe:
            merged = _scan_batch(
                rows,
                url_col="download_url",
                workers=args.workers,
                full_threshold=args.full_threshold,
                max_prefix_bytes=args.max_prefix_bytes,
                max_admin_bytes=args.max_admin_bytes,
                timeout=args.timeout,
            )
            _write_csv(args.output, merged)
            _print_summary(merged)
        else:
            _write_csv(args.output, [dict(r) for r in rows])
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
