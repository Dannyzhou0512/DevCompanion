"""Local data-task metadata and guarded replay of explicit download commands."""
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import httpx

TASK_TYPES = ("train", "download", "preprocess")
TOOLS = {"curl", "wget", "aria2c", "rsync"}
NETWORK_CODES = {"curl": {5, 6, 7, 16, 18, 28, 35, 52, 55, 56, 92},
                 "wget": {4, 5}, "aria2c": {2, 5, 6, 7, 19, 29}}
SOURCE_CHANGED = re.compile(
    r"\bHTTP(?:/\d(?:\.\d)?)?(?:\s+(?:error|status))?[\s:=]+416\b|"
    r"\b416\s+(?:range|requested)|returned error:\s*416\b|range not satisfiable|"
    r"(?:etag|last.modified|content.length|remote file|source file).{0,50}(?:mismatch|changed|shrank)|"
    r"does not match.{0,40}(?:remote|source|length|etag)", re.I,
)
NETWORK = re.compile(
    r"timed?\s*out|timeout|connection.{0,24}(?:reset|refused|closed|aborted)|"
    r"\b(?:dns|tls|ssl|IncompleteRead|EOF|partial|broken pipe)\b|"
    r"could not resolve|temporary failure in name resolution|"
    r"\b(?:HTTP|status|server returned|ERROR)(?:/\d(?:\.\d)?)?[\s:=]+(?:429|5\d\d)\b|"
    r"超时|连接(?:重置|中断)|下载中断", re.I,
)
PREPROCESS_ERRORS = (
    ("missing_file", re.compile(r"FileNotFoundError|no such file|missing file|找不到文件", re.I)),
    ("disk_full", re.compile(r"no space left|disk full|disk quota|磁盘空间不足", re.I)),
    ("permission", re.compile(r"PermissionError|permission denied|access is denied|权限不足", re.I)),
    ("parse_error", re.compile(r"parse error|ParserError|JSONDecodeError|UnicodeDecodeError|"
                               r"invalid (?:encoding|csv|json)|编码错误|解析失败", re.I)),
)


def classify(task_type, tool, exit_code, logs):
    if task_type == "download":
        if SOURCE_CHANGED.search(logs):
            return "source_changed"
        if NETWORK.search(logs) or exit_code in NETWORK_CODES.get(tool, ()):
            return "transfer_interrupted"
        return "download_error"
    return next((key for key, pattern in PREPROCESS_ERRORS if pattern.search(logs)), "preprocess_error")


