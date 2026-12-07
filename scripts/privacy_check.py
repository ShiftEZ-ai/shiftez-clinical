"""Public-pattern privacy check for new lines, file names, commit identities, commit messages and PR text.

Usage:
  python scripts/privacy_check.py <base> <head> [--event PATH] [--text FILE ...]
  python scripts/privacy_check.py --all [--text FILE ...]
  python scripts/privacy_check.py --text FILE [--text FILE ...]

Each hit prints as `path:line: <pattern-id>`; the matched value is never printed. Exit 1 on any hit, 0 when clean.
Only public, generic patterns live here; any private name list is checked elsewhere.

Diff mode scans EVERY commit of base..head against its parents, never only the net diff, so a value added in one
commit and removed in the next still hits; each hit names its commit. It reads raw blobs, so no patch text, .gitattributes mark, diff driver,
quoted name or line separator other than "\n" can hide a line. Deliberate trade-off: `secret-assignment` only flags
quoted mixed-class literals, so lowercase-hex keys, unquoted `.env` or YAML values and passwords with punctuation
pass; GitHub secret scanning covers provider tokens.
"""
import argparse
import bisect
from collections import Counter
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys

# Built from parts so this file does not match its own patterns.
_TLD = r"(?:lan|internal|local|corp|home\.arpa)"
_ENV = r"(?:production|preview|prod|staging|stg|dev)"
_HOST = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"

PATTERNS = {
    "private-key": re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"),
    # The documented shapes: classic tokens carry 36 characters (GitHub says this may grow), fine-grained ones 22 + 59.
    "github-token": re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,251}|github_pat_[A-Za-z0-9]{22}_[A-Za-z0-9]{59})\b"),
    "aws-access-key": re.compile(r"\b(?:AKIA|ASIA|AGPA|AIDA|AROA|ANPA)[0-9A-Z]{16}\b"),
    "slack-token": re.compile(r"\bxox[abposr]-[0-9A-Za-z-]{10,}|hooks\.slack\.com/services/T[0-9A-Z]+/B[0-9A-Z]+/\w+"),
    "google-api-key": re.compile(r"\bAIza[0-9A-Za-z_-]{35}(?![0-9A-Za-z_-])"),
    # Starts at the keyword and every run is bounded, so a long line scans in linear time.
    "secret-assignment": re.compile(
        r"(?i)(?:password|passwd|secret|token|api[_-]?key)[\w-]{0,64}[\"']?[ \t]{0,40}[:=][ \t]{0,40}[bru]{0,2}[\"']"
        r"([A-Za-z0-9+/=_.~-]{20,256})[\"']"),
    # ASCII digits only (other scripts' digits would crash ipaddress). A dash beside an address hides nothing: ranges,
    # file names (backup-<ip>.tar) and host names (<ip>-prod) all count.
    "ipv4": re.compile(r"(?<![\w.])([0-9]{1,3}(?:\.[0-9]{1,3}){3})(?![\w]|\.[0-9])"),
    "wildcard-dns-host": re.compile(r"(?i)\b(?:sslip|nip|xip)\.io\b|\.ts\.net\b|\b(?:duckdns\.org|ddns\.net)\b"),
    # These two find their literal tail first; HOST_BEFORE then checks the host in front of it (fast on big trees).
    "private-tld": re.compile(rf"(?i)\.{_TLD}(?![\w-]|\.\w|\()"),
    "env-host-port": re.compile(r"(?<=[A-Za-z0-9]):\d{2,5}\b"),
}
HOST_BEFORE = {
    "private-tld": re.compile(rf"(?i)(?<![\w.$-]){_HOST}(?:\.{_HOST})*$"),
    "env-host-port": re.compile(
        rf"(?i)(?:(?<![\w.-])(?:{_HOST}\.)*(?:[a-z0-9]+-)*{_ENV}(?:-[a-z0-9]+)*(?:\.{_HOST})*"
        rf"|\b{_ENV}\b[^\n]{{0,40}}?(?<![\w.-]){_HOST}(?:\.{_HOST})+)$"),
}

