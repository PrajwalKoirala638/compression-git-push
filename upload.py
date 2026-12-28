#!/usr/bin/env python3
# Auto Git Sync (exits on any error; network errors are retried).
#
# 1. Compresses each new or modified PDF (smallest first) with PyMuPDF, then stages it.
# 2. Uses the Git index as the "already compressed" marker.
# 3. Stages all other files as they are. Ignore patterns belong in .gitignore.
# 4. Pushes at 100 files, about 1 GB, or 12 hours, whichever comes first.
# 5. Commits before pulling. Retries failed pulls and pushes with a growing wait.
# 6. Compresses a PDF only when it is completely downloaded.
# 7. Each PDF is compressed whole, signed ones too (the signature stops being valid).
# 8. A damaged PDF is DELETED (also when Git tracks it). A PDF that gives a bad
#    compressed copy 3 times is also DELETED. Nothing is restored from Git.
# 9. One process runs per repository (no lock file), with one PDF worker process at a time.
#
# Works with SHA-1 and SHA-256 repositories (local and remote must use the same one).
# Run: python3 upload.py   (no arguments; change settings with environment variables)
# Install: pip install --upgrade pymupdf psutil paramiko dulwich==1.2.22
# No external programs are run.
#
# SSH keys (~/.ssh/config is NOT read):
#   SSH_KEY_PATH        private key file, or a folder of keys (default ~/.ssh)
#   SSH_KEY_PASSPHRASE  passphrase of the private key (never printed)
#   SSH_USERNAME        user name when the remote URL has none (default git)
#   SSH_USE_AGENT       1 = try the keys in ssh-agent first
# The host name and port come from the remote URL; host keys from ~/.ssh/known_hosts.
# Only SSH is used: an http(s) remote URL is rewritten to SSH and saved.
# Git hooks, commit signing, Git LFS and submodules are not supported.

import collections  # counting
import filecmp  # byte comparison
import glob  # wildcard file name matching
import importlib.metadata  # package versions
import hashlib  # text fingerprints
import multiprocessing  # worker processes with time limits
import os  # files, paths and environment variables
import platform  # operating system details
import pwd  # user name lookup
import re  # regular expressions
import shutil  # file copying, moving and disk usage
import signal  # handling of stop signals
import socket  # single-instance lock
import sys  # arguments, output streams and exit
import tempfile  # temporary files and folders
import threading  # background log readers
import time  # clock and sleeping
import traceback  # details of unexpected errors
import urllib.parse  # splits remote URLs
from types import SimpleNamespace  # simple object with named attributes

try:  # these packages are not part of Python
    import psutil  # finds files that other processes have open
    import dulwich.client  # Git over SSH
    import paramiko  # SSH connections
    from dulwich import porcelain  # repository status
    from dulwich.index import build_file_from_blob, commit_tree, index_entry_from_stat
    from dulwich.object_store import ObjectStoreGraphWalker, iter_tree_contents
    from dulwich.objects import Commit
    from dulwich.repo import Repo
    import pymupdf  # PDF checking, and compression
except ImportError as import_error:  # one of them is missing
    sys.exit(
        f"upload.py: missing package ({import_error.name}). Run: pip install pymupdf psutil paramiko dulwich==1.2.22"
    )  # explain and stop

# ---------------- Options (environment variable > default) ----------------

OPTION_DEFINITIONS = (  # each entry: name, default, kind, meaning
    (
        "REPOSITORY_DIRECTORY",
        "auto",
        "text",
        "Repository to watch (auto = the current directory)",
    ),  # folder to watch
    (
        "CHECK_INTERVAL_SECONDS",
        "5",
        "positive",
        "Seconds to sleep between repository checks",
    ),  # loop pause
    (
        "MAX_BATCH_SIZE",
        "100",
        "positive",
        "Maximum number of files in one commit/push",
    ),  # file limit
    (
        "MAX_BATCH_BYTES",
        "1000000000",
        "positive",
        "Stop adding files at about this many bytes",
    ),  # size limit
    (
        "MAX_SECONDS_BETWEEN_PUSHES",
        "43200",
        "positive",
        "Force a push after this many seconds",
    ),  # time limit
    (
        "GITHUB_MAX_FILE_BYTES",
        "104857600",
        "positive",
        "Files larger than this are not uploaded",
    ),  # GitHub limit
    (
        "PDF_IMAGE_DPI",
        "150",
        "positive",
        "Images above this resolution (plus 10%) are downsampled",
    ),  # resolution
    (
        "PDF_IMAGE_QUALITY",
        "65",
        "positive",
        "JPEG quality for recompressed images (1-100)",
    ),  # image quality
    (
        "COMPRESSION_TIMEOUT_SECONDS",
        "21600",
        "positive",
        "Time limit for one compression",
    ),  # compression limit
    (
        "MAX_COMPRESSION_ATTEMPTS",
        "3",
        "positive",
        "Attempts to get a good copy",
    ),  # retry limit
    (
        "PDF_TIMEOUT_SECONDS",
        "21600",
        "positive",
        "Time limit for one check",
    ),  # check limit
    (
        "GIT_NETWORK_TIMEOUT_SECONDS",
        "21600",
        "positive",
        "Time limit for one fetch or push",
    ),  # network limit
    (
        "NETWORK_RETRY_DELAY_SECONDS",
        "30",
        "positive",
        "Wait before the first network retry",
    ),  # first wait
    (
        "NETWORK_RETRY_MAX_DELAY_SECONDS",
        "600",
        "positive",
        "Longest wait between retries",
    ),  # longest wait
    (
        "NETWORK_MAX_ATTEMPTS",
        "0",
        "number",
        "Give up after this many failures (0 = never)",
    ),  # failure limit
    (
        "MIN_FREE_DISK_MB",
        "1024",
        "number",
        "Exit when free disk space drops below this",
    ),  # disk limit
    (
        "HEARTBEAT_SECONDS",
        "60",
        "positive",
        "How often to log a status line",
    ),  # status interval
    (
        "PDF_SETTLE_SECONDS",
        "30",
        "number",
        "A file must be unchanged this long before use",
    ),  # settle time
    (
        "DELETE_INVALID_PDFS",
        "1",
        "boolean",
        "1 = delete damaged PDFs",
    ),  # deletion switch
    (
        "LOG_LEVEL_NUMBER",
        "1",
        "level",
        "1=DEBUG (everything), 2=INFO, 3=WARN, 4=FATAL",
    ),  # verbosity
    (
        "SSH_KEY_PATH",
        "~/.ssh",
        "text",
        "Private SSH key file, or a folder of keys",
    ),  # private key
    (
        "SSH_USERNAME",
        "git",
        "text",
        "SSH user when the remote URL has none",
    ),  # user name
    ("SSH_USE_AGENT", "1", "boolean", "1 = try ssh-agent first"),  # agent switch
    (
        "EXTRA_LOG_FILES",
        "",
        "text",
        "Other log files to merge into this output",
    ),  # extra logs
)  # end of the option table

LEVEL_NUMBERS = {
    "DEBUG": 1,
    "WARN": 3,
    "FATAL": 4,
}  # other level names count as INFO (2)
DAMAGE_PATTERN = re.compile(  # warnings that show a PDF is damaged
    r"zlib error|format error|syntax error|premature end|unexpected eof|corrupt"  # broken content
    r"|cannot find object|broken xref",  # broken structure
    re.IGNORECASE,  # upper and lower case are equal
)  # end of the pattern

configuration = SimpleNamespace(LOG_LEVEL_NUMBER=1)  # option values, filled at startup

runtime_state = SimpleNamespace(  # values that change while the script runs
    skipped_pdfs={},  # path -> signature of PDFs left alone until they change
    work_directory="",  # private temporary folder
    staging_directory="",  # folder for atomic replacement
    lock_socket=None,  # held while this process runs
    repository=None,  # dulwich repository object
    started=0,  # time the main loop began
    last_push=0,  # time of the last push
    last_heartbeat=0,  # time of the last status line
    cycle=0,  # passes through the main loop
    compressed=0,  # PDFs made smaller
    kept=0,  # PDFs kept unchanged
    oversized=0,  # PDFs too large for GitHub
    deleted=0,  # PDFs deleted
    bytes_before=0,  # PDF bytes before compression
    bytes_after=0,  # PDF bytes after compression
    pushes=0,  # successful pushes
    files_pushed=0,  # files uploaded
    bytes_pushed=0,  # bytes uploaded
)  # end of the runtime state


class FatalError(Exception):  # a serious problem that stops the script
    pass  # no extra behaviour needed


class StopSignal(BaseException):  # raised on Ctrl+C or termination
    pass  # BaseException, so "except Exception" cannot swallow it


# ---------------- Logging ----------------

log_lock = threading.RLock()  # keeps lines from different threads apart


