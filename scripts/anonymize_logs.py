#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""anonymize_logs.py - irreversibly obfuscate Comindware log dumps before an LLM reads them.

The script walks an input directory and writes a masked copy into an output directory.
The original directory must NEVER be handed to the LLM; only the output is analyzed.

What it masks (deterministic pseudonyms, SHA-256 based):
  * IPv4 / IPv6 addresses            -> documentation / RFC1918 ranges
  * MAC addresses                    -> locally-administered addresses
  * e-mail addresses                 -> user-<hash>@example.invalid
  * UUIDs (RequestId/session ids...) -> hashed UUID (equality preserved!)
  * Windows SIDs                     -> hashed SID
  * URL hosts                        -> host-<hash>.example.invalid
  * user home directories            -> user-<hash>
  * host-like key=value pairs        -> host-<hash> (fqdn, clusterName, mq.name, ...)
  * secrets (password/token/apiKey/Authorization/connection strings) -> ***REDACTED***
  * license / activation keys        -> ***REDACTED***
  * user-supplied terms (machine names, domains, organization, account names)

Why it is safe for analysis:
  * the same original value always maps to the same pseudonym (within a run and across runs
    with the same salt), so correlation by RequestId / session id / host is preserved;
  * timestamps, durations, ports, log levels and message texts are kept intact.

No mapping table is produced - the transformation is one-way.

Usage:
  python anonymize_logs.py <input_dir> -o <output_dir>
  python anonymize_logs.py <input_dir> -o <output_dir> --terms terms.txt --stand cmwdata
  python anonymize_logs.py <input_dir> -o <output_dir> --dry-run

Options:
  --terms FILE     file with extra terms to mask (one per line, '#' comments allowed)
  --stand NAME     extra standalone term(s) to mask (repeatable), e.g. the stand name
  --salt VALUE     override the built-in salt (env ANONYMIZE_SALT also works); a secret salt
                   makes low-entropy values (IPs) harder to reverse
  --binary MODE    what to do with non-text files: 'skip' (default) or 'copy'
  --dry-run        only report what would happen, do not write the output
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys

DEFAULT_SALT = b"cmw-log-anonymizer-v1"

# --- reserved ranges we map into (so pseudonyms do not collide with real endpoints) ---
IPV4_FIRST_OCTET = 10  # 10.0.0.0/8 (RFC1918)
IPV6_PREFIX = "2001:db8:"  # documentation range

# loopback / unspecified / broadcast are not sensitive - keep them for readability
IP_KEEP = {"0.0.0.0", "127.0.0.1", "255.255.255.255", "::1", "::"}

# Very common real TLDs / internal suffixes. Used to recognise FQDNs without
# mistaking file extensions ('.log', '.dll', '.json', ...) or identifiers
# ('psa.XXX', 'event.17309', 'bruleDef.form') for host names.
TLD_SET = {
    "com", "net", "org", "edu", "gov", "int", "mil", "info", "biz", "name",
    "io", "co", "dev", "app", "cloud", "tech", "online", "site", "store",
    "ru", "su", "by", "kz", "ua", "de", "fr", "uk", "us", "eu", "nl", "it",
    "es", "pl", "cz", "se", "no", "fi", "ch", "at", "be", "dk", "gr", "pt",
    "local", "localdomain", "lan", "corp", "internal", "intranet", "home",
    "example", "invalid", "test",
}

SECRET_KEYS = (
    "password", "passwd", "pwd", "secret", "token", "access[_-]?token",
    "refresh[_-]?token", "api[_-]?key", "apikey", "access[_-]?key",
    "secret[_-]?key", "private[_-]?key", "client[_-]?secret", "connectionstring",
    "authorization", "bearer", "credential", "sasl", "passphrase",
)