# Well-known public addresses that tests use as "some public host"; they reveal no deployment.
WELL_KNOWN = {"1.1.1.1", "1.0.0.1", "8.8.8.8", "8.8.4.4", "9.9.9.9", "93.184.216.34"}
DOC_NETWORKS = [ipaddress.ip_network(n) for n in ("127.0.0.0/8", "192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")]
# IANA IPv4 Special-Purpose Address Registry (RFC 6890 and updates).
# https://www.iana.org/assignments/iana-ipv4-special-registry/
# Build these from octets so the checker remains scannable by the previous policy.
IANA_IPV4_CIDRS = {
    f"{a}.{b}.{c}.{d}/{prefix}"
    for a, b, c, d, prefix in (
        (0, 0, 0, 0, 8),  # This network
        (0, 0, 0, 0, 32),  # This host on this network
        (10, 0, 0, 0, 8),  # Private-Use
        (100, 64, 0, 0, 10),  # Shared Address Space
        (127, 0, 0, 0, 8),  # Loopback
        (169, 254, 0, 0, 16),  # Link Local
        (172, 16, 0, 0, 12),  # Private-Use
        (192, 0, 0, 0, 24),  # IETF Protocol Assignments
        (192, 0, 0, 0, 29),  # IPv4 Service Continuity Prefix
        (192, 0, 0, 8, 32),  # IPv4 dummy address
        (192, 0, 0, 9, 32),  # Port Control Protocol Anycast
        (192, 0, 0, 10, 32),  # Traversal Using Relays around NAT Anycast
        (192, 0, 0, 170, 32),  # NAT64/DNS64 Discovery
        (192, 0, 0, 171, 32),  # NAT64/DNS64 Discovery
        (192, 0, 2, 0, 24),  # Documentation (TEST-NET-1)
        (192, 31, 196, 0, 24),  # AS112-v4
        (192, 52, 193, 0, 24),  # AMT
        (192, 88, 99, 0, 24),  # Deprecated (6to4 Relay Anycast)
        (192, 88, 99, 2, 32),  # 6a44-relay anycast address
        (192, 168, 0, 0, 16),  # Private-Use
        (192, 175, 48, 0, 24),  # Direct Delegation AS112 Service
        (198, 18, 0, 0, 15),  # Benchmarking
        (198, 51, 100, 0, 24),  # Documentation (TEST-NET-2)
        (203, 0, 113, 0, 24),  # Documentation (TEST-NET-3)
        (240, 0, 0, 0, 4),  # Reserved
        (255, 255, 255, 255, 32),  # Limited Broadcast
    )
}
CIDR_SUFFIX = re.compile(r"/[0-9]{1,2}(?=$|[\s'\"`,;)\]}]|\.(?=$|\s))")
# No "@": it would clear user@host, scp targets and DSN hosts, and a four-part package version after "@" is rare.
# Version markers and pins only. Tool and product words (python, node, postgres, release, "Name/") are not: they
# also precede real hosts. A "Name/a.b.c.d" product token counts as a version only when it ends in .0, as host
# addresses almost never do.
# "v" must touch the value (v1.2.3.4; not "curl -v <ip>"), and a pin must follow a name with no space (pkg==1.2.3.4;
# not `host == "<ip>"`).
VERSION_CONTEXT = re.compile(r"(?i)(?:\bv|\bver(?:sion)?\s*[\"':=]*\s*|[\w\]](?:==|>=|<=|~=))$")
PRODUCT_CONTEXT = re.compile(r"\b[A-Z][A-Za-z]+/$")
PLACEHOLDER = re.compile(r"(?i)example|placeholder|changeme|dummy|redacted|fake|test|sample|fixture|your[_-]|xxxx")
PROSE = re.compile(r"[a-z]{7,}")  # a random literal rarely holds 7 lowercase letters in a row; a word does
LOOPBACK_HOST = re.compile(r"(?i)^(?:localhost|127\.0\.0\.1|0\.0\.0\.0)$")