def write_log_message(level, message, caller_depth=1):  # print one log line
    if (
        LEVEL_NUMBERS.get(level, 2) < configuration.LOG_LEVEL_NUMBER
    ):  # below the chosen level
        return  # print nothing
    with log_lock:  # one thread at a time
        now = time.time()  # current time with fractions
        timestamp = time.strftime(
            "%Y-%m-%d %H:%M:%S", time.localtime(now)
        )  # local date and time
        milliseconds = int(now * 1000) % 1000  # for ordering fast events
        function_name = sys._getframe(caller_depth).f_code.co_name  # who is logging
        print(
            f"{timestamp}.{milliseconds:03d} [{level:<7}] [pid {os.getpid()}] {function_name}: {message}",
            flush=True,
        )  # console


def write_decision_message(message):  # approve and deny messages
    write_log_message(
        "DEBUG", message, caller_depth=2
    )  # name the function that decided


# ---------------- Small helpers ----------------


def format_bytes(byte_count):  # readable size such as 12.3 MiB
    units = ("B", "KiB", "MiB", "GiB", "TiB")  # unit names
    unit_index = 0  # start with bytes
    while byte_count >= 1024 and unit_index < len(units) - 1:  # a larger unit fits
        byte_count /= 1024  # convert to that unit
        unit_index += 1  # remember the unit
    if unit_index == 0:  # still plain bytes
        return f"{int(byte_count)} B"  # no decimals
    return f"{byte_count:.1f} {units[unit_index]}"  # one decimal


def format_duration(seconds):  # hours, minutes and seconds
    return f"{seconds // 3600}h{seconds % 3600 // 60:02d}m{seconds % 60:02d}s"  # build the text


def get_available_megabytes(path):  # free disk space
    return shutil.disk_usage(path).free // (1024 * 1024)  # bytes to megabytes


def get_available_memory_megabytes():  # usable memory, 0 = unknown
    try:  # the file exists only on Linux
        with open("/proc/meminfo") as memory_file:  # kernel memory report
            for line in memory_file:  # read line by line
                if line.startswith("MemAvailable:"):  # the wanted figure
                    return int(line.split()[1]) // 1024  # kilobytes to megabytes
    except OSError:  # the file cannot be read
        pass  # fall through to unknown
    return 0  # unknown


def get_current_time():  # seconds since 1970
    return int(time.time())  # whole seconds


def get_file_signature(path):  # (modification time, size), or None
    try:  # the file may be gone
        status = os.lstat(path)  # do not follow symbolic links
    except OSError:  # it cannot be read
        return None  # report missing
    return int(status.st_mtime), status.st_size  # time and size


def remove_file(path):  # delete a file if it exists
    try:  # try to delete
        os.remove(path)  # remove the file
    except FileNotFoundError:  # already gone
        pass  # nothing to do


def is_pdf(path):  # does the name end in .pdf?
    return path.lower().endswith(".pdf")  # ignore case


def calculate_checksum(data):  # same number as the Unix "cksum" program
    length = len(data)  # number of bytes
    length_bytes = bytearray()  # the length is part of the checksum
    while length:  # until every byte of the length is taken
        length_bytes.append(length & 0xFF)  # lowest byte first
        length >>= 8  # move to the next byte
    checksum = 0  # starting value
    for byte in data + bytes(length_bytes):  # data followed by its length
        checksum ^= byte << 24  # mix in the byte
        for _ in range(8):  # once per bit
            polynomial = (
                0x04C11DB7 if checksum & 0x80000000 else 0
            )  # apply only if the top bit is set
            checksum = ((checksum << 1) ^ polynomial) & 0xFFFFFFFF  # keep 32 bits
    return checksum ^ 0xFFFFFFFF  # final inversion


# ---------------- Options ----------------


def report_option_error(message):  # show a configuration mistake
    print(
        f"upload.py: {message}. Fix that environment variable and run again.",
        file=sys.stderr,
    )  # explain
    sys.exit(2)  # wrong usage


def apply_options():  # load and check all settings
    write_log_message(
        "DEBUG", "Reading settings from environment variables"
    )  # log the step
    for name, default, kind, _ in OPTION_DEFINITIONS:  # every option
        value = os.environ.get(name, default)  # environment wins
        if value == "auto" and name == "REPOSITORY_DIRECTORY":  # not chosen
            value = os.getcwd()  # use the current folder
        if kind in ("positive", "number", "level"):  # must be a whole number
            if not re.fullmatch(r"[0-9]+", value):  # digits only
                report_option_error(
                    f"invalid value '{value}' for {name}: expected a whole number"
                )  # stop
            value = int(value)  # convert to a number
            if (kind == "positive" and value < 1) or (
                kind == "level" and value > 4
            ):  # outside the range
                report_option_error(
                    f"invalid value '{value}' for {name}: out of range"
                )  # stop
        elif kind == "boolean":  # on or off
            if value not in ("0", "1"):  # anything else
                report_option_error(
                    f"invalid value '{value}' for {name}: expected 0 or 1"
                )  # stop
            value = int(value)  # convert to a number
        if name == "PDF_IMAGE_QUALITY" and value > 100:  # JPEG quality ends at 100
            report_option_error(
                f"invalid value '{value}' for {name}: out of range"
            )  # stop
        setattr(configuration, name, value)  # store the value


def log_all_options():  # show every setting
    write_log_message("INFO", "===== OPTIONS =====")  # heading
    for name, default, _, description in OPTION_DEFINITIONS:  # every option
        value = getattr(configuration, name)  # value in use
        write_log_message(
            "INFO",
            f"OPTION {name}='{value}' [default '{default}'{"; from environment" if name in os.environ else ""}] {description}",
        )  # one line
    write_log_message("INFO", "===== END OF OPTIONS =====")  # closing line


# ---------------- Network work (runs in a worker process) ----------------


def acknowledge_object(walker, sha):  # Dulwich 1.2.22 only accepts SHA-1 ids here
    ancestors = {sha}
    while walker.heads:
        walker.heads.difference_update(ancestors)
        parents = set()
        for commit_id in ancestors:
            parents.update(walker.parents.get(commit_id) or [])
            walker.parents[commit_id] = None
        if not parents:
            break
        ancestors = parents


ObjectStoreGraphWalker.ack = acknowledge_object  # fix for SHA-256 fetches


class SSHConnection:  # what Dulwich reads from and writes to
    def __init__(self, client, channel):
        self.client, self.channel = client, channel
        self.stream = channel.makefile("rb")
        self.read = self.stream.read
        self.stderr = channel.makefile_stderr("rb")

    def write(self, data):
        self.channel.sendall(data)
        return len(data)

    def can_read(self):
        return self.channel.recv_ready()

    def close(self):
        self.channel.close()
        self.client.close()


class ParamikoVendor(dulwich.client.SSHVendor):  # SSH without the ssh program
    def __init__(self, ssh_settings):
        self.ssh_settings = ssh_settings

    def run_command(self, host, command, username=None, port=None, **unused):
        client = paramiko.SSHClient()
        client.load_system_host_keys()  # ~/.ssh/known_hosts; unknown hosts are refused
        keys = [key for key in self.ssh_settings["private_keys"] if os.path.isfile(key)]
        write_log_message("DEBUG", f"Connecting to {host} with keys {keys}")
        client.connect(
            host,
            port=port or 22,
            username=username or self.ssh_settings["username"],
            key_filename=keys or None,
            passphrase=os.environ.get("SSH_KEY_PASSPHRASE") or None,
            allow_agent=bool(self.ssh_settings["use_agent"]),
            look_for_keys=False,
            timeout=60,
        )
        client.get_transport().set_keepalive(30)
        channel = client.get_transport().open_session()
        channel.exec_command(command if isinstance(command, str) else command.decode())
        return SSHConnection(client, channel)


class SSHClient(dulwich.client.SSHGitClient):
    object_format_name = "sha1"

    def _negotiate_receive_pack_capabilities(self, server_capabilities):
        capabilities, agent = super()._negotiate_receive_pack_capabilities(
            server_capabilities
        )
        if self.object_format_name == "sha256":  # Dulwich does not announce it
            capabilities.add(b"object-format=sha256")
        return capabilities, agent


def parse_ssh_url(url):  # (user, host, port, path), or None if it is not SSH
    if url.startswith("ssh://"):
        parts = urllib.parse.urlsplit(url)
        path = parts.path[1:] if parts.path.startswith("/~") else parts.path
        return parts.username, parts.hostname, parts.port, path
    match = re.fullmatch(r"(?:([^@/]+)@)?([^/:]+):(?!//)(.+)", url)
    return (match[1], match[2], None, match[3]) if match else None


def open_remote(repository, url, ssh_settings):  # (client, path on the server)
    user, host, port, path = parse_ssh_url(url)
    client = SSHClient(
        host, port=port, username=user, vendor=ParamikoVendor(ssh_settings)
    )
    client.object_format_name = repository.object_format.name
    return client, path


def list_remote(root, url, ssh_settings):  # test the connection
    with Repo(root) as repository:
        client, path = open_remote(repository, url, ssh_settings)
        references = client.get_refs(path).refs
        local_length = len(repository.head())
        if any(sha and len(sha) != local_length for sha in references.values()):
            return "mismatch"  # one side is SHA-1 and the other SHA-256
        return "ok"