RE_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+\.[A-Za-z]{2,}\b")
RE_IPV4 = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
RE_IPV6 = re.compile(
    r"(?<![\w:])("
    r"(?:[0-9A-Fa-f]{1,4}:){7}[0-9A-Fa-f]{1,4}"  # full 8 groups
    r"|(?:[0-9A-Fa-f]{1,4}:){1,7}:(?:[0-9A-Fa-f]{1,4}(?::[0-9A-Fa-f]{1,4}){0,6})?"  # head ::
    r"|::(?:[0-9A-Fa-f]{1,4}(?::[0-9A-Fa-f]{1,4}){0,6})?"  # leading ::
    r")(?![\w:])"
)
RE_MAC = re.compile(r"(?<![\w])(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}(?![\w])")
RE_UUID = re.compile(
    r"\b[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}\b"
)
RE_SID = re.compile(r"\bS-1-5-\d+(?:-\d+){1,}\b")
RE_URL = re.compile(r"(?P<scheme>\bhttps?://)(?P<host>[^/\s:@]+)", re.IGNORECASE)
RE_USERPATH = re.compile(r"(?P<prefix>(?:[A-Za-z]:\\Users\\|/home/|/Users/))(?P<user>[^\\/\s]+)")
RE_HOSTKV = re.compile(
    r"(?P<key>\b(?:fqdn|clusterName|instanceName|igniteInstanceName|db\.name|"
    r"db\.consistentId|db\.n3Dir|mq\.name|mq\.node|mq\.server|server|host|hostname|"
    r"domain|domainName)\b)(?P<sep>\s*[:=]\s*)(?P<q>[\"']?)(?P<val>[^\s,;\"']+)(?P=q)",
    re.IGNORECASE,
)
RE_SECRET_LINE = re.compile(
    r"(?i)(?P<key>\b(?:" + "|".join(SECRET_KEYS) + r")\b)"
    r"(?P<sep>\s*[:=]\s*)(?P<q>[\"']?)(?P<val>[^\s,;\"']+)(?P=q)"
)
RE_AUTH_BEARER = re.compile(r"(?i)(\bBearer\s+)[A-Za-z0-9._\-+/=]{8,}")
RE_LICENSE = re.compile(
    r"(?i)(\b(?:license[ _-]?key|license|licen[cs]e[_-]?key|activation[ _-]?(?:key|code)"
    r"|лиценз\w*)\b\s*[:=]?\s*)(?P<val>[A-Z0-9][A-Z0-9\-]{7,})"
)
RE_FQDN = re.compile(
    r"\b(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+([A-Za-z]{2,})\b"
)