def entropy(value):
    counts = {c: value.count(c) for c in set(value)}
    return -sum(n / len(value) * math.log2(n / len(value)) for n in counts.values())


def hit_start(pattern_id, match, prefix, suffix):
    """Where the hit starts, or None for the generic false positives each pattern is known for."""
    if pattern_id == "ipv4":
        octets = match.group(1).split(".")
        if any(int(o) > 255 or (len(o) > 1 and o[0] == "0") for o in octets):
            return None
        address = ipaddress.ip_address(match.group(1))
        cidr_suffix = CIDR_SUFFIX.match(suffix)
        if (cidr_suffix and (not prefix or prefix[-1] in " \t\"'`([{=,")
                and f"{address}{cidr_suffix[0]}" in IANA_IPV4_CIDRS):
            return None
        if (str(address) in WELL_KNOWN or address.is_unspecified or address.is_link_local or address.is_multicast
                or address.is_reserved or any(address in net for net in DOC_NETWORKS) or VERSION_CONTEXT.search(prefix)
                or (PRODUCT_CONTEXT.search(prefix) and octets[-1] == "0")):
            return None
    if pattern_id == "secret-assignment":
        value = match.group(1)
        classes = sum(bool(re.search(p, value)) for p in ("[a-z]", "[A-Z]", "[0-9]", "[^A-Za-z0-9]"))
        if PLACEHOLDER.search(value) or PROSE.search(value) or classes < 3 or entropy(value) < 3.5:
            return None
    if pattern_id in HOST_BEFORE:
        host = HOST_BEFORE[pattern_id].search(prefix[-80:])
        if not host or LOOPBACK_HOST.match(host.group(0).split()[-1]):
            return None
        return match.start() - len(host.group(0))
    return match.start()


def matches(text):
    """Yield (line number, pattern id, start, end) for each hit; whole-text search keeps it fast."""
    starts = [0] + [m.end() for m in re.finditer(r"\n", text)]
    for pattern_id, pattern in PATTERNS.items():
        for match in pattern.finditer(text):
            number = bisect.bisect_right(starts, match.start())
            # Bound both slices to keep lines with many hits linear. A CIDR suffix needs at most five characters.
            prefix = text[max(starts[number - 1], match.start() - 120):match.start()]
            suffix = text[match.end():match.end() + 5]
            start = hit_start(pattern_id, match, prefix, suffix)
            if start is not None:
                yield number, pattern_id, start, match.end()


def findings(text):
    """(line number, pattern id) once per hit line, in line order."""
    order = list(PATTERNS)
    return sorted({hit[:2] for hit in matches(text)}, key=lambda hit: (hit[0], order.index(hit[1])))


def redact(text):
    hidden = [False] * len(text)
    for _, _, start, end in matches(text):
        hidden[start:end] = [True] * (end - start)
    return re.sub(r"\0+", "***", "".join("\0" if gone else c for c, gone in zip(text, hidden)))


def scan_text(where, text, hits, first=1):
    hits.extend(f"{redact(where)}:{number + first - 1}: {pattern_id}" for number, pattern_id in findings(text))


def git(*args):
    return subprocess.run(["git", "-c", "core.quotepath=off", *args], check=True, capture_output=True).stdout