def fetch_remote(root, url, ssh_settings, merge_reference, tracking_reference):
    with Repo(root) as repository:
        client, path = open_remote(repository, url, ssh_settings)
        result = client.fetch(path, repository, ref_prefix=[merge_reference])
        repository.refs[tracking_reference] = result.refs[merge_reference]


def push_remote(root, url, ssh_settings, merge_reference, tracking_reference):
    with Repo(root) as repository:
        client, path = open_remote(repository, url, ssh_settings)
        commit_id = repository.head()
        # Dulwich 1.2.22 always writes a SHA-1 pack checksum unless told otherwise
        dulwich.client.DEFAULT_OBJECT_FORMAT = repository.object_format
        result = client.send_pack(
            path,
            lambda references: {merge_reference: commit_id},
            repository.generate_pack_data,
        )
        refused = (result.ref_status or {}).get(merge_reference)
        if refused:
            raise RuntimeError(f"push rejected: {refused}")
        repository.refs[tracking_reference] = commit_id


# ---------------- PDF work (runs in a worker process) ----------------


def inspect_pdf_file(path):  # verdict: 0 = valid, 1 = damaged, 2 = unchecked
    result = {
        "verdict": 2,
        "reason": "",
        "sizes": [],
        "text": [],
        "signed": False,
    }  # default answer
    write_log_message(
        "DEBUG", f"Opening {path} to check structure, pages and data streams"
    )  # log the step
    pymupdf.TOOLS.mupdf_display_errors(False)  # do not print library errors
    pymupdf.TOOLS.reset_mupdf_warnings()  # start with no warnings
    try:  # opening may fail
        document = pymupdf.open(path, filetype="pdf")  # open as a PDF
    except pymupdf.FileDataError as error:  # not readable as a PDF
        result.update(verdict=1, reason=f"cannot be opened: {error}")  # damaged
        return result  # done
    with document:  # close it afterwards
        if document.needs_pass:  # password protected
            result["reason"] = "password protected"  # cannot be checked
            return result  # keep the file
        try:  # reading content may fail
            for page in document:  # every page
                result["sizes"].append(
                    (round(page.rect.width), round(page.rect.height))
                )  # page size in points
                write_log_message(
                    "DEBUG", f"Checking page {page.number + 1} of {document.page_count}"
                )  # log the step
                page.get_displaylist()  # parse the page content
                text = "".join(page.get_text().split())  # ignore spaces and line breaks
                result["text"].append(
                    (
                        len(text),
                        hashlib.sha256(text.encode("utf-8", "replace")).digest(),
                    )
                )  # character count and fingerprint
            write_log_message(
                "DEBUG",
                f"All pages parsed; decoding {document.xref_length() - 1} internal objects",
            )  # log the step
            for object_number in range(1, document.xref_length()):  # every object
                if document.xref_is_stream(object_number):  # it holds data
                    document.xref_stream(object_number)  # decode the data
        except MemoryError:  # out of memory proves nothing
            raise  # let the worker report it
        except Exception as error:  # the content is broken
            result.update(verdict=1, reason=f"unreadable content: {error}")  # damaged
            return result  # done
        result["signed"] = document.get_sigflags() > 0  # has a digital signature
        warnings = pymupdf.TOOLS.mupdf_warnings()  # what the library noticed
        write_log_message(
            "DEBUG", f"PDF library warnings for {path}: {warnings or 'none'}"
        )  # log the step
        if document.is_repaired or DAMAGE_PATTERN.search(
            warnings
        ):  # repair or damage warning
            result.update(
                verdict=1, reason=warnings or "the file structure had to be repaired"
            )  # damaged
        elif not result["sizes"]:  # empty document
            result.update(verdict=1, reason="no pages")  # damaged
        else:  # nothing wrong
            result["verdict"] = 0  # valid
    return result  # hand back the findings


BITONAL_IMAGE_DPI = 200  # target for black-and-white scans (0 = leave them alone)


def compress_pdf(source_path, output_path, dots_per_inch, quality):  # whole file
    with pymupdf.open(source_path, filetype="pdf") as document:  # open the source
        threshold = dots_per_inch + dots_per_inch // 10  # 10% above the target
        write_log_message(
            "DEBUG",
            f"Recompressing images above {threshold} dpi to {dots_per_inch} dpi at JPEG quality {quality}",
        )  # log the step
        document.rewrite_images(
            dpi_threshold=threshold,
            dpi_target=dots_per_inch,
            quality=quality,
            bitonal=False,
        )  # shrink color and gray images
        if BITONAL_IMAGE_DPI:  # second pass for 1-bit images only
            document.rewrite_images(
                dpi_threshold=BITONAL_IMAGE_DPI + BITONAL_IMAGE_DPI // 10,
                dpi_target=BITONAL_IMAGE_DPI,
                color=False,
                gray=False,
                bitonal=True,
            )  # shrink very sharp black-and-white scans
        document.subset_fonts()  # keep only the used characters
        document.save(
            output_path,
            garbage=4,
            deflate=True,
            deflate_images=True,
            deflate_fonts=True,
            use_objstms=1,
        )  # drop unused data and deflate


# ---------------- Worker processes ----------------


def execute_in_worker(
    connection, function, arguments, log_level
):  # runs inside the worker
    configuration.LOG_LEVEL_NUMBER = log_level  # same level as the main process
    sys.stdout.reconfigure(errors="backslashreplace")  # odd names must not crash
    write_log_message(
        "DEBUG", f"Worker process started for {function.__name__}"
    )  # announce
    try:  # report every outcome
        connection.send(("ok", function(*arguments)))  # send the result
    except MemoryError:  # ran out of memory
        connection.send(("killed", "out of memory"))  # not the file's proven fault
    except Exception as error:  # the job failed
        if re.search(r"memory|alloc", str(error), re.IGNORECASE):  # library ran out
            connection.send(("killed", f"out of memory: {error}"))
            return
        connection.send(
            ("error", f"{type(error).__name__}: {error}")
        )  # send the reason
        write_log_message(
            "DEBUG", f"Worker failed:\n{traceback.format_exc()}"
        )  # log the step
    finally:  # in every case
        connection.close()  # close the pipe


def run_in_worker_process(
    label, timeout_seconds, function, *arguments
):  # returns (status, value)
    write_log_message(
        "DEBUG", f"[{label}] running (limit {timeout_seconds}s)"
    )  # announce
    started = get_current_time()  # start time
    context = multiprocessing.get_context("spawn")  # start a clean Python process
    receiver, sender = context.Pipe(duplex=False)  # one-way channel
    worker = context.Process(
        target=execute_in_worker,
        args=(sender, function, arguments, configuration.LOG_LEVEL_NUMBER),
        daemon=True,
    )  # define it
    worker.start()  # run it
    sender.close()  # this side only receives
    write_log_message(
        "DEBUG", f"[{label}] worker process {worker.pid} is running"
    )  # log the step
    try:  # always clean up the worker
        if not receiver.poll(timeout_seconds):  # no answer in time
            status, value = "timeout", "time limit reached"  # record the timeout
        else:  # an answer or a closed pipe
            try:  # reading may fail
                status, value = receiver.recv()  # read the answer
            except EOFError:  # the pipe closed without one
                status, value = "killed", "the worker process died"  # record the crash
    finally:  # in every case
        worker.join(5)  # give it time to end
        if worker.is_alive():  # still running
            worker.kill()  # force it to stop
            worker.join()  # collect it
        receiver.close()  # close the pipe
    if status != "ok":  # something went wrong
        write_log_message("WARN", f"[{label}] {status}: {value}")  # report it
    write_log_message(
        "DEBUG", f"[{label}] finished in {get_current_time() - started}s"
    )  # duration
    return status, value  # result for the caller


# ---------------- Network retry ----------------


def find_private_keys(location):  # a key file, or the keys in a folder
    location = os.path.expanduser(location)  # expand ~
    if not os.path.isdir(location):  # a single key file
        return [location]  # use it
    usual = [
        os.path.join(location, name) for name in ("id_ed25519", "id_ecdsa", "id_rsa")
    ]  # tried first
    others = sorted(
        path[:-4] for path in glob.glob(os.path.join(glob.escape(location), "*.pub"))
    )  # any key that has a .pub file
    return [
        path for path in dict.fromkeys(usual + others) if os.path.isfile(path)
    ]  # existing files, no duplicates


def get_ssh_settings():  # options handed to network workers
    return {  # plain data can be sent to a process
        "private_keys": (
            find_private_keys(configuration.SSH_KEY_PATH or "~/.ssh")
        ),  # keys to try
        "username": configuration.SSH_USERNAME,  # fallback user
        "use_agent": configuration.SSH_USE_AGENT,  # agent switch
    }  # end of the settings


def get_first_retry_delay():  # first pause
    return min(
        configuration.NETWORK_RETRY_DELAY_SECONDS,
        configuration.NETWORK_RETRY_MAX_DELAY_SECONDS,
    )  # capped


