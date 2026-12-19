"""Clean-room HTTP 206 byte-range metadata and unseen-feature scanner for remote `.gdb` files.

Fetches only the 512-byte header first, computes the exact symbol-table and
administrative-blob prefix window (capped by ``--max-bytes``, default 4 MB),
and runs ``pygdb``'s own parser and unseen-feature checks without downloading
multi-gigabyte survey files.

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
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import warnings
from collections import Counter

import pygdb
from pygdb import unseen

KNOWN_PROJ_METHOD_CODES = frozenset({1, 3, 11, 14})
DEFAULT_USER_AGENT = "pygdb-remote-scanner/1.0"
SCAN_COLUMNS = [
    "scan_status",
    "actual_size_mb",
    "scanned_full",
    "comp_level",
    "hdr_w4",
    "n_lines",
    "n_channels",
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


def scan_remote_gdb(
    url: str,
    *,
    max_bytes: int = 4_000_000,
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
        if total_size is None:
            total_size = len(header)
        res["actual_size_mb"] = round(total_size / (1024 * 1024), 3)

        if not header.startswith(b"!CBD"):
            res["scan_status"] = f"not_gdb({header[:4].hex()})"
            return res

        hf = pygdb.header_fields(header)
        res["comp_level"] = hf.get("comp_level")
        w4 = header[4:8].hex()
        res["hdr_w4"] = "" if w4 == "00000000" else w4

        idx_slots = max(hf.get("index_slots") or 0, 0)
        sym_slots = (
            (hf.get("lines_max") or 0)
            + (hf.get("chans_max") or 0)
            + (hf.get("users_max") or 0)
        )
        needed = 4096 + idx_slots * 6 + sym_slots * 128 + 524_288
        fetch_len = min(total_size, max(262_144, min(needed, max_bytes)))
        res["scanned_full"] = fetch_len >= total_size

        if fetch_len <= len(header):
            raw = header
        else:
            raw, _ = _http_range(url, 0, fetch_len - 1, timeout=max(timeout, 45.0))

        tmp_path.write_bytes(raw)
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
                        unseen.check_header(str(tmp_path), raw[:512])
                        unseen.check_channels(str(tmp_path), chans)
                        unseen.check_lines(str(tmp_path), raw, lines)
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
        res["has_dbmeta"] = b"__dbmeta" in raw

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
        if res["comp_level"] == 0:
            tags.append("PLAIN_COMP_0")
        if res["hdr_w4"]:
            tags.append(f"HDR_W4({res['hdr_w4']})")
        if res["has_dbmeta"]:
            tags.append("HAS___dbmeta")
        res["wishlist_tags"] = "; ".join(tags)
    except (OSError, ValueError, RuntimeError) as exc:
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
    max_bytes: int,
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
        res = scan_remote_gdb(u, max_bytes=max_bytes, timeout=timeout, tmp_dir=tmp_dir)
        with lock:
            done += 1
            if done % 25 == 0 or done == len(unique_urls):
                dt = time.perf_counter() - t0
                print(
                    f"  Scanned {done}/{len(unique_urls)} ({dt:.1f}s)",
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
    c_status = Counter(str(r.get("scan_status") or "") for r in rows)
    c_comp = Counter(
        str(r.get("comp_level")) for r in rows if r.get("scan_status") == "ok"
    )
    c_unseen: Counter[str] = Counter()
    c_mcodes: Counter[str] = Counter()
    for r in rows:
        if r.get("scan_status") != "ok":
            continue
        uf = str(r.get("unseen_features") or "")
        if uf:
            for part in uf.split(", "):
                c_unseen[part] += 1
        mc = str(r.get("proj_method_codes") or "")
        if mc:
            for part in mc.split(","):
                c_mcodes[part] += 1
    print(f"Total rows: {len(rows)} | Status: {dict(c_status)}")
    print(f"Compression levels: {dict(c_comp)}")
    print(f"Projection method codes: {dict(c_mcodes)}")
    print(f"Unseen features: {dict(c_unseen)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="HTTP 206 byte-range metadata and unseen-feature scanner for remote .gdb files."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_url = sub.add_parser("url", help="Probe one or more direct .gdb URLs.")
    p_url.add_argument("urls", nargs="+", help="Direct .gdb URL(s) to probe.")
    p_url.add_argument("--max-bytes", type=int, default=4_000_000)
    p_url.add_argument("--timeout", type=float, default=30.0)

    p_csv = sub.add_parser("csv", help="Probe URLs from an existing CSV file.")
    p_csv.add_argument("input_csv", type=pathlib.Path)
    p_csv.add_argument("-o", "--output", type=pathlib.Path, required=True)
    p_csv.add_argument("--url-column", default="download_url")
    p_csv.add_argument("--workers", type=int, default=6)
    p_csv.add_argument("--max-bytes", type=int, default=4_000_000)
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
    p_ckan.add_argument("--max-bytes", type=int, default=4_000_000)
    p_ckan.add_argument("--timeout", type=float, default=30.0)

    args = parser.parse_args(argv)

    if args.cmd == "url":
        results = [
            {
                "url": u,
                **scan_remote_gdb(u, max_bytes=args.max_bytes, timeout=args.timeout),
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
            max_bytes=args.max_bytes,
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
                max_bytes=args.max_bytes,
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