def objects(shas):
    """Yield the raw bytes of each object in order through one `git cat-file --batch`."""
    with subprocess.Popen(["git", "cat-file", "--batch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as batch:
        for sha in shas:
            batch.stdin.write(sha.encode() + b"\n")
            batch.stdin.flush()
            header = batch.stdout.readline().split()
            if len(header) != 3:
                raise SystemExit(f"git cat-file: no object {sha}")
            yield batch.stdout.read(int(header[2]))
            batch.stdout.read(1)
        batch.stdin.close()
    if batch.returncode:
        raise SystemExit("git cat-file failed")


def scan_blob(path, content, hits, old=b""):
    """Scan the lines of `content` that `old` does not hold, numbered as in `content`; split on "\n" only."""
    before = Counter(old.split(b"\n")) if old else Counter()
    kept = []
    for line in content.split(b"\n"):
        kept.append(b"" if before[line] else line)
        before[line] -= bool(before[line])
    scan_text(path, b"\n".join(kept).decode("utf-8", "replace"), hits)


EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def tree_blobs(rev):
    """path -> blob sha for every file in `rev`."""
    entries = [e for e in git("ls-tree", "-r", "-z", rev).split(b"\0") if e]
    return {path.decode("utf-8", "replace"): meta.split()[2].decode()
            for meta, path in (e.split(b"\t", 1) for e in entries) if meta.split()[1] == b"blob"}


def scan_commit(sha, parents, hits):
    """Scan what one commit adds against its first parent. In a merge, a line any parent already holds is not new."""
    first = parents[0] if parents else EMPTY_TREE
    fields = git("diff-tree", "-r", "-z", "--no-renames", "--raw", first, sha).split(b"\0")
    others = [tree_blobs(parent) for parent in parents[1:]]
    changes = []
    for meta, raw_path in zip(fields[0::2], fields[1::2]):
        old_mode, new_mode, old_sha, new_sha, status = meta.decode()[1:].split()
        path = raw_path.decode("utf-8", "replace")
        where = f"{sha[:12]}:{path}"
        if status == "A" and not any(path in other for other in others):  # a rename is a delete plus an add
            scan_text(where, path, hits, first=0)
        if status in ("A", "M", "T") and new_mode != "160000":  # a submodule entry names a commit, not a blob
            old = [old_sha] if status != "A" and old_mode != "160000" else []
            changes.append((where, old + [other[path] for other in others if path in other], new_sha))
    contents = objects([s for _, olds, new in changes for s in (*olds, new)])
    for where, olds, _ in changes:
        old_content = b"\n".join(next(contents) for _ in olds)
        scan_blob(where, next(contents), hits, old_content)
    next(contents, None)  # run the reader to its end so its exit status is checked


POLICY_DIR = Path(__file__).resolve().parents[1] / ".github"
IDENTITIES_FILE = "privacy-identities.json"
BOT_LOGIN = re.compile(r"[a-z0-9]+(?:-+[a-z0-9]+)*\[bot\]")
DOMAIN_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
DOMAIN = re.compile(rf"(?:{DOMAIN_LABEL}\.)+[a-z](?:[a-z0-9-]{{0,61}}[a-z0-9])?")
MAILBOX = re.compile(r"[a-z0-9][a-z0-9_.+-]*(?:\[bot\])?")
IDENTITY = r"([^<>\x00\r\n]+) <([^<>\s\x00]+)>"
COMMIT_IDENT = re.compile(rf"{IDENTITY} [0-9]+ ([+-][0-9]{{4}})")
TRAILER_IDENT = re.compile(IDENTITY)
TRAILER = re.compile(r"^([^:\s]+)[ \t]*:[ \t]*([^\n]*(?:\n[ \t][^\n]*)*)", re.MULTILINE)
ADDRESS = re.compile(r"<[^<>@]*@[^<>]*>")
PR_SHA = re.compile(r"[0-9a-f]{40}")


def load_identities(hits):
    """Load names and no-reply mailboxes from the checker's trusted checkout."""
    def unique_fields(fields):
        row = dict(fields)
        return row if len(row) == len(fields) else None

    where = f".github/{IDENTITIES_FILE}"
    try:
        rows = json.loads((POLICY_DIR / IDENTITIES_FILE).read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
    except (OSError, ValueError):
        rows = None
    if not isinstance(rows, list) or not rows:
        hits.append(f"{where}:1: missing-or-invalid-commit-identity-policy")
        return None

    identities = {}
    required = {"domain", "mailbox", "names"}
    for number, row in enumerate(rows, 1):
        finding = f"{where}:1: invalid-commit-identity-row (row {number})"
        if not isinstance(row, dict) or not required <= row.keys() <= required | {"github_app"}:
            hits.append(finding)
            return None
        domain, mailbox, names = (row[field] for field in ("domain", "mailbox", "names"))
        github_app = row.get("github_app", False)
        if (not isinstance(domain, str) or len(domain) > 253 or not DOMAIN.fullmatch(domain)
                or not isinstance(mailbox, str) or not MAILBOX.fullmatch(mailbox)
                or type(github_app) is not bool or (github_app and not BOT_LOGIN.fullmatch(mailbox))
                or not isinstance(names, list) or not names
                or any(not isinstance(name, str) or not re.fullmatch(r"[ -~]+", name)
                       or name != name.strip() or any(char in name for char in "<>@") for name in names)
                or (domain, mailbox) in identities):
            hits.append(finding)
            return None
        identities[domain, mailbox] = (names, github_app)
    return identities


def allowed_identity(name, email, identities):
    mailbox, _, domain = email.rpartition("@")
    domain = domain.lower()
    names, _ = identities.get((domain, mailbox), ((), False))
    if name in names:
        return True
    account_id, _, login = mailbox.partition("+")
    names, github_app = identities.get((domain, login), ((), False))
    return github_app and bool(re.fullmatch(r"[1-9][0-9]*", account_id)) and name in names


def scan_trailers(where, message, identities, hits):
    # Check identity-shaped lines anywhere the host could copy into a squash message, including folded values.
    line, previous = 1, 0
    for trailer in TRAILER.finditer(message):
        token, value = trailer.groups()
        if token.lower() not in {"co-authored-by", "signed-off-by"} and not ADDRESS.search(value):
            continue
        identity = TRAILER_IDENT.fullmatch(" ".join(value.split()))
        if not identity or not allowed_identity(*identity.groups(), identities):
            line += message.count("\n", previous, trailer.start())
            previous = trailer.start()
            hits.append(f"{where}:{line}: unapproved-trailer-identity")


def scan_commit_metadata(sha, headers, message, identities, hits):
    where = f"commit {sha[:12]}"
    for role in ("author", "committer"):
        values = [header[len(role) + 1:] for header in headers if header.startswith(role + " ")]
        identity = COMMIT_IDENT.fullmatch(values[0]) if len(values) == 1 else None
        location = f"{where} {role}"
        if not identity or not allowed_identity(identity[1], identity[2], identities):
            hits.append(f"{location}:1: unapproved-commit-identity")
        if not identity or identity[3] != "+0000":
            hits.append(f"{location}:1: non-utc-commit-offset")
        for value in values:
            scan_text(location, value, hits)
    scan_text(where, message, hits)
    scan_trailers(where, message, identities, hits)


def scan_commits(commits, identities, hits):
    # Read raw headers so shallow push checkouts still report all parents and offsets are never normalized.
    for raw, sha in zip(objects(commits), commits):
        metadata, separator, message = raw.partition(b"\n\n")
        if not separator:
            raise SystemExit(f"Privacy check could not read commit {sha[:12]}")
        headers = metadata.decode("utf-8", "replace").split("\n")
        parents = [header[7:] for header in headers if header.startswith("parent ")]
        scan_commit(sha, parents, hits)
        scan_commit_metadata(sha, headers, message.decode("utf-8", "replace"), identities, hits)


def scan_diff(base, head, identities, hits):
    """Scan each commit in base..head, including changes that a later commit removes."""
    commits = git("rev-list", "--reverse", "--topo-order", f"{base}..{head}", "--").decode("ascii").splitlines()
    scan_commits(commits, identities, hits)


def scan_all(hits):
    entries = [e.decode("utf-8", "replace") for e in git("ls-tree", "-r", "-z", "HEAD").split(b"\0") if e]
    files = [(meta.split()[2], path) for meta, path in (e.split("\t", 1) for e in entries) if meta.split()[1] == "blob"]
    for content, (_, path) in zip(objects([sha for sha, _ in files]), files):  # reader first: zip runs it to its end
        scan_text(path, path, hits, first=0)
        scan_blob(path, content, hits)


def scan_pr_opener(user, hits):
    # CI runs this script from the trusted checkout while scanning the candidate.
    try:
        allowed = json.loads((POLICY_DIR / "privacy-pr-openers.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        allowed = None
    if not isinstance(allowed, list) or not allowed or any(
        not isinstance(login, str) or not BOT_LOGIN.fullmatch(login)
        for login in allowed
    ):
        hits.append("pull_request.user.login:1: invalid-pr-opener-allowlist")
    elif not isinstance(user, dict) or user.get("type") != "Bot" or user.get("login") not in allowed:
        hits.append("pull_request.user:1: unapproved-pr-opener")
    else:
        return True
    return False


def scan_squash_opener(user, identities, hits):
    login, account_id = user["login"], user.get("id")
    if (type(account_id) is not int or account_id <= 0
            or not any(mailbox == login and github_app and login in names
                       for (_, mailbox), (names, github_app) in identities.items())):
        hits.append("pull_request.user:1: unapproved-squash-opener-identity")


def scan_squash_range(pull_request, base, head, hits):
    # The scanned head may be a synthetic test merge. Its history must cover the actual PR commits.
    try:
        event_base = pull_request["base"]["sha"]
        event_head = pull_request["head"]["sha"]
        if (PR_SHA.fullmatch(event_base) and PR_SHA.fullmatch(event_head)
                and event_base == git("rev-parse", "--verify", f"{base}^{{commit}}").decode("ascii").strip()):
            git("merge-base", "--is-ancestor", event_head, head)
            return
    except (KeyError, TypeError, subprocess.CalledProcessError):
        pass
    hits.append("pull_request.head:1: unverified-squash-commit-range")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("revisions", nargs="*", metavar="base head")
    parser.add_argument("--text", action="append", default=[], metavar="FILE")
    parser.add_argument("--event", metavar="PATH")
    parser.add_argument("--all", action="store_true")
    args = parser.parse_args(argv)
    sys.stdout.reconfigure(errors="backslashreplace")  # a non-ASCII path must not crash a narrow console
    if len(args.revisions) not in (0, 2) or (args.all and args.revisions) or not (args.revisions or args.all or args.text or args.event):
        parser.error("give <base> <head>, --all, --text or --event")
    hits = []
    identities = load_identities(hits) if args.revisions else None
    if args.revisions and identities is not None:
        scan_diff(*args.revisions, identities, hits)
    if args.all:
        scan_all(hits)
    for name in args.text:
        with open(name, encoding="utf-8", errors="replace") as handle:
            scan_text(name, handle.read(), hits)
    if args.event:
        with open(args.event, encoding="utf-8") as handle:
            event = json.load(handle)
        pull_request = event.get("pull_request")
        event_name = os.environ.get("GITHUB_EVENT_NAME")
        is_pr = event_name == "pull_request" or (not event_name and "pull_request" in event)
        if is_pr:
            user = pull_request.get("user") if isinstance(pull_request, dict) else None
            if scan_pr_opener(user, hits):
                if not args.revisions:
                    identities = load_identities(hits)
                if identities is not None:
                    scan_squash_opener(user, identities, hits)
            if args.revisions:
                scan_squash_range(pull_request, *args.revisions, hits)
        if isinstance(pull_request, dict):
            for field in ("title", "body"):
                where, message = "pull_request." + field, pull_request.get(field) or ""
                scan_text(where, message, hits)
                if is_pr and identities is not None:
                    scan_trailers(where, message, identities, hits)
    for hit in hits:
        print(hit)
    print(f"privacy check: {len(hits)} hit(s)", file=sys.stderr)
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main())