def get_next_retry_delay(delay):  # following pause
    return min(
        delay * 2, configuration.NETWORK_RETRY_MAX_DELAY_SECONDS
    )  # double, capped


def wait_before_retry(delay):  # pause between attempts
    write_log_message("INFO", f"Waiting {delay}s before trying again...")  # announce
    time.sleep(delay)  # wait


def retry_network_function(label, function, *arguments):  # value, or None = gave up
    attempt, delay = 0, get_first_retry_delay()
    while True:
        attempt += 1
        status, value = run_in_worker_process(
            label, configuration.GIT_NETWORK_TIMEOUT_SECONDS, function, *arguments
        )
        if status == "ok":
            return value or "ok"
        write_log_message("WARN", f"[{label}] attempt {attempt} failed.")
        if 0 < configuration.NETWORK_MAX_ATTEMPTS <= attempt:
            return None
        wait_before_retry(delay)
        delay = get_next_retry_delay(delay)


# ---------------- Extra logs ----------------


def follow_log_file(path):  # print lines added to another log
    label = os.path.basename(path)  # short name
    log_file, pending_text, first_opening = None, "", True  # reader state
    while True:  # runs until the script ends
        try:  # the file may vanish
            if log_file is None:  # not open
                log_file = open(path, errors="backslashreplace")  # open it
                if first_opening:  # at startup
                    log_file.seek(0, os.SEEK_END)  # skip old lines
            text = log_file.readline()  # read new text
            if text:  # something arrived
                pending_text += text  # collect it
                if pending_text.endswith("\n"):  # the line is complete
                    write_log_message(
                        "INFO", f"[{label}] {pending_text[:-1]}"
                    )  # print it
                    pending_text = ""  # start the next line
                continue  # read more
            status = os.stat(path)  # check the file on disk
            replaced = (
                status.st_ino != os.fstat(log_file.fileno()).st_ino
            )  # a new file took its name
            if replaced or status.st_size < log_file.tell():  # replaced or truncated
                log_file.close()  # close the old one
                log_file = None  # reopen next time
        except OSError:  # cannot read it now
            if log_file:  # it was open
                log_file.close()  # close it
            log_file = None  # reopen next time
        first_opening = False  # later openings start at the top
        time.sleep(1)  # wait for more text


def start_following_extra_logs():  # start one reader per file
    for pattern in configuration.EXTRA_LOG_FILES.split():  # space-separated names
        for path in sorted(glob.glob(pattern)) or [pattern]:  # expand wildcards
            write_log_message("INFO", f"Following other app's log: {path}")  # announce
            threading.Thread(
                target=follow_log_file, args=(path,), daemon=True
            ).start()  # background reader


# ---------------- Statistics ----------------


def log_statistics():  # totals so far
    saved = runtime_state.bytes_before - runtime_state.bytes_after  # bytes saved
    percent = (
        saved * 100 // runtime_state.bytes_before
        if runtime_state.bytes_before > 0
        else 0
    )  # share saved
    uptime = (
        get_current_time() - runtime_state.started if runtime_state.started else 0
    )  # running time
    write_log_message(
        "INFO", f"STATS: uptime={format_duration(uptime)} cycles={runtime_state.cycle}"
    )  # time
    write_log_message(
        "INFO",
        f"STATS: compressed={runtime_state.compressed} kept-original={runtime_state.kept}",
    )  # PDFs
    write_log_message(
        "INFO",
        f"STATS: oversized={runtime_state.oversized} deleted={runtime_state.deleted}",
    )  # problems
    write_log_message(
        "INFO",
        f"STATS: PDF size before={format_bytes(runtime_state.bytes_before)} after={format_bytes(runtime_state.bytes_after)} saved={format_bytes(saved)} ({percent}%)",
    )  # sizes
    write_log_message(
        "INFO",
        f"STATS: pushes={runtime_state.pushes} files-pushed={runtime_state.files_pushed} data-pushed={format_bytes(runtime_state.bytes_pushed)}",
    )  # uploads


def log_heartbeat_if_due(files, size, age):  # periodic sign of life
    current_time = get_current_time()  # now
    if (
        current_time - runtime_state.last_heartbeat < configuration.HEARTBEAT_SECONDS
    ):  # too early
        return  # nothing to do
    runtime_state.last_heartbeat = current_time  # restart the interval
    write_log_message(
        "INFO",
        f"HEARTBEAT: files={files}/{configuration.MAX_BATCH_SIZE}, bytes={size}/{configuration.MAX_BATCH_BYTES}",
    )  # batch
    write_log_message(
        "INFO",
        f"HEARTBEAT: time={age}s/{configuration.MAX_SECONDS_BETWEEN_PUSHES}s",
    )  # timer
    write_log_message(
        "INFO",
        f"HEARTBEAT: free disk repository={get_available_megabytes('.')} MB temporary={get_available_megabytes(runtime_state.work_directory)} MB",
    )  # disk
    log_statistics()  # totals


# ---------------- Startup checks ----------------


def find_repository_root(directory):  # folder holding .git, or "" if none
    directory = os.path.realpath(directory)
    while not os.path.exists(os.path.join(directory, ".git")):
        if directory == os.path.dirname(directory):
            return ""
        directory = os.path.dirname(directory)
    return directory


def acquire_single_instance_lock():  # one process per repository, no lock file
    found = find_repository_root(configuration.REPOSITORY_DIRECTORY)
    target = found or configuration.REPOSITORY_DIRECTORY  # .git folder if present
    checksum = calculate_checksum(os.fsencode(os.path.realpath(target)))
    name = f"\0auto-sync-{checksum}"  # leading NUL: Linux abstract socket, not a file
    runtime_state.lock_socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:  # the kernel lets only one process bind a name
        runtime_state.lock_socket.bind(name)  # freed automatically when we exit
    except OSError as error:
        raise FatalError(f"Cannot lock; another instance is probably running: {error}")


def enter_repository_root():  # open the repository
    root = find_repository_root(configuration.REPOSITORY_DIRECTORY)
    if not root:
        raise FatalError(
            f"'{configuration.REPOSITORY_DIRECTORY}' is not inside a Git repository."
        )
    os.chdir(root)  # paths are relative to it
    repository = Repo(root)
    runtime_state.repository = repository
    write_log_message("INFO", f"Watching repository: {root}")
    if repository.open_index().has_conflicts():
        raise FatalError("The repository has unresolved conflicts.")
    if any(
        os.path.isdir(os.path.join(repository.controldir(), name))
        for name in ("rebase-merge", "rebase-apply")
    ):
        raise FatalError("A rebase is unfinished; finish or abort it first.")
    try:  # the file is optional
        with open(".gitattributes", errors="replace") as attributes_file:
            if "filter=lfs" in attributes_file.read():
                raise FatalError(
                    "This repository uses Git LFS, which is not supported."
                )
    except FileNotFoundError:
        pass


def prepare_atomic_staging_directory():  # folder for safe replacement
    runtime_state.staging_directory = os.path.join(
        runtime_state.repository.controldir(), "auto-sync-tmp"
    )  # inside .git
    os.makedirs(runtime_state.staging_directory, exist_ok=True)  # create it
    for leftover in glob.glob(
        os.path.join(glob.escape(runtime_state.staging_directory), "replace.*")
    ):  # old files
        remove_file(leftover)  # delete them
    write_log_message(
        "INFO", f"Atomic replacement folder: {runtime_state.staging_directory}"
    )  # announce


def get_config_value(section, name):  # text from the Git configuration, or ""
    try:
        return runtime_state.repository.get_config_stack().get(section, name).decode()
    except KeyError:
        return ""


def get_upstream_branch():  # current branch and where it is pushed
    references = runtime_state.repository.refs
    head = references.get_symrefs().get(b"HEAD", b"")
    if not head.startswith(b"refs/heads/") or head not in references:
        raise FatalError("Check out a branch that has at least one commit.")
    branch = head[len(b"refs/heads/") :].decode()
    remote = get_config_value((b"branch", branch.encode()), b"remote")
    merge = get_config_value((b"branch", branch.encode()), b"merge").encode()
    short = merge.removeprefix(b"refs/heads/").decode()
    tracking = f"refs/remotes/{remote}/{short}".encode()
    if not remote or not merge or tracking not in references:
        raise FatalError(
            "The current branch has no upstream. Run: git push -u origin <branch>"
        )
    return SimpleNamespace(
        branch=branch,
        remote=remote,
        merge=merge,
        tracking=tracking,
        name=f"{remote}/{short}",
        url=get_config_value((b"remote", remote.encode()), b"url"),
        push_url=get_config_value((b"remote", remote.encode()), b"pushurl"),
    )


def count_commits(include, exclude):  # commits reachable from one but not the other
    walker = runtime_state.repository.get_walker(include=[include], exclude=[exclude])
    return sum(1 for _ in walker)