class Pseudonymizer:
    """Deterministic, one-way pseudonym generator."""

    def __init__(self, salt: bytes) -> None:
        self.salt = salt
        self._cache: dict[tuple[str, str], str] = {}

    def _digest(self, kind: str, value: str) -> str:
        key = (kind, value)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        d = hashlib.sha256(self.salt + kind.encode() + b"\x00" + value.encode("utf-8")).hexdigest()
        self._cache[key] = d
        return d

    def _int(self, kind: str, value: str, bits: int = 64) -> int:
        return int(self._digest(kind, value)[: (bits // 4) or 1], 16)

    # --- per-kind formatters -------------------------------------------------

    def ipv4(self, value: str) -> str:
        n = self._int("ipv4", value, 24)
        return f"{IPV4_FIRST_OCTET}.{(n >> 16) & 0xFF}.{(n >> 8) & 0xFF}.{n & 0xFF}"

    def ipv6(self, value: str) -> str:
        n = self._int("ipv6", value, 64)
        return IPV6_PREFIX + ":".join(f"{n:016x}"[i : i + 4] for i in range(0, 16, 4))

    def mac(self, value: str) -> str:
        n = self._int("mac", value, 24)
        octets = [0x02, 0x00, 0x00, (n >> 16) & 0xFF, (n >> 8) & 0xFF, n & 0xFF]
        sep = "-" if "-" in value else ":"
        return sep.join(f"{b:02x}" for b in octets)

    def email(self, value: str) -> str:
        return "user-" + self._digest("email", value)[:10] + "@example.invalid"

    def uuid(self, value: str) -> str:
        d = self._digest("uuid", value.lower())
        return f"{d[0:8]}-{d[8:12]}-{d[12:16]}-{d[16:20]}-{d[20:32]}"

    def sid(self, value: str) -> str:
        n = self._int("sid", value, 96)
        a, b, c, d = (n >> 72) & 0xFFFFFF, (n >> 48) & 0xFFFFFF, (n >> 24) & 0xFFFFFF, n & 0xFFFFFF
        return f"S-1-5-21-{a}-{b}-{c}-{d}"

    def host(self, value: str) -> str:
        return "host-" + self._digest("host", value.lower())[:10] + ".example.invalid"

    def user(self, value: str) -> str:
        return "user-" + self._digest("user", value.lower())[:10]

    def term(self, value: str) -> str:
        return "anon-" + self._digest("term", value.lower())[:10]


class Anonymizer:
    def __init__(self, salt: bytes, terms: list[str], case_sensitive: bool = False) -> None:
        self.p = Pseudonymizer(salt)
        self.terms = terms
        self.stats: dict[str, int] = {}
        flags = 0 if case_sensitive else re.IGNORECASE
        if terms:
            # longest first so a term does not partially shadow a longer one
            ordered = sorted(terms, key=len, reverse=True)
            self.term_re = re.compile("|".join(re.escape(t) for t in ordered), flags)
        else:
            self.term_re = None
        self._case_sensitive = case_sensitive

    # --- text transformation -------------------------------------------------

    def _mask_term(self, text: str) -> str:
        if self.term_re is None:
            return text

        def _repl(m: re.Match) -> str:
            self.stats["term"] = self.stats.get("term", 0) + 1
            return self.p.term(m.group(0))

        return self.term_re.sub(_repl, text)

    def _mask_secrets(self, text: str) -> str:
        def _repl(m: re.Match) -> str:
            self.stats["secret"] = self.stats.get("secret", 0) + 1
            return f"{m.group('key')}{m.group('sep')}{m.group('q')}***REDACTED***{m.group('q')}"

        return RE_SECRET_LINE.sub(_repl, text)

    def _mask_license(self, text: str) -> str:
        def _repl(m: re.Match) -> str:
            self.stats["license"] = self.stats.get("license", 0) + 1
            return m.group(1) + "***REDACTED***"

        return RE_LICENSE.sub(_repl, text)

    def _mask_email(self, text: str) -> str:
        def _repl(m: re.Match) -> str:
            self.stats["email"] = self.stats.get("email", 0) + 1
            return self.p.email(m.group(0))

        return RE_EMAIL.sub(_repl, text)

    def _mask_url(self, text: str) -> str:
        def _repl(m: re.Match) -> str:
            self.stats["url"] = self.stats.get("url", 0) + 1
            return m.group("scheme") + self.p.host(m.group("host"))

        return RE_URL.sub(_repl, text)

    def _mask_ipv4(self, text: str) -> str:
        def _repl(m: re.Match) -> str:
            value = m.group(0)
            if value in IP_KEEP:
                return value
            parts = value.split(".")
            if any(int(x) > 255 for x in parts):
                return value  # e.g. a version like 5.0.24234.0
            # do not touch a platform version right after <Version> / "Version"
            before = text[max(0, m.start() - 24) : m.start()].lower()
            if "version" in before or "версия" in before:
                return value
            self.stats["ipv4"] = self.stats.get("ipv4", 0) + 1
            return self.p.ipv4(value)

        return RE_IPV4.sub(_repl, text)

    def _mask_ipv6(self, text: str) -> str:
        def _repl(m: re.Match) -> str:
            value = m.group(0)
            if value in IP_KEEP:
                return value
            # never treat a MAC address as IPv6
            if RE_MAC.fullmatch(value):
                return value
            # require a real IPv6 shape: '::' compression, a hex letter, or 8 groups.
            # this avoids swallowing timestamps like 10:00:00
            if "::" not in value and not re.search(r"[A-Fa-f]", value) and value.count(":") < 7:
                return value
            self.stats["ipv6"] = self.stats.get("ipv6", 0) + 1
            return self.p.ipv6(value)

        return RE_IPV6.sub(_repl, text)

    def _mask_mac(self, text: str) -> str:
        def _repl(m: re.Match) -> str:
            self.stats["mac"] = self.stats.get("mac", 0) + 1
            return self.p.mac(m.group(0))

        return RE_MAC.sub(_repl, text)

    def _mask_uuid(self, text: str) -> str:
        def _repl(m: re.Match) -> str:
            self.stats["uuid"] = self.stats.get("uuid", 0) + 1
            return self.p.uuid(m.group(0))

        return RE_UUID.sub(_repl, text)

    def _mask_sid(self, text: str) -> str:
        def _repl(m: re.Match) -> str:
            self.stats["sid"] = self.stats.get("sid", 0) + 1
            return self.p.sid(m.group(0))

        return RE_SID.sub(_repl, text)

    def _mask_userpath(self, text: str) -> str:
        def _repl(m: re.Match) -> str:
            self.stats["user"] = self.stats.get("user", 0) + 1
            return m.group("prefix") + self.p.user(m.group("user"))

        return RE_USERPATH.sub(_repl, text)

    def _mask_hostkv(self, text: str) -> str:
        def _repl(m: re.Match) -> str:
            val = m.group("val")
            if val.lower() in {"localhost", "true", "false"}:
                return m.group(0)
            self.stats["host"] = self.stats.get("host", 0) + 1
            return f"{m.group('key')}{m.group('sep')}{m.group('q')}{self.p.host(val)}{m.group('q')}"

        return RE_HOSTKV.sub(_repl, text)

    def _mask_fqdn(self, text: str) -> str:
        def _repl(m: re.Match) -> str:
            tld = m.group(1).lower()
            if tld not in TLD_SET:
                return m.group(0)
            # already a pseudonym produced above?
            if m.group(0).endswith(".example.invalid"):
                return m.group(0)
            self.stats["fqdn"] = self.stats.get("fqdn", 0) + 1
            return self.p.host(m.group(0))

        return RE_FQDN.sub(_repl, text)

    def sanitize(self, text: str) -> str:
        text = self._mask_secrets(text)
        text = self._mask_license(text)
        text = self._mask_email(text)
        text = self._mask_url(text)
        text = self._mask_ipv4(text)
        text = self._mask_mac(text)
        text = self._mask_ipv6(text)
        text = self._mask_sid(text)
        text = self._mask_uuid(text)
        text = self._mask_userpath(text)
        text = self._mask_hostkv(text)
        text = self._mask_fqdn(text)
        text = self._mask_term(text)
        return text

    def sanitize_filename(self, name: str) -> str:
        # filenames mostly carry stand/instance names -> apply terms (and host names)
        name = self._mask_term(name)
        name = self._mask_fqdn(name)
        return name


# --- file handling -----------------------------------------------------------


def detect_encoding(path: str, sample: int = 1 << 20) -> str | None:
    """Return a usable text encoding, or None if the file looks binary."""
    with open(path, "rb") as fh:
        chunk = fh.read(sample)
    if b"\x00" in chunk:
        return None
    for enc in ("utf-8-sig", "utf-8", "cp1251"):
        try:
            chunk.decode(enc)
            return enc
        except UnicodeDecodeError:
            continue
    return "latin-1"


def autodetect_terms(root: str) -> set[str]:
    """Best-effort guess of stand/instance names from the directory layout."""
    found: set[str] = set()
    skip = {"apigateway", "adapterhost", "comindware", "logs", "log", "config",
            "instance", "kafka", "ignite", "journalservice", "nginx", "status"}
    for dirpath, dirnames, filenames in os.walk(root):
        for d in dirnames:
            if d.endswith("_logs") and len(d) > 5:
                found.add(d[: -len("_logs")])
        for fn in filenames:
            base, ext = os.path.splitext(fn)
            low = base.lower()
            if ext.lower() in {".yml", ".yaml"} and low not in skip and low not in found:
                found.add(base)
            m = re.match(r"comindware(.+?)\.service$", fn, re.IGNORECASE)
            if m:
                found.add(m.group(1))
            m = re.match(r"apigateway(.+?)\.service$", fn, re.IGNORECASE)
            if m:
                found.add(m.group(1))
            m = re.match(r"adapterhost(.+?)\.service$", fn, re.IGNORECASE)
            if m:
                found.add(m.group(1))
    return {t for t in found if len(t) >= 3}


def read_terms_file(path: str) -> list[str]:
    terms: list[str] = []
    with open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if line and not line.startswith("#"):
                terms.append(line)
    return terms


def process_directory(
    in_dir: str,
    out_dir: str,
    anon: Anonymizer,
    binary_mode: str,
    dry_run: bool,
) -> None:
    in_dir = os.path.abspath(in_dir)
    out_dir = os.path.abspath(out_dir)
    if out_dir == in_dir or out_dir.startswith(in_dir + os.sep):
        raise SystemExit("ERROR: output directory must not be inside the input directory")

    files = 0
    skipped: list[str] = []
    for dirpath, _dirnames, filenames in os.walk(in_dir):
        rel = os.path.relpath(dirpath, in_dir)
        for fn in filenames:
            src = os.path.join(dirpath, fn)
            rel_parts = [] if rel == "." else rel.split(os.sep)
            rel_parts.append(fn)
            masked_parts = [anon.sanitize_filename(p) for p in rel_parts]
            dst = os.path.join(out_dir, *masked_parts)

            enc = detect_encoding(src)
            if enc is None:
                skipped.append(os.path.relpath(src, in_dir))
                if binary_mode == "copy" and not dry_run:
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    with open(src, "rb") as fi, open(dst, "wb") as fo:
                        fo.write(fi.read())
                continue

            files += 1
            if dry_run:
                continue
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(src, "r", encoding=enc, errors="replace", newline="") as fi, open(
                dst, "w", encoding="utf-8", newline=""
            ) as fo:
                for line in fi:
                    fo.write(anon.sanitize(line))

    print(f"[anonymize] text files processed: {files}")
    if skipped:
        print(f"[anonymize] non-text files skipped: {len(skipped)} (use --binary copy to copy them)")
        for s in skipped[:20]:
            print(f"    - {s}")
        if len(skipped) > 20:
            print(f"    ... and {len(skipped) - 20} more")
    if anon.stats:
        total = sum(anon.stats.values())
        detail = ", ".join(f"{k}={v}" for k, v in sorted(anon.stats.items()))
        print(f"[anonymize] replacements: {total} ({detail})")
    else:
        print("[anonymize] replacements: 0")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Irreversibly obfuscate log dumps before LLM analysis.")
    ap.add_argument("input_dir", help="directory with the original logs (never shared with the LLM)")
    ap.add_argument("-o", "--out", required=True, help="directory to write the masked copy into")
    ap.add_argument("--terms", help="file with extra terms to mask (one per line)")
    ap.add_argument("--stand", action="append", default=[], help="extra term to mask (repeatable)")
    ap.add_argument("--salt", default=os.environ.get("ANONYMIZE_SALT"), help="override the built-in salt")
    ap.add_argument("--binary", choices=["skip", "copy"], default="skip", help="what to do with non-text files")
    ap.add_argument("--no-autodetect", action="store_true", help="disable stand-name auto-detection")
    ap.add_argument("--case-sensitive", action="store_true", help="match terms case-sensitively")
    ap.add_argument("--dry-run", action="store_true", help="report only, write nothing")
    args = ap.parse_args(argv)

    if not os.path.isdir(args.input_dir):
        print(f"ERROR: input directory not found: {args.input_dir}", file=sys.stderr)
        return 2

    terms: list[str] = []
    if not args.no_autodetect:
        terms.extend(sorted(autodetect_terms(args.input_dir)))
    terms.extend(args.stand)
    if args.terms:
        terms.extend(read_terms_file(args.terms))
    # de-duplicate, drop very short / overly generic terms
    seen: set[str] = set()
    clean: list[str] = []
    for t in terms:
        if len(t) < 3 or t.lower() in seen:
            continue
        seen.add(t.lower())
        clean.append(t)

    salt = (args.salt or DEFAULT_SALT.decode()).encode("utf-8")
    anon = Anonymizer(salt, clean, case_sensitive=args.case_sensitive)

    print(f"[anonymize] input : {os.path.abspath(args.input_dir)}")
    print(f"[anonymize] output: {os.path.abspath(args.out)}")
    if clean:
        print(f"[anonymize] terms ({len(clean)}): {', '.join(clean[:15])}" + (" ..." if len(clean) > 15 else ""))
    if args.dry_run:
        print("[anonymize] DRY RUN - nothing is written")

    process_directory(args.input_dir, args.out, anon, args.binary, args.dry_run)
    if not args.dry_run:
        print(f"[anonymize] done. Send only the output directory to the LLM.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