def fingerprint(path):
    try:
        info = path.lstat()
        if (stat.S_ISREG(info.st_mode) and
                not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            return (info.st_size, info.st_mtime_ns, info.st_dev, info.st_ino)
    except OSError:
        pass
    return None


def summarize(path):
    if path is None:
        return {}
    count = size = latest = visited = 0
    incomplete = False
    stack = [path]
    while stack and visited < 10000:
        entry = stack.pop()
        visited += 1
        try:
            info = entry.lstat()
            if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                continue
            if stat.S_ISREG(info.st_mode):
                count += 1
                size += info.st_size
                latest = max(latest, info.st_mtime_ns // 1_000_000_000)
            elif stat.S_ISDIR(info.st_mode):
                with os.scandir(entry) as children:
                    for child in children:
                        if visited + len(stack) >= 10000:
                            incomplete = True
                            break
                        stack.append(Path(child.path))
        except OSError:
            incomplete = True
    return {"file_count": count, "total_bytes": size, "latest_mtime": latest,
            "incomplete": incomplete or bool(stack)}


@dataclass(frozen=True)
class Replay:
    url: str
    output: Path
    output_index: int
    tool: str

    def argv(self, original, staged):
        args = list(original)
        args[self.output_index] = str(staged)
        if self.tool == "curl":
            args[1:1] = ["-q", "--fail", "--globoff", "--noproxy", "*", "--proto", "=http,https"]
        elif self.tool == "wget":
            args[1:1] = ["--no-config", "--no-proxy", "--max-redirect=0"]
        return args


def download_mode(argv, target):
    """Recognize explicit native modes. Only simple HTTP invocations are replayable."""
    tool = os.path.basename(argv[0]).lower().removesuffix(".exe")
    if tool not in TOOLS:
        return "custom", False, None
    options = argv[1:]
    flags = {"wget": {"-c", "--continue"}, "aria2c": {"-c", "--continue", "--continue=true"},
             "rsync": {"--partial", "--append-verify"}, "curl": {"-C-", "--continue-at=-"}}
    explicit = bool(flags[tool].intersection(options)) or (
        tool == "curl" and any(a in ("-C", "--continue-at") and b == "-"
                               for a, b in zip(options, options[1:]))
    )
    if not explicit:
        # Other native continuation modes require manual handling as well.
        guarded_prefixes = {
            "curl": ("-C", "--continue-at"),
            "wget": ("--start-pos", "--continue="),
            "aria2c": ("--continue=", "--always-resume"),
            "rsync": ("--append", "--partial-dir"),
        }
        return tool, any(arg.startswith(guarded_prefixes[tool]) for arg in options), None
    if not target or tool == "rsync":
        return tool, explicit, None

    # Without a control file only an explicitly sequential, non-preallocated
    # aria2 transfer has an output size that can represent the saved prefix.
    aria2_flags = {"--no-conf=true", "--file-allocation=none",
                  "--split=1", "--max-connection-per-server=1"}
    if tool == "aria2c" and not aria2_flags.issubset(options):
        return tool, explicit, None

    # Unrecognized options may change the source, method, output or headers.
    simple_flags = {"curl": {"-f", "--fail", "-s", "-S", "-sS", "--silent", "--show-error"},
                    "wget": {"-q", "--quiet"}, "aria2c": aria2_flags}[tool]
    output_flags = {"curl": {"-o", "--output"}, "wget": {"-O", "--output-document"},
                    "aria2c": {"-o", "--out"}}[tool]
    output_index, url = None, None
    i = 1
    while i < len(argv):
        arg = argv[i]
        if arg in flags[tool] | simple_flags:
            i += 1
            continue
        if tool == "curl" and arg in ("-C", "--continue-at") and argv[i + 1:i + 2] == ["-"]:
            i += 2
            continue
        if arg in output_flags and i + 1 < len(argv) and output_index is None:
            output_index = i + 1
            i += 2
            continue
        if url is None and arg.startswith(("https://", "http://")):
            url = arg
            i += 1
            continue
        return tool, explicit, None
    if not url or output_index is None or not argv[output_index] or argv[output_index].startswith("-"):
        return tool, explicit, None
    try:
        parsed = urlsplit(url)
        if (not parsed.hostname or parsed.username is not None or parsed.password is not None
                or parsed.fragment or Path(argv[output_index]).absolute() != target.absolute()):
            return tool, explicit, None
    except (OSError, ValueError):
        return tool, explicit, None
    # aria2 writes a control file. A pre-existing map cannot safely be substituted.
    return tool, explicit, Replay(url, target.absolute(), output_index, tool)


def source_identity(url):
    try:
        result = httpx.head(url, headers={"Accept-Encoding": "identity"},
                            follow_redirects=False, timeout=4, trust_env=False)
        if result.status_code != 200 or result.headers.get("content-encoding", "identity").lower() != "identity":
            return None
        length = int(result.headers["content-length"])
        if not 0 < length < 2**63:
            return None
        etag = result.headers.get("etag", "")
        modified = result.headers.get("last-modified")
        # Only canonical dates and a digest of strong validators can leave this function.
        date = int(parsedate_to_datetime(modified).timestamp()) if modified else None
        if re.fullmatch(r'"[\x21\x23-\x7e]{1,512}"', etag):
            return {"length": length, "etag_sha256": hashlib.sha256(etag.encode("ascii")).hexdigest(),
                    "last_modified": date}
        if date is not None:
            return {"length": length, "last_modified": date}
    except (httpx.HTTPError, httpx.InvalidURL, KeyError, ValueError, TypeError, OSError, OverflowError):
        pass
    return None


def range_ok(url, offset, length):
    headers = {"Accept-Encoding": "identity", "Range": f"bytes={offset}-{offset}"}
    try:
        with httpx.stream("GET", url, headers=headers, follow_redirects=False,
                          timeout=4, trust_env=False) as response:
            return (response.status_code == 206 and
                    response.headers.get("content-encoding", "identity").lower() == "identity" and
                    response.headers.get("content-range") == f"bytes {offset}-{offset}/{length}")
    except (httpx.HTTPError, httpx.InvalidURL):
        return False


def has_aria2_control(tool, target):
    if tool != "aria2c" or target is None:
        return False
    try:
        Path(str(target) + ".aria2").lstat()
    except FileNotFoundError:
        return False
    except OSError:
        pass  # A control file whose absence cannot be verified is unsafe to omit.
    return True


def recoverable(plan, original_identity, snapshot):
    return bool(plan and original_identity and snapshot and 0 < snapshot[0] < original_identity["length"]
                and not has_aria2_control(plan.tool, plan.output))


def state_dir():
    override = os.getenv("DC_DATA_STATE_DIR")
    if override:
        return Path(override)
    user_state = os.getenv("LOCALAPPDATA") if os.name == "nt" else os.getenv("XDG_STATE_HOME")
    return (Path(user_state) if user_state else Path.home() / ".local" / "state") / "devcompanion" / "downloads"


def save_state(task_id, tool, allowed, snapshot, identity, reason):
    try:
        safe_id = str(UUID(task_id))
        directory = state_dir()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        record = {"task_id": safe_id, "command_summary": f"{tool} (arguments omitted)",
                  "tool": tool, "can_resume": allowed, "reason": reason,
                  "target": {"size": snapshot[0], "mtime_ns": snapshot[1]} if snapshot else None,
                  "source": identity}
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as output:
            temp = Path(output.name)
            json.dump(record, output)
        try:
            os.replace(temp, directory / f"{safe_id}.json")
        finally:
            temp.unlink(missing_ok=True)
        return True
    except (OSError, ValueError):
        return False


def show_state(task_id):
    try:
        safe_id = str(UUID(task_id))
        # Recovery display is read-only, and only re-exposes the non-sensitive fixed fields.
        with (state_dir() / f"{safe_id}.json").open(encoding="utf-8") as source:
            record = json.loads(source.read(4096))
        size, mtime = (record.get("target") or {}).get("size"), (record.get("target") or {}).get("mtime_ns")
        safe_shape = {"task_id": safe_id,
                      "tool": record["tool"] if record.get("tool") in TOOLS else "custom",
                      "can_resume_at_failure": record.get("can_resume") is True,
                      "target_size": size if type(size) is int else None,
                      "target_mtime_ns": mtime if type(mtime) is int else None}
        print(json.dumps(safe_shape))
        return 0
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        return 1


@dataclass
class Download:
    tool: str
    explicit: bool
    plan: Replay | None
    source: dict | None = None
    snapshot: tuple | None = None
    temporary: tempfile.TemporaryDirectory | None = None
    staged: Path | None = None

    @classmethod
    def prepare(cls, argv, target):
        return cls(*download_mode(argv, target))

    def capture_source(self):
        if self.plan:
            self.source = source_identity(self.plan.url)

    def assess(self, target, reason):
        self.snapshot = fingerprint(target) if target else None
        return reason == "transfer_interrupted" and recoverable(self.plan, self.source, self.snapshot)

    def stage(self, argv):
        if not recoverable(self.plan, self.source, self.snapshot):
            return None
        if (fingerprint(self.plan.output) != self.snapshot or
                source_identity(self.plan.url) != self.source or
                not range_ok(self.plan.url, self.snapshot[0], self.source["length"])):
            return None
        try:
            self.temporary = tempfile.TemporaryDirectory(prefix=".dc-resume-", dir=self.plan.output.parent)
            self.staged = Path(self.temporary.name) / self.plan.output.name
            shutil.copyfile(self.plan.output, self.staged)
            if fingerprint(self.plan.output) != self.snapshot:
                self.close()
                return None
            if self.tool == "aria2c":
                args = self.plan.argv(argv, self.staged.name)
                args[1:1] = ["--auto-file-renaming=false", "--all-proxy=", f"--dir={self.staged.parent}"]
                return args
            return self.plan.argv(argv, self.staged)
        except OSError:
            self.close()
            return None

    def publish(self):
        try:
            staged = fingerprint(self.staged)
            if (not staged or staged[0] != self.source["length"] or
                    fingerprint(self.plan.output) != self.snapshot or
                    source_identity(self.plan.url) != self.source):
                return False
            os.replace(self.staged, self.plan.output)
            return True
        except OSError:
            return False

    def close(self):
        if self.temporary:
            self.temporary.cleanup()
            self.temporary = None
            self.staged = None