def to_ssh_url(url, username):  # http(s) URL -> SSH form; others unchanged
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https"):
        return url
    # any HTTPS user name, password and port are dropped
    return f"{username}@{parts.netloc.rsplit('@', 1)[-1].split(':')[0]}:{parts.path.strip('/')}"


def convert_remote_to_ssh(remote_name):  # saved in the repository's Git config
    config = runtime_state.repository.get_config()
    section = (b"remote", remote_name.encode())
    for key in (b"url", b"pushurl"):
        try:
            url = config.get(section, key).decode()
        except KeyError:
            continue
        new_url = to_ssh_url(url, configuration.SSH_USERNAME)
        if new_url != url:
            config.set(section, key, new_url.encode())
            config.write_to_path()
            write_log_message(
                "INFO", f"Changed {key.decode()} of '{remote_name}' to {new_url}"
            )


def verify_remote_access():  # test the login early
    remote = get_upstream_branch().remote
    convert_remote_to_ssh(remote)  # HTTPS becomes SSH
    upstream = get_upstream_branch()
    for url in filter(None, (upstream.url, upstream.push_url)):
        if not parse_ssh_url(url):
            raise FatalError(
                f"Remote '{remote}' is not SSH. "
                f"Run: git remote set-url {remote} git@HOST:USER/REPO.git"
            )  # stop without printing the URL, which may hold a password
    write_log_message(
        "INFO", f"Upstream branch: {upstream.name}; remote URL: {upstream.url}"
    )
    if configuration.SSH_KEY_PATH and not os.path.exists(
        os.path.expanduser(configuration.SSH_KEY_PATH)
    ):
        raise FatalError(f"SSH_KEY_PATH '{configuration.SSH_KEY_PATH}' does not exist.")
    result = retry_network_function(
        "list remote",
        list_remote,
        runtime_state.repository.path,
        upstream.url,
        get_ssh_settings(),
    )
    if not result:
        raise FatalError(f"Cannot reach remote '{remote}'.")
    if result == "mismatch":
        raise FatalError(
            "The local and remote repositories use different hash formats "
            "(SHA-1 and SHA-256). Use a remote with the same format."
        )


def verify_free_disk_space():  # a full disk could damage files
    repository_free = get_available_megabytes(".")  # repository disk
    work_free = get_available_megabytes(runtime_state.work_directory)  # temporary disk
    if repository_free < configuration.MIN_FREE_DISK_MB:  # too little
        raise FatalError(
            f"Only {repository_free} MB free where the repository lives."
        )  # stop
    if work_free < configuration.MIN_FREE_DISK_MB:  # too little
        raise FatalError(
            f"Only {work_free} MB free in the temporary directory."
        )  # stop
    write_log_message(
        "DEBUG",
        f"Disk space OK: repository {repository_free} MB, temporary {work_free} MB, minimum {configuration.MIN_FREE_DISK_MB} MB",
    )  # report


def log_environment_report():  # details for troubleshooting
    try:  # the user may have no name
        user_name = pwd.getpwuid(os.getuid()).pw_name  # look it up
    except KeyError:  # unknown user
        user_name = str(os.getuid())  # use the number
    write_log_message(
        "INFO",
        f"PID {os.getpid()}, user {user_name}, host {platform.node() or 'unknown'}",
    )  # process
    write_log_message(
        "INFO",
        f"System: {platform.system()} {platform.release()}, Python {platform.python_version()}",
    )  # system
    write_log_message(
        "INFO",
        f"Packages: dulwich {importlib.metadata.version('dulwich')}, paramiko {paramiko.__version__}, PyMuPDF {pymupdf.__version__}, psutil {psutil.__version__}",
    )  # packages
    write_log_message(
        "INFO",
        f"Resources: {len(os.sched_getaffinity(0))} CPU core(s), {get_available_memory_megabytes()} MB memory",
    )  # hardware
    write_log_message(
        "INFO",
        f"Git: branch {get_upstream_branch().branch}, "
        f"HEAD {runtime_state.repository.head().decode()[:7]}, "
        f"object format {runtime_state.repository.object_format.name}",
    )
    pending = get_paths_with_status(WORKTREE_CHANGED | WORKTREE_DELETED | STAGED_ANY)
    write_log_message("INFO", f"Changes pending at startup: {len(pending)} file(s)")


# ---------------- Git helpers ----------------

WORKTREE_CHANGED, WORKTREE_DELETED, STAGED_PRESENT, STAGED_DELETED = 1, 2, 4, 8
STAGED_ANY = STAGED_PRESENT | STAGED_DELETED


def get_paths_with_status(flags):  # paths matching the flags
    result = porcelain.status(runtime_state.repository.path, untracked_files="all")
    found = {}
    for name in [os.fsdecode(path) for path in result.unstaged]:
        found[name] = WORKTREE_CHANGED if os.path.lexists(name) else WORKTREE_DELETED
    for name in map(os.fsdecode, result.untracked):
        found[name] = found.get(name, 0) | WORKTREE_CHANGED
    for kind, paths in result.staged.items():
        bit = STAGED_DELETED if kind == "delete" else STAGED_PRESENT
        for name in map(os.fsdecode, paths):
            found[name] = found.get(name, 0) | bit
    return [
        path
        for path, status in found.items()
        if status & flags and (os.path.islink(path) or not os.path.isdir(path))
    ]


def is_tracked(path):  # does Git know the file?
    return os.fsencode(path) in runtime_state.repository.open_index()


def count_staged_files():  # files waiting for a commit
    return len(get_paths_with_status(STAGED_ANY))  # count them


def count_staged_bytes():  # size of staged files
    signatures = map(
        get_file_signature, get_paths_with_status(STAGED_PRESENT)
    )  # sizes from disk
    return sum(signature[1] for signature in signatures if signature)  # total


def stage_paths(paths, failure_message):  # like "git add", including deletions
    try:
        runtime_state.repository.get_worktree().stage(paths)
    except Exception as error:
        raise FatalError(f"{failure_message} ({error})")
    for path in paths:
        write_log_message("DEBUG", f"[stage] '{path}'")


def add_local_ignore_rule(rule):  # ignore without editing .gitignore
    exclude_path = os.path.join(runtime_state.repository.commondir(), "info", "exclude")
    os.makedirs(os.path.dirname(exclude_path), exist_ok=True)  # make its folder
    try:  # it may not exist yet
        with open(exclude_path, "rb") as exclude_file:  # open for reading
            content = exclude_file.read()  # current rules
    except FileNotFoundError:  # no file
        content = b""  # no rules
    encoded_rule = os.fsencode(rule)  # as bytes
    if encoded_rule in content.split(b"\n"):  # already listed
        return  # no duplicate
    with open(exclude_path, "ab") as exclude_file:  # open for appending
        if content and not content.endswith(b"\n"):  # unfinished last line
            exclude_file.write(b"\n")  # end it
        exclude_file.write(encoded_rule + b"\n")  # add the rule
    write_log_message("INFO", f"Added local ignore rule '{rule}'")  # report


def exclude_oversized_file(path):  # GitHub would refuse it
    escaped_path = re.sub(r"([\]\[\\*?])", r"\\\1", path)  # escape wildcard characters
    escaped_path = re.sub(r" \Z", r"\\ ", escaped_path)  # escape a trailing space
    add_local_ignore_rule(f"/{escaped_path}")  # anchor at the top folder
    write_log_message(
        "WARN", f"'{path}' exceeds the GitHub size limit and will not be uploaded."
    )  # report


# ---------------- Choosing files ----------------


def is_open_elsewhere(path):  # is another process using the file?
    target = os.path.realpath(path)  # full real path
    for process in psutil.process_iter():  # every process
        try:  # some cannot be inspected
            if any(
                open_file.path == target for open_file in process.open_files()
            ):  # it has the file
                return True  # in use
        except (psutil.Error, OSError):  # no access or already gone
            continue  # next process
    return False  # not in use


def is_pdf_finished_downloading(path):  # complete and unused?
    signature = get_file_signature(path)  # time and size
    if signature is None:  # gone
        write_decision_message(f"DENIED '{path}': file no longer exists")  # report
        return False  # not ready
    age = get_current_time() - signature[0]  # seconds since modified
    if os.path.exists(f"{path}.part"):  # download in progress
        write_decision_message(
            f"DENIED '{path}' (modified {age}s ago): a .part file exists"
        )  # report
        return False  # not ready
    if age < configuration.PDF_SETTLE_SECONDS:  # changed recently
        write_decision_message(
            f"DENIED '{path}' (modified {age}s ago): changed too recently"
        )  # report
        return False  # not ready
    write_log_message(
        "DEBUG", f"Checking whether any process has '{path}' open"
    )  # log the step
    if is_open_elsewhere(path):  # still open
        write_decision_message(
            f"DENIED '{path}' (modified {age}s ago): another process has it open"
        )  # report
        return False  # not ready
    return True  # ready


def list_pdfs_to_compress(limit):  # ready PDFs, smallest first
    candidates = []  # possible files
    current_time = get_current_time()  # now
    for path in filter(
        is_pdf, get_paths_with_status(WORKTREE_CHANGED)
    ):  # new or changed PDFs
        signature = get_file_signature(path)  # time and size
        if signature is None:  # gone
            continue  # skip
        modified, size = signature  # split the pair
        if current_time - modified < configuration.PDF_SETTLE_SECONDS:  # too new
            write_decision_message(f"DENIED '{path}': changed too recently")  # report
            continue  # skip
        if runtime_state.skipped_pdfs.get(path) == signature:  # unchanged since skipped
            continue
        write_log_message(
            "DEBUG",
            f"Candidate PDF '{path}': {format_bytes(size)}, last changed {current_time - modified}s ago",
        )  # log the step
        candidates.append((size, os.fsencode(path), path))  # sort key and path
    approved_paths = []  # accepted files
    write_log_message(
        "DEBUG", f"PDF search: {len(candidates)} candidate(s), room for {limit}"
    )  # log the step
    for _, _, path in sorted(candidates):  # smallest first
        if len(approved_paths) >= limit:  # batch full
            break  # stop
        if is_pdf_finished_downloading(path):  # passes the checks
            write_decision_message(f"APPROVED '{path}': ready to compress")  # report
            approved_paths.append(path)  # accept
    return approved_paths  # result


def list_other_changed_files(room_files, room_bytes):  # non-PDF changes and deletions
    paths = [
        path for path in get_paths_with_status(WORKTREE_CHANGED) if not is_pdf(path)
    ]  # changes
    paths += get_paths_with_status(WORKTREE_DELETED)  # deletions of any type
    write_log_message(
        "DEBUG",
        f"Non-PDF search: {len(paths)} change(s), room for {room_files} file(s) and {format_bytes(max(room_bytes, 0))}",
    )  # log the step
    approved_paths = []  # accepted files
    for path in sorted(set(paths), key=os.fsencode):  # stable order
        if not os.path.lexists(path):  # missing from disk
            if not is_tracked(path):  # never known to Git
                write_decision_message(
                    f"DENIED '{path}': disappeared before it could be staged"
                )  # report
            elif room_files > 0:  # deletion fits
                write_decision_message(f"APPROVED '{path}': deleted file")  # report
                room_files -= 1  # use one place
                approved_paths.append(path)  # accept
            else:  # no room
                write_decision_message(f"DENIED '{path}': batch is full")  # report
            continue  # next path
        signature = get_file_signature(path)  # time and size
        if signature is None:  # gone
            continue  # skip
        modified, size = signature  # split the pair
        if get_current_time() - modified < configuration.PDF_SETTLE_SECONDS:  # too new
            write_decision_message(f"DENIED '{path}': changed too recently")  # report
        elif size > configuration.GITHUB_MAX_FILE_BYTES:  # too large
            if not is_tracked(path):  # untracked files can be ignored
                exclude_oversized_file(path)  # ignore it
            write_decision_message(
                f"DENIED '{path}': over the GitHub file limit"
            )  # report
        elif room_files <= 0 or room_bytes <= 0:  # batch full
            write_decision_message(f"DENIED '{path}': batch is full")  # report
        else:  # all checks passed
            write_decision_message(f"APPROVED '{path}'")  # report
            room_files -= 1  # use one place
            room_bytes -= size  # use the space
            approved_paths.append(path)  # accept
    return approved_paths  # result


# ---------------- PDF validation and compression ----------------


def describe_page_sizes(sizes):  # text such as "595x842 pt x 60"
    return ", ".join(
        f"{width}x{height} pt x {count}"
        for (width, height), count in collections.Counter(sizes).items()
    )  # one entry per page size


def validate_pdf_before_opening(
    path,
):  # quick checks on the raw bytes: (verdict, reason)
    try:  # reading may fail
        if os.path.getsize(path) == 0:  # a zero-byte file is never valid
            return 1, "file is empty (0 bytes)"  # damaged
        with open(path, "rb") as pdf_file:  # read without parsing the PDF
            beginning = pdf_file.read(1024)  # the header must be near the start
    except OSError as error:  # permission or disk problem
        return 2, f"cannot be read: {error}"  # proves nothing, so keep the file
    if b"%PDF-" not in beginning:  # not a PDF at all
        return 1, "PDF header is missing"  # damaged
    return 0, ""  # go on to the full check


def validate_source_pdf(path, label):  # check and log a PDF
    status, result = run_in_worker_process(
        f"check {label}", configuration.PDF_TIMEOUT_SECONDS, inspect_pdf_file, path
    )  # inspect
    if status != "ok":  # the check itself failed
        result = {
            "verdict": 2,
            "reason": result,
            "sizes": [],
            "text": [],
            "signed": False,
        }  # proves nothing
    if result["verdict"] == 1:  # damaged
        write_log_message(
            "WARN", f"INVALID PDF '{label}': {result['reason']}"
        )  # report
    elif result["verdict"] == 2:  # unchecked
        write_log_message(
            "WARN", f"UNCHECKED '{label}': {result['reason']}; file kept"
        )  # report
    else:  # valid
        size = os.path.getsize(path)  # file size
        pages = len(result["sizes"])  # page count
        write_log_message(
            "INFO",
            f"VALID PDF '{label}': file {format_bytes(size)}, {pages} page(s), average {format_bytes(size // pages)} per page, page sizes: {describe_page_sizes(result['sizes'])}",
        )  # report
    return result  # findings


def handle_invalid_pdf(path, signature, verdict):  # delete or skip a bad PDF
    if (
        verdict != 1  # not proven damaged
        or not configuration.DELETE_INVALID_PDFS  # deletion is off
        or os.path.islink(path)  # never delete a link
    ):
        runtime_state.skipped_pdfs[path] = signature  # leave it until it changes
        write_log_message("WARN", f"SKIPPED bad PDF '{path}': not deleted")  # report
        return  # keep the file
    if get_file_signature(path) != signature or not is_pdf_finished_downloading(path):
        return  # changed or in use; check again later
    try:  # deletion may fail
        remove_file(path)  # delete
    except OSError as error:  # failure
        raise FatalError(f"Failed to delete '{path}': {error}.")  # stop
    runtime_state.deleted += 1  # count it
    write_log_message("WARN", f"DELETED bad PDF '{path}'")  # report


def compare_page_text(before, after, label):  # True if every page kept its text
    changed = 0
    for number, (old, new) in enumerate(zip(before, after), 1):
        if old == new:
            verdict = "kept"
        else:
            verdict = "LOST" if new[0] < old[0] else "CHANGED"
            changed += 1
        write_log_message(
            "INFO" if old == new else "WARN",
            f"TEXT '{label}' page {number}: {old[0]} -> {new[0]} characters ({verdict})",
        )
    write_log_message(
        "INFO",
        f"TEXT TOTAL '{label}': {sum(c for c, _ in before)} -> "
        f"{sum(c for c, _ in after)} characters, {changed} page(s) differ",
    )
    return len(before) == len(after) and not changed


def compress_with_retries(source_path, output_path, source, label):  # 0, 1, 2 or 3
    stopped = False  # True once any attempt ran out of time or memory
    delay = get_first_retry_delay()
    for attempt in range(1, configuration.MAX_COMPRESSION_ATTEMPTS + 1):
        remove_file(output_path)  # remove a previous copy
        status, _ = run_in_worker_process(
            f"compress {label}",
            configuration.COMPRESSION_TIMEOUT_SECONDS,
            compress_pdf,
            source_path,
            output_path,
            configuration.PDF_IMAGE_DPI,
            configuration.PDF_IMAGE_QUALITY,
        )  # compress in a worker
        if status == "ok":
            copy = validate_source_pdf(output_path, f"{label} compressed")
            if copy["verdict"] == 0 and copy["sizes"] == source["sizes"]:
                if compare_page_text(source["text"], copy["text"], label):
                    return 0  # good copy
                remove_file(output_path)
                return 3  # text differs; repeating would give the same result
            stopped |= copy["verdict"] == 2  # the check itself could not finish
        else:
            stopped |= status in ("timeout", "killed")
        write_log_message(
            "WARN",
            f"NO GOOD COPY '{label}': attempt {attempt}/{configuration.MAX_COMPRESSION_ATTEMPTS}",
        )  # report
        if attempt < configuration.MAX_COMPRESSION_ATTEMPTS:
            wait_before_retry(delay)  # memory may be free again later
            delay = get_next_retry_delay(delay)
    remove_file(output_path)  # leave no bad copy
    return 2 if stopped else 1  # only clearly bad copies count against the file


def replace_original_atomically(
    compressed_path, target_path, expected_signature
):  # one rename
    staging_path = ""  # not created yet
    try:  # leave the original alone on errors
        handle, staging_path = tempfile.mkstemp(
            prefix="replace.", dir=runtime_state.staging_directory
        )  # new file
        os.close(handle)  # only the name is needed
        if (
            os.stat(runtime_state.staging_directory).st_dev
            != os.lstat(target_path).st_dev
        ):  # other disk
            write_log_message(
                "WARN",
                f"'{target_path}': replacement will not be atomic (other filesystem).",
            )  # warn
        write_log_message(
            "DEBUG", f"Preparing replacement file {staging_path}"
        )  # log the step
        shutil.copyfile(compressed_path, staging_path)  # copy the content
        shutil.copymode(target_path, staging_path)  # copy the permissions
        if not filecmp.cmp(compressed_path, staging_path, shallow=False):
            write_log_message("WARN", f"REPLACE SKIPPED '{target_path}': bad copy")
            return False  # keep the original
        if get_file_signature(target_path) != expected_signature:  # original changed
            write_log_message(
                "WARN", f"REPLACE SKIPPED '{target_path}': the original changed"
            )  # report
            return False  # keep it
        write_log_message(
            "DEBUG", f"Renaming the checked copy over {target_path}"
        )  # log the step
        shutil.move(staging_path, target_path)  # rename over the original
        return True  # replaced
    except OSError as error:  # file system failure
        write_log_message("WARN", f"REPLACE FAILED '{target_path}': {error}")  # report
        return False  # original untouched
    finally:  # in every case
        if staging_path:  # a file was created
            remove_file(staging_path)  # remove any leftover


def test_compressor():  # prove the library works before deleting
    source_path = os.path.join(runtime_state.work_directory, "selftest.pdf")
    with pymupdf.open() as document:  # new document
        document.new_page()  # one blank page
        document.save(source_path)  # write it
    status, _ = run_in_worker_process(
        "self test",
        configuration.PDF_TIMEOUT_SECONDS,
        compress_pdf,
        source_path,
        source_path + ".out",
        configuration.PDF_IMAGE_DPI,
        configuration.PDF_IMAGE_QUALITY,
    )  # compress it
    if status != "ok":  # even this failed
        raise FatalError("PyMuPDF itself is failing; no PDF was deleted.")  # stop


def compress_and_stage_pdf(path, position):  # process one PDF
    input_path = os.path.join(runtime_state.work_directory, "input.pdf")  # private copy
    output_path = os.path.join(runtime_state.work_directory, "output.pdf")  # result
    signature = get_file_signature(path)  # state before work
    original_size = signature[1]  # size before
    write_log_message(
        "INFO", f"COMPRESSING {position} '{path}' ({format_bytes(original_size)})"
    )  # announce
    verdict, reason = validate_pdf_before_opening(path)  # quick check
    if verdict != 0:  # failed
        write_log_message("WARN", f"PRE-CHECK FAILED '{path}': {reason}")  # report
        handle_invalid_pdf(path, signature, verdict)  # delete or skip
        return  # never open it
    try:  # always remove the temporary files
        shutil.copyfile(path, input_path)  # never read the live file
        source = validate_source_pdf(input_path, path)  # full check
        if source["verdict"] != 0:  # not usable
            handle_invalid_pdf(path, signature, source["verdict"])  # delete or skip
            return
        final_size = original_size  # unless replaced
        if source["signed"]:  # compressed like any other PDF
            write_log_message(
                "WARN", f"SIGNED PDF '{path}': compressing makes its signature invalid"
            )
        result = compress_with_retries(input_path, output_path, source, path)
        if get_file_signature(path) != signature:  # changed meanwhile
            write_log_message("WARN", f"'{path}' changed; it will be handled later.")
            return
        if result == 1:  # bad on every attempt
            verify_free_disk_space()  # a full disk must not cause deletion
            test_compressor()  # nor a broken library
            handle_invalid_pdf(path, signature, 1)  # give up on this PDF
            return
        if result == 2:  # out of time or memory: do not upload it uncompressed
            runtime_state.skipped_pdfs[path] = signature  # retried after restart
            write_log_message(
                "WARN", f"NOT UPLOADED '{path}': compression did not finish"
            )
            return
        compressed = get_file_signature(output_path) if result == 0 else None
        if result == 3:  # the original is uploaded so no text is lost
            write_log_message("WARN", f"KEPT ORIGINAL '{path}': text would change")
        elif compressed[1] >= original_size:  # no usable gain
            write_log_message("INFO", f"KEPT ORIGINAL '{path}': no smaller copy")
        elif replace_original_atomically(output_path, path, signature):
            final_size = compressed[1]  # new size
            runtime_state.compressed += 1  # count it
            write_log_message(
                "INFO",
                f"COMPRESSED '{path}': {format_bytes(original_size)} -> {format_bytes(final_size)}",
            )
        else:  # replacement failed; try again later
            return
    finally:
        remove_file(input_path)  # clean up
        remove_file(output_path)  # clean up
    runtime_state.kept += final_size == original_size  # count unchanged files
    runtime_state.bytes_before += original_size  # totals
    runtime_state.bytes_after += final_size
    if final_size > configuration.GITHUB_MAX_FILE_BYTES:  # too large to upload
        exclude_oversized_file(path)  # ignore it
        runtime_state.oversized += 1  # count it
        runtime_state.skipped_pdfs[path] = get_file_signature(path)  # leave it
        return
    stage_paths([path], f"Failed to stage '{path}'.")  # mark as processed


def compress_pending_pdfs():  # compress until the batch is full
    room = configuration.MAX_BATCH_SIZE - count_staged_files()  # places left
    if room <= 0:  # batch full
        return
    pending_paths = list_pdfs_to_compress(room)  # ready files
    if not pending_paths:
        return
    write_log_message("INFO", f"Found {len(pending_paths)} PDF(s) to compress.")
    verify_free_disk_space()  # check before heavy work
    for index, path in enumerate(pending_paths, 1):  # one by one
        if count_staged_bytes() >= configuration.MAX_BATCH_BYTES:  # size limit
            write_log_message("INFO", "Batch size limit reached; the rest waits.")
            break
        if os.path.isfile(path) and is_pdf_finished_downloading(path):  # check again
            compress_and_stage_pdf(path, f"[{index}/{len(pending_paths)}]")


# ---------------- Commit and push ----------------


def get_batch_figures():  # (staged files, staged bytes, seconds since last push)
    return (
        count_staged_files(),
        count_staged_bytes(),
        get_current_time() - runtime_state.last_push,
    )


def is_batch_ready(files, size, age):  # has a push limit been reached?
    if (
        files < configuration.MAX_BATCH_SIZE
        and size < configuration.MAX_BATCH_BYTES
        and age < configuration.MAX_SECONDS_BETWEEN_PUSHES
    ):
        return False  # wait
    write_log_message("INFO", f"Push trigger: {files} files, {size} bytes, {age}s")
    return True


def stage_other_changed_files():  # stage everything else
    room = configuration.MAX_BATCH_SIZE - count_staged_files()  # places left
    if room <= 0:  # batch full
        return  # nothing to do
    paths = list_other_changed_files(
        room, configuration.MAX_BATCH_BYTES - count_staged_bytes()
    )  # choose
    if not paths:  # none
        return  # nothing to do
    write_log_message("INFO", f"Staging {len(paths)} non-PDF change(s)...")  # announce
    stage_paths(paths, "Failed to stage additional files.")  # stage them


def get_identity():  # "Name <email>" from the Git configuration
    name = get_config_value((b"user",), b"name")
    email = get_config_value((b"user",), b"email")
    if not name or not email:
        raise FatalError("Set user.name and user.email in your Git configuration.")
    return f"{name} <{email}>".encode()


def commit_staged_batch():  # record the batch
    paths = get_paths_with_status(STAGED_ANY)  # staged files
    timestamp = time.strftime(
        "%Y-%m-%d %H:%M:%S UTC", time.gmtime()
    )  # current UTC time
    message = f"Auto-sync commit ({len(paths)} files) - {timestamp}"  # commit message
    for path in paths:  # each file
        write_log_message("DEBUG", f"[commit-file] {path}")  # list it
    identity = get_identity()
    write_log_message("INFO", f"Creating commit: {message}")
    try:
        commit_id = runtime_state.repository.get_worktree().commit(
            message=message.encode(), author=identity, committer=identity
        )
    except Exception as error:
        raise FatalError(f"Git commit failed: {error}")
    write_log_message("INFO", f"Commit created: {commit_id.decode()[:7]}")


def get_tree_files(commit_id):  # path -> (mode, object id) of one commit
    store = runtime_state.repository.object_store
    tree = runtime_state.repository[commit_id].tree
    return {e.path: (e.mode, e.sha) for e in iter_tree_contents(store, tree)}


def replay_commit(commit_id, tip):  # the commit's changes on top of tip
    repository = runtime_state.repository
    original = repository[commit_id]
    base = get_tree_files(original.parents[0])
    theirs, ours = get_tree_files(commit_id), get_tree_files(tip)
    merged = dict(ours)
    for path in base.keys() | theirs.keys():
        if base.get(path) == theirs.get(path):
            continue  # this commit did not change it
        if ours.get(path) not in (base.get(path), theirs.get(path)):
            raise FatalError("Rebase conflict while pulling; a person must resolve it.")
        if path in theirs:
            merged[path] = theirs[path]
        else:
            merged.pop(path, None)
    if merged == ours:
        return tip  # already upstream
    commit = Commit()
    commit.tree = commit_tree(
        repository.object_store,
        [(path, sha, mode) for path, (mode, sha) in merged.items()],
        repository.object_format,  # without this, the tree id is SHA-1
    )
    commit.parents = [tip]
    commit.author = original.author
    commit.author_time = original.author_time
    commit.author_timezone = original.author_timezone
    commit.committer = get_identity()
    commit.commit_time = get_current_time()
    commit.commit_timezone = 0
    commit.message = original.message
    repository.object_store.add_object(commit)
    return commit.get_id(repository.object_format)


def update_working_files(old_id, new_id):  # like a checkout that never loses edits
    repository = runtime_state.repository
    old, new = get_tree_files(old_id), get_tree_files(new_id)
    changed = sorted(p for p in old.keys() | new.keys() if old.get(p) != new.get(p))
    dirty = set(get_paths_with_status(15))  # every kind of local change
    for path in changed:
        name = os.fsdecode(path)
        if name in dirty or (path not in old and os.path.lexists(name)):
            raise FatalError(
                f"Uncommitted '{name}' clashes with an incoming change; nothing was changed."
            )
    index = repository.open_index()
    for path in changed:  # deletions first, so a folder can replace a file
        if path not in new:
            name = os.fsdecode(path)
            remove_file(name)
            del index[path]
            if os.path.dirname(name):
                try:
                    os.removedirs(os.path.dirname(name))
                except OSError:
                    pass  # the folder is not empty
    for path in changed:
        if path in new:
            mode, sha = new[path]
            name = os.fsdecode(path)
            os.makedirs(os.path.dirname(name) or ".", exist_ok=True)
            remove_file(name)
            status = build_file_from_blob(repository[sha], mode, os.fsencode(name))
            index[path] = index_entry_from_stat(status, sha, mode=mode)
    index.write()


def rebase_onto_upstream():  # replay local commits on the remote ones
    repository = runtime_state.repository
    upstream = get_upstream_branch()
    local_id, upstream_id = repository.head(), repository.refs[upstream.tracking]
    if count_commits(upstream_id, local_id) == 0:  # nothing new remotely
        return
    walker = repository.get_walker(
        include=[local_id], exclude=[upstream_id], order="topo", reverse=True
    )
    tip = upstream_id
    for entry in walker:  # oldest first
        if len(entry.commit.parents) != 1:
            raise FatalError(
                "A local merge commit cannot be rebased; a person must resolve it."
            )
        tip = replay_commit(entry.commit.get_id(repository.object_format), tip)
    update_working_files(local_id, tip)
    repository.refs.set_if_equals(b"HEAD", local_id, tip)
    write_log_message(
        "INFO", f"Rebased onto {upstream.name}: HEAD is now {tip.decode()[:7]}"
    )


def pull_and_push_once():  # one synchronisation attempt
    upstream = get_upstream_branch()
    write_log_message(
        "INFO", f"Synchronizing branch '{upstream.branch}' with '{upstream.name}'"
    )
    root = runtime_state.repository.path
    for label, function, url in (
        ("fetch", fetch_remote, upstream.url),
        ("push", push_remote, upstream.push_url or upstream.url),
    ):
        if label == "push":
            rebase_onto_upstream()
        status, _ = run_in_worker_process(
            label,
            configuration.GIT_NETWORK_TIMEOUT_SECONDS,
            function,
            root,
            url,
            get_ssh_settings(),
            upstream.merge,
            upstream.tracking,
        )
        if status != "ok":
            return False
    return True


def synchronize_with_remote():  # repeat until it works
    attempt, delay = 0, get_first_retry_delay()  # counters
    while True:  # loop until return
        attempt += 1  # count
        if pull_and_push_once():  # success
            return  # done
        write_log_message("WARN", f"Pull/push failed (attempt {attempt}).")  # report
        if 0 < configuration.NETWORK_MAX_ATTEMPTS <= attempt:  # limit reached
            raise FatalError(
                f"Pull/push still failing after {attempt} attempts."
            )  # stop
        wait_before_retry(delay)  # pause
        delay = get_next_retry_delay(delay)  # longer next time


def push_batch():  # commit and upload
    stage_other_changed_files()  # fill remaining room
    file_count = count_staged_files()  # files to commit
    if file_count == 0:  # nothing
        write_log_message("INFO", "Nothing staged; resetting the push timer.")  # report
        runtime_state.last_push = get_current_time()  # restart the timer
        return  # done
    batch_bytes = count_staged_bytes()  # batch size
    started = get_current_time()  # start time
    write_log_message(
        "INFO", f"PUSH STARTING: {file_count} file(s), {format_bytes(batch_bytes)}"
    )  # announce
    commit_staged_batch()  # commit once
    synchronize_with_remote()  # upload with retries
    runtime_state.pushes += 1  # count the push
    runtime_state.files_pushed += file_count  # add files
    runtime_state.bytes_pushed += batch_bytes  # add bytes
    runtime_state.last_push = get_current_time()  # restart the timer
    write_log_message(
        "SUCCESS",
        f"PUSH COMPLETE: {file_count} file(s) in {runtime_state.last_push - started}s",
    )  # report
    log_statistics()  # totals


# ---------------- Main ----------------


def run_synchronization():  # startup and main loop
    apply_options()  # load settings
    write_log_message("INFO", "Auto git sync starting.")  # first message
    acquire_single_instance_lock()  # one copy only
    enter_repository_root()  # open the repository
    prepare_atomic_staging_directory()  # replacement folder
    verify_remote_access()  # test the login
    runtime_state.work_directory = tempfile.mkdtemp(
        prefix="auto-sync.", dir=os.environ.get("TMPDIR") or "/tmp"
    )  # scratch
    start_following_extra_logs()  # other logs
    log_all_options()  # show settings
    log_environment_report()  # show details
    verify_free_disk_space()  # disk check
    head = runtime_state.repository.head()
    tracking = runtime_state.repository.refs[get_upstream_branch().tracking]
    if count_commits(head, tracking) > 0:  # left unpushed by an earlier run
        synchronize_with_remote()  # push them
    write_log_message("INFO", "Startup complete; watching for changes")  # log the step
    runtime_state.started = runtime_state.last_push = runtime_state.last_heartbeat = (
        get_current_time()
    )  # start timers
    while True:  # until stopped
        runtime_state.cycle += 1  # count the pass
        write_log_message(
            "DEBUG", f"----- Cycle {runtime_state.cycle} started -----"
        )  # log the step
        compress_pending_pdfs()  # step 1: PDFs
        stage_other_changed_files()  # step 2: other files
        figures = get_batch_figures()  # step 3: figures
        if is_batch_ready(*figures):  # step 4: limit reached
            push_batch()  # commit and push
        log_heartbeat_if_due(*figures)  # status line
        write_log_message(
            "DEBUG",
            f"Cycle {runtime_state.cycle} finished; sleeping {configuration.CHECK_INTERVAL_SECONDS}s",
        )  # log the step
        time.sleep(configuration.CHECK_INTERVAL_SECONDS)  # pause


def clean_up(exit_code):  # runs however the script ends
    if not runtime_state.work_directory:  # nothing was started
        return  # done
    write_log_message("INFO", f"Shutting down with exit code {exit_code}.")  # report
    if runtime_state.started:  # the loop ran
        log_statistics()  # final totals
    shutil.rmtree(runtime_state.work_directory, ignore_errors=True)  # delete it


def raise_stop_signal(signal_number, frame):  # signal handler
    raise StopSignal()  # leave the main loop


def main():  # entry point
    if len(sys.argv) > 1:  # arguments given
        print(
            f"upload.py: this script takes no arguments (got: {' '.join(sys.argv[1:])}).",
            file=sys.stderr,
        )  # explain
        return 2  # wrong usage
    for stream in (sys.stdout, sys.stderr):  # both outputs
        stream.reconfigure(errors="backslashreplace")  # odd names must not crash
    signal.signal(signal.SIGINT, raise_stop_signal)  # Ctrl+C
    signal.signal(signal.SIGTERM, raise_stop_signal)  # service stop
    exit_code = 1  # assume failure
    try:  # catch every ending
        run_synchronization()  # do the work
    except StopSignal:  # asked to stop
        write_log_message("WARN", "Stop signal received.")  # report
        exit_code = 130  # usual code
    except FatalError as error:  # known serious problem
        write_log_message("FATAL", f"{error} Exiting immediately.")  # report
    except SystemExit as error:  # option error
        exit_code = error.code  # keep its code
    except Exception:  # anything unexpected
        write_log_message(
            "FATAL", f"Unexpected error:\n{traceback.format_exc()}"
        )  # details
    finally:  # always
        clean_up(exit_code)  # tidy up
    return exit_code  # result


if __name__ == "__main__":  # run directly, not as a worker
    sys.exit(main())  # start
