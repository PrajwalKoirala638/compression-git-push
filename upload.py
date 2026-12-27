#!/usr/bin/env python3
# Auto Git Sync (exits on any error; network errors are retried).
#
# 1. Compresses each new or modified PDF (smallest first) with PyMuPDF, then stages it.
# 2. Uses the Git index as the "already compressed" marker.
# 3. Stages all other files as they are. Ignore patterns belong in .gitignore.
# 4. Pushes at 100 files, about 1 GB, or 12 hours, whichever comes first.
# 5. Commits before pulling. Retries failed pulls and pushes with a growing wait.
# 6. Compresses a PDF only when it is completely downloaded.
# 7. PDFs with more than 25 pages are compressed in blocks of 25 pages and merged.
# 8. A damaged PDF is DELETED (also when Git tracks it). A PDF that gives a bad
#    compressed copy 3 times is also DELETED. Nothing is restored from Git.
# 9. One copy runs per repository, with one PDF worker process at a time.
#
# Run: python3 upload.py   (no arguments; change settings with environment variables)
# Install: pip install --upgrade pymupdf pygit2 psutil
# No external programs are run.
#
# SSH keys (~/.ssh/config is NOT read):
#   SSH_KEY_PATH        private key file (empty = id_ed25519, id_ecdsa, id_rsa in ~/.ssh)
#   SSH_PUBLIC_KEY_PATH public key file (empty = private key path + .pub)
#   SSH_KEY_PASSPHRASE  passphrase of the private key (never printed)
#   SSH_USERNAME        user name when the remote URL has none (default git)
#   SSH_USE_AGENT       1 = try the keys in ssh-agent first
# The host name and port come from the remote URL; host keys from ~/.ssh/known_hosts.
# HTTPS remotes use GIT_USERNAME and GIT_TOKEN.
# Git hooks, commit signing, Git LFS and submodules are not supported.

import fcntl  # file locking
import glob  # wildcard file name matching
import multiprocessing  # worker processes with time limits
import os  # files, paths and environment variables
import platform  # operating system details
import pwd  # user name lookup
import re  # regular expressions
import shutil  # file copying, moving and disk usage
import signal  # handling of stop signals
import sys  # arguments, output streams and exit
import tempfile  # temporary files and folders
import threading  # background log readers
import time  # clock and sleeping
import traceback  # details of unexpected errors
from types import SimpleNamespace  # simple object with named attributes

try:  # these packages are not part of Python
    import psutil  # finds files that other processes have open
    import pygit2  # Git operations without the git program
    import pymupdf  # PDF checking, compression, splitting and merging
except ImportError as import_error:  # one of them is missing
    sys.exit(
        f"upload.py: missing package ({import_error.name}). Run: pip install pymupdf pygit2 psutil"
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
        "75",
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
        "PDF_CHUNK_PAGES",
        "25",
        "positive",
        "Larger PDFs are split into blocks of this many pages",
    ),  # block size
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
        "Time limit for one check or merge",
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
        "INVALID_PDF_DELETE_AFTER_SECONDS",
        "0",
        "number",
        "Age a damaged PDF needs before deletion",
    ),  # deletion wait
    (
        "LOG_EVERY_SKIPPED_PDF",
        "1",
        "boolean",
        "1 = log every skipped PDF",
    ),  # skip messages
    (
        "LOG_LEVEL_NUMBER",
        "1",
        "level",
        "1=DEBUG (everything), 2=INFO, 3=WARN, 4=FATAL",
    ),  # verbosity
    (
        "SSH_KEY_PATH",
        "",
        "text",
        "Private SSH key (empty = the usual files in ~/.ssh)",
    ),  # private key
    (
        "SSH_PUBLIC_KEY_PATH",
        "",
        "text",
        "Public SSH key (empty = private key + .pub)",
    ),  # public key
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
    (
        "LOCK_FILE",
        "auto",
        "text",
        "Lock file that prevents two copies running",
    ),  # lock file
)  # end of the option table

LEVEL_NUMBERS = {
    "TRACE": 0,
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
option_sources = {}  # where each option value came from

runtime_state = SimpleNamespace(  # values that change while the script runs
    options_applied=False,  # True once all options are loaded
    work_directory="",  # private temporary folder
    staging_directory="",  # folder for atomic replacement
    lock_handle=None,  # open lock file
    repository=None,  # pygit2 repository object
    invalid_pdfs={},  # path -> signature of PDFs skipped until they change
    invalid_due={},  # path -> time of deletion (0 = keep)
    started=0,  # time the main loop began
    last_push=0,  # time of the last push
    last_heartbeat=0,  # time of the last status line
    cycle=0,  # passes through the main loop
    staged_files=0,  # files now staged
    staged_bytes=0,  # bytes now staged
    seconds_since_push=0,  # age of the last push
    compressed=0,  # PDFs made smaller
    split=0,  # PDFs compressed in blocks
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
        source = (
            "environment" if name in os.environ else "default"
        )  # origin of the value
        value = os.environ.get(name, default)  # environment wins
        if value == "auto" and name == "REPOSITORY_DIRECTORY":  # not chosen
            value = os.getcwd()  # use the current folder
        elif value == "auto" and name == "LOCK_FILE":  # not chosen
            found = pygit2.discover_repository(
                configuration.REPOSITORY_DIRECTORY
            )  # find the Git folder
            root = (
                pygit2.Repository(found).workdir.rstrip("/")
                if found
                else configuration.REPOSITORY_DIRECTORY
            )  # top folder
            checksum = calculate_checksum(
                os.fsencode(root)
            )  # separates same-named repositories
            value = f"/tmp/auto-sync-{root.rsplit('/', 1)[-1]}-{checksum}.lock"  # same name as the Bash script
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
        option_sources[name] = source  # store its origin
    runtime_state.options_applied = True  # cleanup may now run


def log_all_options():  # show every setting
    write_log_message("INFO", "===== OPTIONS =====")  # heading
    for name, default, _, description in OPTION_DEFINITIONS:  # every option
        value = getattr(configuration, name)  # value in use
        write_log_message(
            "INFO",
            f"OPTION {name}='{value}' [default '{default}'; from {option_sources[name]}] {description}",
        )  # one line
    write_log_message("INFO", "===== END OF OPTIONS =====")  # closing line


# ---------------- Network work (runs in a worker process) ----------------


class RemoteCallbacks(pygit2.RemoteCallbacks):  # supplies keys and collects rejections
    def __init__(self, ssh_settings):  # receive the SSH options
        super().__init__()  # set up the base class
        self.ssh_settings = ssh_settings  # key paths, user and agent switch
        self.ssh_credentials = None  # keys still to be offered
        self.password_attempts = 0  # HTTPS tries so far
        self.rejected_references = []  # branches the server refused
        self.last_progress_time = 0.0  # limits progress messages

    def generate_ssh_credentials(self, username):  # one credential at a time
        if self.ssh_settings["use_agent"] and os.environ.get(
            "SSH_AUTH_SOCK"
        ):  # an agent is running
            write_log_message(
                "DEBUG", f"Offering the keys held by ssh-agent as user {username}"
            )  # log the step
            yield pygit2.KeypairFromAgent(username)  # offer its keys first
        for private_key in self.ssh_settings["private_keys"]:  # then each key file
            private_key = os.path.expanduser(private_key)  # expand ~
            if not os.path.isfile(private_key):  # no such file
                write_log_message(
                    "DEBUG", f"SSH key file {private_key} does not exist; skipping it"
                )  # log the step
                continue  # try the next one
            public_key = os.path.expanduser(
                self.ssh_settings["public_key"] or f"{private_key}.pub"
            )  # public half
            if not os.path.isfile(public_key):  # no public key file
                public_key = None  # derive it from the private key
            passphrase = os.environ.get(
                "SSH_KEY_PASSPHRASE", ""
            )  # read here so it is never logged
            write_log_message(
                "DEBUG", f"Offering SSH key file {private_key}"
            )  # log the step
            yield pygit2.Keypair(
                username, public_key, private_key, passphrase
            )  # offer this key

    def credentials(self, url, username_from_url, allowed_types):  # called by libgit2
        username = username_from_url or self.ssh_settings["username"]  # the URL wins
        if (
            allowed_types & pygit2.enums.CredentialType.USERNAME
        ):  # only a name is wanted
            return pygit2.Username(username)  # send the name
        if allowed_types & pygit2.enums.CredentialType.SSH_KEY:  # an SSH key is wanted
            if self.ssh_credentials is None:  # first request
                self.ssh_credentials = self.generate_ssh_credentials(
                    username
                )  # prepare the list
            credential = next(self.ssh_credentials, None)  # take the next key
            if credential:  # one is left
                return credential  # offer it
        elif (
            allowed_types & pygit2.enums.CredentialType.USERPASS_PLAINTEXT
        ):  # HTTPS login
            self.password_attempts += 1  # count the try
            if self.password_attempts == 1 and os.environ.get(
                "GIT_TOKEN"
            ):  # try the token once
                return pygit2.UserPass(
                    os.environ.get("GIT_USERNAME", username), os.environ["GIT_TOKEN"]
                )  # send it
        raise pygit2.GitError(
            "authentication failed: no (more) usable credentials"
        )  # give up

    def sideband_progress(self, text):  # messages sent by the server
        write_log_message("DEBUG", f"Server says: {text.strip()}")  # show them

    def transfer_progress(self, statistics):  # download progress
        finished = (
            statistics.received_objects == statistics.total_objects
        )  # last update
        if (
            finished or time.time() - self.last_progress_time >= 1
        ):  # at most once a second
            self.last_progress_time = time.time()  # remember when
            write_log_message(
                "DEBUG",
                f"Downloading: {statistics.received_objects}/{statistics.total_objects} objects, {format_bytes(statistics.received_bytes)}",
            )  # report

    def push_transfer_progress(
        self, objects_pushed, total_objects, bytes_pushed
    ):  # upload progress
        if (
            objects_pushed == total_objects
            or time.time() - self.last_progress_time >= 1
        ):  # at most once a second
            self.last_progress_time = time.time()  # remember when
            write_log_message(
                "DEBUG",
                f"Uploading: {objects_pushed}/{total_objects} objects, {format_bytes(bytes_pushed)}",
            )  # report

    def push_update_reference(
        self, reference_name, message
    ):  # server answer per branch
        write_log_message(
            "DEBUG", f"Server answered for {reference_name}: {message or 'accepted'}"
        )  # report
        if message is not None:  # the branch was refused
            self.rejected_references.append(
                f"{reference_name}: {message}"
            )  # remember why


def list_remote(git_directory, remote_name, ssh_settings):  # test the connection
    remote = pygit2.Repository(git_directory).remotes[remote_name]  # open the remote
    write_log_message(
        "DEBUG", f"Connecting to remote '{remote_name}' to list its branches"
    )  # log the step
    listing = (
        getattr(remote, "list_heads", None) or remote.ls_remotes
    )  # name differs between versions
    listing(callbacks=RemoteCallbacks(ssh_settings))  # ask for the branch list


def fetch_remote(git_directory, remote_name, ssh_settings):  # download new commits
    remote = pygit2.Repository(git_directory).remotes[remote_name]  # open the remote
    write_log_message("DEBUG", f"Fetching from remote '{remote_name}'")  # log the step
    remote.fetch(callbacks=RemoteCallbacks(ssh_settings))  # fetch


def push_remote(
    git_directory, remote_name, reference_specification, ssh_settings
):  # upload commits
    remote = pygit2.Repository(git_directory).remotes[remote_name]  # open the remote
    callbacks = RemoteCallbacks(ssh_settings)  # keys and rejection list
    write_log_message(
        "DEBUG", f"Pushing {reference_specification} to '{remote_name}'"
    )  # log the step
    remote.push([reference_specification], callbacks=callbacks)  # push the branch
    if callbacks.rejected_references:  # the server refused it
        raise pygit2.GitError(
            "push rejected: " + "; ".join(callbacks.rejected_references)
        )  # report failure


# ---------------- PDF work (runs in a worker process) ----------------


def inspect_pdf_file(path):  # verdict: 0 = valid, 1 = damaged, 2 = unchecked
    result = {"verdict": 2, "reason": "", "pages": 0, "sizes": []}  # default answer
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
        result["pages"] = document.page_count  # number of pages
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
        elif result["pages"] == 0:  # empty document
            result.update(verdict=1, reason="no pages")  # damaged
        else:  # nothing wrong
            result["verdict"] = 0  # valid
    return result  # hand back the findings


def save_pdf(document, path):  # save compactly
    document.save(
        path, garbage=4, deflate=True, use_objstms=1
    )  # drop unused data and deflate


def compress_page_range(
    source_path, output_path, first_page, last_page, dots_per_inch, quality
):  # compress pages
    with pymupdf.open(source_path, filetype="pdf") as document:  # open the source
        write_log_message(
            "DEBUG", f"Opened {source_path} to compress pages {first_page}-{last_page}"
        )  # log the step
        if last_page - first_page + 1 != document.page_count:  # only a block is wanted
            document.select(range(first_page - 1, last_page))  # keep those pages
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
        )  # shrink images
        write_log_message(
            "DEBUG", "Images done; removing unused font characters"
        )  # log the step
        document.subset_fonts()  # keep only the used characters
        save_pdf(document, output_path)  # write the copy
        write_log_message(
            "DEBUG",
            f"Saved {output_path}: {format_bytes(os.path.getsize(output_path))}",
        )  # log the step


def merge_pdf_files(chunk_paths, output_path, source_path):  # join the blocks
    with pymupdf.open() as merged_document:  # new empty document
        for chunk_path in chunk_paths:  # blocks in order
            write_log_message("DEBUG", f"Merging block {chunk_path}")  # log the step
            with pymupdf.open(chunk_path) as chunk_document:  # open the block
                merged_document.insert_pdf(chunk_document)  # append its pages
        with pymupdf.open(source_path) as original_document:  # open the original
            merged_document.set_metadata(
                original_document.metadata
            )  # copy title and author
            table_of_contents = original_document.get_toc()  # read the bookmarks
            if table_of_contents:  # there are some
                merged_document.set_toc(table_of_contents)  # restore them
        save_pdf(merged_document, output_path)  # write the result
        write_log_message(
            "DEBUG", f"Merged file saved: {format_bytes(os.path.getsize(output_path))}"
        )  # log the step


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


def get_ssh_settings():  # options handed to network workers
    default_keys = [
        "~/.ssh/id_ed25519",
        "~/.ssh/id_ecdsa",
        "~/.ssh/id_rsa",
    ]  # usual key files
    return {  # plain data can be sent to a process
        "private_keys": (
            [configuration.SSH_KEY_PATH] if configuration.SSH_KEY_PATH else default_keys
        ),  # keys to try
        "public_key": configuration.SSH_PUBLIC_KEY_PATH,  # optional public key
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


def retry_network_function(label, function, *arguments):  # repeat until it works
    attempt, delay = 0, get_first_retry_delay()  # counters
    while True:  # loop until return
        attempt += 1  # count the attempt
        status, _ = run_in_worker_process(
            label, configuration.GIT_NETWORK_TIMEOUT_SECONDS, function, *arguments
        )  # try
        if status == "ok":  # it worked
            return True  # success
        write_log_message("WARN", f"[{label}] attempt {attempt} failed.")  # report
        if 0 < configuration.NETWORK_MAX_ATTEMPTS <= attempt:  # limit reached
            return False  # give up
        wait_before_retry(delay)  # pause
        delay = get_next_retry_delay(delay)  # wait longer next time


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
        f"STATS: compressed={runtime_state.compressed} (split={runtime_state.split}) kept-original={runtime_state.kept}",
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


def log_heartbeat_if_due():  # periodic sign of life
    current_time = get_current_time()  # now
    if (
        current_time - runtime_state.last_heartbeat < configuration.HEARTBEAT_SECONDS
    ):  # too early
        return  # nothing to do
    runtime_state.last_heartbeat = current_time  # restart the interval
    write_log_message(
        "INFO",
        f"HEARTBEAT: files={runtime_state.staged_files}/{configuration.MAX_BATCH_SIZE}, bytes={runtime_state.staged_bytes}/{configuration.MAX_BATCH_BYTES}",
    )  # batch
    write_log_message(
        "INFO",
        f"HEARTBEAT: time={runtime_state.seconds_since_push}s/{configuration.MAX_SECONDS_BETWEEN_PUSHES}s",
    )  # timer
    write_log_message(
        "INFO",
        f"HEARTBEAT: free disk repository={get_available_megabytes('.')} MB temporary={get_available_megabytes(runtime_state.work_directory)} MB",
    )  # disk
    log_statistics()  # totals


# ---------------- Startup checks ----------------


def acquire_single_instance_lock():  # allow only one copy
    runtime_state.lock_handle = open(
        configuration.LOCK_FILE, "a"
    )  # stays open while running
    try:  # another copy may hold it
        fcntl.flock(
            runtime_state.lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB
        )  # lock without waiting
        write_log_message(
            "DEBUG", f"Lock acquired: {configuration.LOCK_FILE}"
        )  # log the step
    except BlockingIOError:  # already locked
        raise FatalError(
            f"Another instance is already running (lock file {configuration.LOCK_FILE})."
        )  # stop


def enter_repository_root():  # open the repository
    write_log_message(
        "DEBUG", f"Looking for a Git repository at {configuration.REPOSITORY_DIRECTORY}"
    )  # log the step
    found = pygit2.discover_repository(
        configuration.REPOSITORY_DIRECTORY
    )  # find the Git folder
    if (
        not found or pygit2.Repository(found).workdir is None
    ):  # none, or no working files
        raise FatalError(
            f"'{configuration.REPOSITORY_DIRECTORY}' is not inside a Git repository."
        )  # stop
    repository = pygit2.Repository(found)  # open it
    runtime_state.repository = repository  # keep it
    root = repository.workdir.rstrip("/")  # top folder
    os.chdir(root)  # paths are relative to it
    write_log_message("INFO", f"Watching repository: {root}")  # announce
    if repository.index.conflicts:  # unresolved merge
        raise FatalError("The repository has unresolved conflicts.")  # stop
    if any(
        os.path.isdir(os.path.join(repository.path, name))
        for name in ("rebase-merge", "rebase-apply")
    ):  # rebase
        raise FatalError("A rebase is unfinished; finish or abort it first.")  # stop
    try:  # the file is optional
        with open(".gitattributes", errors="replace") as attributes_file:  # open it
            if "filter=lfs" in attributes_file.read():  # Git LFS is configured
                raise FatalError(
                    "This repository uses Git LFS, which is not supported."
                )  # stop
    except FileNotFoundError:  # no such file
        pass  # that is fine


def prepare_atomic_staging_directory():  # folder for safe replacement
    runtime_state.staging_directory = os.path.join(
        runtime_state.repository.path, "auto-sync-tmp"
    )  # inside .git
    os.makedirs(runtime_state.staging_directory, exist_ok=True)  # create it
    for leftover in glob.glob(
        os.path.join(glob.escape(runtime_state.staging_directory), "replace.*")
    ):  # old files
        remove_file(leftover)  # delete them
    write_log_message(
        "INFO", f"Atomic replacement folder: {runtime_state.staging_directory}"
    )  # announce


def get_upstream_branch():  # local branch and its upstream
    repository = runtime_state.repository  # short reference
    if repository.head_is_unborn or repository.head_is_detached:  # no usable branch
        raise FatalError("Check out a branch that has at least one commit.")  # stop
    branch = repository.branches.local[repository.head.shorthand]  # current branch
    if branch.upstream is None:  # nothing to push to
        raise FatalError(
            "The current branch has no upstream. Run: git push -u origin <branch>"
        )  # stop
    return branch, branch.upstream  # both


def verify_remote_access():  # test the login early
    _, upstream = get_upstream_branch()  # the upstream
    remote = runtime_state.repository.remotes[upstream.remote_name]  # its remote
    safe_url = re.sub(r"//[^/@]*@", "//***@", remote.url)  # hide tokens
    write_log_message(
        "INFO", f"Upstream branch: {upstream.shorthand}; remote URL: {safe_url}"
    )  # announce
    if configuration.SSH_KEY_PATH and not os.path.isfile(
        os.path.expanduser(configuration.SSH_KEY_PATH)
    ):  # wrong path
        raise FatalError(
            f"SSH_KEY_PATH '{configuration.SSH_KEY_PATH}' does not exist."
        )  # stop
    write_log_message(
        "INFO", f"Testing the connection and login to '{remote.name}'"
    )  # log the step
    if not retry_network_function(
        "list remote",
        list_remote,
        runtime_state.repository.path,
        remote.name,
        get_ssh_settings(),
    ):  # connect
        raise FatalError(f"Cannot reach remote '{remote.name}'.")  # stop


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
    repository = runtime_state.repository  # short reference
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
        f"Packages: pygit2 {pygit2.__version__}, PyMuPDF {pymupdf.__version__}, psutil {psutil.__version__}",
    )  # packages
    write_log_message(
        "INFO",
        f"Resources: {len(os.sched_getaffinity(0))} CPU core(s), {get_available_memory_megabytes()} MB memory",
    )  # hardware
    write_log_message(
        "INFO",
        f"Git: branch {repository.head.shorthand}, HEAD {str(repository.head.target)[:7]}",
    )  # position
    write_log_message(
        "INFO",
        f"Changes pending at startup: {len(repository.status(untracked_files='all'))} file(s)",
    )  # changes


# ---------------- Git helpers ----------------

WORKTREE_CHANGED = (
    pygit2.GIT_STATUS_WT_NEW
    | pygit2.GIT_STATUS_WT_MODIFIED
    | pygit2.GIT_STATUS_WT_TYPECHANGE
)  # not staged
STAGED_PRESENT = (
    pygit2.GIT_STATUS_INDEX_NEW
    | pygit2.GIT_STATUS_INDEX_MODIFIED
    | pygit2.GIT_STATUS_INDEX_TYPECHANGE
)  # staged files
STAGED_ANY = (
    STAGED_PRESENT | pygit2.GIT_STATUS_INDEX_DELETED
)  # including staged deletions


def get_paths_with_status(flags):  # paths matching the flags
    runtime_state.repository.index.read(False)  # notice outside changes
    statuses = runtime_state.repository.status(untracked_files="all")  # all changes
    return [  # collect matches
        path
        for path, status in statuses.items()  # each changed path
        if status & flags
        and (os.path.islink(path) or not os.path.isdir(path))  # folders are submodules
    ]  # end of the list


def is_tracked(path):  # does Git know the file?
    return path in runtime_state.repository.index  # look in the index


def count_staged_files():  # files waiting for a commit
    return len(get_paths_with_status(STAGED_ANY))  # count them


def count_staged_bytes():  # size of staged files
    signatures = map(
        get_file_signature, get_paths_with_status(STAGED_PRESENT)
    )  # sizes from disk
    return sum(signature[1] for signature in signatures if signature)  # total


def stage_paths(paths, failure_message):  # like "git add"
    try:  # staging may fail
        index = runtime_state.repository.index  # staging area
        index.read(False)  # load the current state
        for path in paths:  # each file
            if os.path.lexists(path):  # it exists
                index.add(path)  # stage it
                write_log_message("DEBUG", f"[stage] add '{path}'")  # report
            elif path in index:  # it was deleted
                index.remove(path)  # stage the deletion
                write_log_message("DEBUG", f"[stage] remove '{path}'")  # report
        index.write()  # save the staging area
    except (pygit2.GitError, OSError) as error:  # failure
        raise FatalError(f"{failure_message} ({error})")  # stop


def add_local_ignore_rule(rule):  # ignore without editing .gitignore
    git_directory = runtime_state.repository.path  # .git folder
    try:  # linked worktrees share another folder
        with open(
            os.path.join(git_directory, "commondir")
        ) as common_file:  # pointer file
            git_directory = os.path.join(
                git_directory, common_file.read().strip()
            )  # follow it
    except FileNotFoundError:  # normal repository
        pass  # keep .git
    exclude_path = os.path.join(git_directory, "info", "exclude")  # private ignore file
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
            if configuration.LOG_EVERY_SKIPPED_PDF:  # messages wanted
                write_decision_message(
                    f"DENIED '{path}': changed too recently"
                )  # report
            continue  # skip
        if runtime_state.invalid_pdfs.get(path) == signature:  # known bad and unchanged
            due = runtime_state.invalid_due.get(path, 0)  # deletion time
            if not (due > 0 and current_time >= due):  # not yet due
                write_log_message(
                    "DEBUG",
                    f"Skipping '{path}': it failed a check and has not changed since",
                )  # log the step
                continue  # skip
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
    paths += get_paths_with_status(
        pygit2.GIT_STATUS_WT_DELETED
    )  # deletions of any type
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
    counts = {}  # pages per size
    for size in sizes:  # each page
        counts[size] = counts.get(size, 0) + 1  # count it
    return ", ".join(
        f"{width}x{height} pt x {count}" for (width, height), count in counts.items()
    )  # join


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
            "pages": 0,
            "sizes": [],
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
        average = format_bytes(size // result["pages"])  # size per page
        write_log_message(
            "INFO",
            f"VALID PDF '{label}': file {format_bytes(size)}, {result['pages']} page(s), average {average} per page, page sizes: {describe_page_sizes(result['sizes'])}",
        )  # report
    return result  # findings


def validate_compressed_pdf(path, expected_sizes, label):  # check a file we wrote
    result = validate_source_pdf(path, label)  # damage check
    if result["verdict"] != 0:  # not valid
        return False  # reject
    if result["sizes"] != expected_sizes:  # pages differ
        write_log_message(
            "WARN", f"VALIDATION FAILED '{label}': page count or page sizes differ"
        )  # report
        return False  # reject
    return True  # accept


def delete_bad_pdf(path):  # remove or skip a bad PDF
    if not configuration.DELETE_INVALID_PDFS or os.path.islink(
        path
    ):  # deletion off, or a link
        runtime_state.invalid_pdfs[path] = get_file_signature(
            path
        )  # skip until changed
        runtime_state.invalid_due[path] = 0  # never delete
        write_log_message("WARN", f"SKIPPED bad PDF '{path}': not deleted")  # report
        return  # keep the file
    try:  # deletion may fail
        remove_file(path)  # delete
    except OSError as error:  # failure
        raise FatalError(f"Failed to delete '{path}': {error}.")  # stop
    runtime_state.invalid_pdfs.pop(path, None)  # forget it
    runtime_state.invalid_due.pop(path, None)  # forget its timer
    runtime_state.deleted += 1  # count it
    write_log_message("WARN", f"DELETED bad PDF '{path}'")  # report


def handle_invalid_pdf(path, signature, verdict):  # after a failed check
    due = 0  # 0 = never delete
    if (
        verdict == 1 and configuration.DELETE_INVALID_PDFS and not os.path.islink(path)
    ):  # proven damage
        due = (
            signature[0] + configuration.INVALID_PDF_DELETE_AFTER_SECONDS
        )  # deletion time
    runtime_state.invalid_pdfs[path] = signature  # do not retry until changed
    runtime_state.invalid_due[path] = due  # remember the time
    if due <= 0 or get_current_time() < due:  # not due
        return  # wait
    if get_file_signature(path) != signature:  # it changed
        return  # check again later
    if not is_pdf_finished_downloading(path):  # in use
        return  # wait
    delete_bad_pdf(path)  # delete it


def compress_with_retries(
    source_path, output_path, first_page, last_page, sizes, label
):  # 0 good, 1 bad, 2 stopped
    expected_sizes = sizes[first_page - 1 : last_page]  # pages the copy must have
    result = 1  # assume failure
    for attempt in range(
        1, configuration.MAX_COMPRESSION_ATTEMPTS + 1
    ):  # limited tries
        remove_file(output_path)  # remove a previous copy
        write_log_message(
            "DEBUG",
            f"Compression attempt {attempt}/{configuration.MAX_COMPRESSION_ATTEMPTS}: {label}",
        )  # log the step
        status, _ = run_in_worker_process(  # compress in a worker
            f"compress {label}",
            configuration.COMPRESSION_TIMEOUT_SECONDS,
            compress_page_range,  # job and limit
            source_path,
            output_path,
            first_page,
            last_page,  # files and pages
            configuration.PDF_IMAGE_DPI,
            configuration.PDF_IMAGE_QUALITY,
        )  # image settings
        if status == "ok" and validate_compressed_pdf(
            output_path, expected_sizes, f"{label} compressed"
        ):  # good
            return 0  # success
        result = (
            2 if status in ("timeout", "killed") else 1
        )  # a stop does not prove a bad file
        write_log_message(
            "WARN",
            f"BAD COPY '{label}': attempt {attempt}/{configuration.MAX_COMPRESSION_ATTEMPTS}",
        )  # report
    remove_file(output_path)  # leave no bad copy
    return result  # reason


def compress_in_chunks(path, source_path, output_path, sizes):  # split, compress, merge
    block_size, page_total = configuration.PDF_CHUNK_PAGES, len(sizes)  # numbers
    write_log_message(
        "INFO",
        f"SPLIT COMPRESSION '{path}': {page_total} pages in blocks of {block_size}",
    )  # announce
    with tempfile.TemporaryDirectory(
        prefix="split.", dir=runtime_state.work_directory
    ) as chunk_directory:  # scratch
        chunk_paths = []  # finished blocks
        for first_page in range(1, page_total + 1, block_size):  # each block
            last_page = min(first_page + block_size - 1, page_total)  # its end
            chunk_path = os.path.join(chunk_directory, f"{first_page}.pdf")  # its file
            label = f"{path} pages {first_page}-{last_page}"  # its name
            result = compress_with_retries(
                source_path, chunk_path, first_page, last_page, sizes, label
            )  # compress
            if result != 0:  # failed
                return result  # pass the reason on
            chunk_paths.append(chunk_path)  # keep the order
        for attempt in range(
            1, configuration.MAX_COMPRESSION_ATTEMPTS + 1
        ):  # limited merge tries
            remove_file(output_path)  # remove a previous result
            status, _ = run_in_worker_process(
                f"merge {path}",
                configuration.PDF_TIMEOUT_SECONDS,
                merge_pdf_files,
                chunk_paths,
                output_path,
                source_path,
            )  # merge
            if status == "ok" and validate_compressed_pdf(
                output_path, sizes, f"{path} merged"
            ):  # good
                return 0  # success
            write_log_message(
                "WARN",
                f"BAD MERGE '{path}': attempt {attempt}/{configuration.MAX_COMPRESSION_ATTEMPTS}",
            )  # report
            remove_file(output_path)  # delete the bad copy
    return 1  # every merge failed


def replace_original_atomically(
    compressed_path, target_path, expected_signature, sizes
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
        if not validate_compressed_pdf(
            staging_path, sizes, f"{target_path} replacement"
        ):  # check again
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
    write_log_message(
        "DEBUG", "Testing that compression still works before any deletion"
    )  # log the step
    source_path = os.path.join(
        runtime_state.work_directory, "selftest.pdf"
    )  # test file
    with pymupdf.open() as document:  # new document
        document.new_page()  # one blank page
        document.save(source_path)  # write it
    status, _ = run_in_worker_process(
        "self test",
        configuration.PDF_TIMEOUT_SECONDS,
        compress_page_range,
        source_path,
        source_path + ".out",
        1,
        1,
        configuration.PDF_IMAGE_DPI,
        configuration.PDF_IMAGE_QUALITY,
    )  # compress it
    if status != "ok":  # even this failed
        raise FatalError("PyMuPDF itself is failing; no PDF was deleted.")  # stop


def compress_and_stage_pdf(path, position):  # process one PDF
    input_path = os.path.join(runtime_state.work_directory, "input.pdf")  # private copy
    output_path = os.path.join(
        runtime_state.work_directory, "output.pdf"
    )  # compressed result
    signature = get_file_signature(path)  # state before work
    write_log_message("DEBUG", f"File state before work: {signature}")  # log the step
    original_size = signature[1]  # size before
    write_log_message(
        "INFO", f"COMPRESSING {position} '{path}' ({format_bytes(original_size)})"
    )  # announce
    write_log_message(
        "DEBUG", f"Step 1/4 '{path}': checking the file before opening it"
    )  # log the step
    verdict, reason = validate_pdf_before_opening(
        path
    )  # check before opening or copying
    if verdict != 0:  # failed the quick check
        write_log_message("WARN", f"PRE-CHECK FAILED '{path}': {reason}")  # report
        handle_invalid_pdf(path, signature, verdict)  # delete or skip
        return  # never open or compress it
    write_log_message(
        "DEBUG", f"Step 2/4 '{path}': copying to {input_path} and checking it fully"
    )  # log the step
    shutil.copyfile(path, input_path)  # never read the live file
    remove_file(output_path)  # clear old output
    source_result = validate_source_pdf(input_path, path)  # check first
    if source_result["verdict"] != 0:  # not usable
        remove_file(input_path)  # delete the copy
        handle_invalid_pdf(path, signature, source_result["verdict"])  # delete or skip
        return  # done
    sizes = source_result["sizes"]  # page sizes
    write_log_message(
        "DEBUG", f"Step 3/4 '{path}': compressing {len(sizes)} page(s)"
    )  # log the step
    used_split = len(sizes) > configuration.PDF_CHUNK_PAGES  # large document?
    if used_split:  # yes
        result = compress_in_chunks(path, input_path, output_path, sizes)  # in blocks
    else:  # no
        result = compress_with_retries(
            input_path, output_path, 1, len(sizes), sizes, path
        )  # at once
    if get_file_signature(path) != signature:  # changed meanwhile
        write_log_message(
            "WARN", f"'{path}' changed during compression; it will be handled later."
        )  # report
        remove_file(input_path)  # delete the copy
        remove_file(output_path)  # delete the result
        return  # try later
    write_log_message(
        "DEBUG", f"Step 4/4 '{path}': verifying the result"
    )  # log the step
    usable = True  # may the result be used?
    if result == 1:  # bad on every attempt
        verify_free_disk_space()  # a full disk must not cause deletion
        test_compressor()  # nor a broken library
        remove_file(input_path)  # delete the copy
        remove_file(output_path)  # delete the result
        delete_bad_pdf(path)  # give up on this PDF
        return  # done
    if result != 0:  # timed out or killed
        write_log_message(
            "WARN", f"'{path}': compression was stopped; keeping the original"
        )  # report
        usable = False  # keep the original
    output_signature = get_file_signature(output_path)  # result details
    compressed_size = output_signature[1] if output_signature else 0  # result size
    write_log_message(
        "DEBUG",
        f"Size comparison '{path}': original {format_bytes(original_size)}, compressed {format_bytes(compressed_size)}",
    )  # log the step
    runtime_state.bytes_before += original_size  # add to the total
    if usable:  # final check
        usable = validate_compressed_pdf(
            output_path, sizes, f"{path} final"
        )  # pages must match
    replaced = replace_failed = False  # nothing done yet
    if usable and compressed_size < original_size:  # worth replacing
        replaced = replace_original_atomically(
            output_path, path, signature, sizes
        )  # replace
        replace_failed = not replaced  # remember a failure
    if replaced:  # compressed
        runtime_state.compressed += 1  # count it
        runtime_state.split += int(used_split)  # count split ones
        runtime_state.bytes_after += compressed_size  # add new size
        write_log_message(
            "INFO",
            f"COMPRESSED '{path}': {format_bytes(original_size)} -> {format_bytes(compressed_size)}",
        )  # report
    else:  # unchanged
        runtime_state.kept += 1  # count it
        runtime_state.bytes_after += original_size  # add old size
        if replace_failed:  # replacement failed
            write_log_message(
                "WARN", f"KEPT ORIGINAL '{path}': replacement did not complete"
            )  # report
        elif not usable:  # bad copy
            write_log_message(
                "WARN", f"KEPT ORIGINAL '{path}': compressed copy failed validation"
            )  # report
        else:  # no gain
            write_log_message(
                "INFO", f"KEPT ORIGINAL '{path}': compressed copy was not smaller"
            )  # report
    write_log_message("DEBUG", "Removing temporary files")  # log the step
    remove_file(input_path)  # clean up
    remove_file(output_path)  # clean up
    verdict = validate_source_pdf(path, path)["verdict"]  # check what will be committed
    if verdict != 0:  # not usable
        handle_invalid_pdf(path, get_file_signature(path), verdict)  # delete or skip
        return  # do not stage
    final_signature = get_file_signature(path)  # current state
    if final_signature[1] > configuration.GITHUB_MAX_FILE_BYTES:  # too large
        exclude_oversized_file(path)  # ignore it
        runtime_state.oversized += 1  # count it
        runtime_state.invalid_pdfs[path] = final_signature  # skip until changed
        runtime_state.invalid_due[path] = 0  # never delete
        return  # do not stage
    stage_paths([path], f"Failed to stage '{path}'.")  # mark as processed
    runtime_state.staged_bytes += final_signature[1]  # grow the batch


def compress_pending_pdfs():  # compress until the batch is full
    room = configuration.MAX_BATCH_SIZE - count_staged_files()  # places left
    if room <= 0:  # batch full
        return  # nothing to do
    pending_paths = list_pdfs_to_compress(room)  # ready files
    if not pending_paths:  # none
        return  # nothing to do
    write_log_message(
        "INFO", f"Found {len(pending_paths)} PDF(s) to compress."
    )  # announce
    verify_free_disk_space()  # check before heavy work
    runtime_state.staged_bytes = count_staged_bytes()  # current batch size
    for index, path in enumerate(pending_paths, 1):  # one by one
        if runtime_state.staged_bytes >= configuration.MAX_BATCH_BYTES:  # size limit
            write_log_message(
                "INFO", "Batch size limit reached; the rest waits."
            )  # report
            break  # stop
        if not os.path.isfile(path) or not is_pdf_finished_downloading(
            path
        ):  # check again
            continue  # skip
        compress_and_stage_pdf(path, f"[{index}/{len(pending_paths)}]")  # process it


# ---------------- Commit and push ----------------


def refresh_batch_counters():  # update the push figures
    runtime_state.staged_files = count_staged_files()  # file count
    runtime_state.staged_bytes = count_staged_bytes()  # byte count
    runtime_state.seconds_since_push = (
        get_current_time() - runtime_state.last_push
    )  # age
    write_log_message(
        "DEBUG",
        f"Status: {runtime_state.staged_files} files, {runtime_state.staged_bytes} bytes, {runtime_state.seconds_since_push}s",
    )  # report


def is_batch_ready():  # has a push limit been reached?
    if runtime_state.staged_files >= configuration.MAX_BATCH_SIZE:  # enough files
        write_log_message(
            "INFO", f"Push trigger: {runtime_state.staged_files} files staged."
        )  # report
    elif runtime_state.staged_bytes >= configuration.MAX_BATCH_BYTES:  # enough bytes
        write_log_message(
            "INFO", f"Push trigger: {runtime_state.staged_bytes} bytes staged."
        )  # report
    elif (
        runtime_state.seconds_since_push >= configuration.MAX_SECONDS_BETWEEN_PUSHES
    ):  # enough time
        write_log_message(
            "INFO",
            f"Push trigger: {runtime_state.seconds_since_push}s since last push.",
        )  # report
    else:  # no limit reached
        return False  # wait
    return True  # push now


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


def commit_staged_batch():  # record the batch
    repository = runtime_state.repository  # short reference
    paths = get_paths_with_status(STAGED_ANY)  # staged files
    timestamp = time.strftime(
        "%Y-%m-%d %H:%M:%S UTC", time.gmtime()
    )  # current UTC time
    message = f"Auto-sync commit ({len(paths)} files) - {timestamp}"  # commit message
    for path in paths:  # each file
        write_log_message("DEBUG", f"[commit-file] {path}")  # list it
    try:  # committing may fail
        author = repository.default_signature  # configured name and email
        tree = repository.index.write_tree()  # snapshot of the index
        write_log_message("INFO", f"Creating commit: {message}")  # log the step
        repository.create_commit(
            "HEAD", author, author, message, tree, [repository.head.target]
        )  # commit
        write_log_message(
            "INFO", f"Commit created: {str(repository.head.target)[:7]}"
        )  # log the step
    except (pygit2.GitError, KeyError) as error:  # failure
        raise FatalError(
            f"Git commit failed (are user.name and user.email set?): {error}"
        )  # stop


def rebase_onto_upstream():  # replay local commits on the remote ones
    repository = runtime_state.repository  # short reference
    _, upstream = get_upstream_branch()  # upstream branch
    local_id, upstream_id = repository.head.target, upstream.target  # both tips
    write_log_message(
        "DEBUG",
        f"Comparing local {str(local_id)[:7]} with remote {str(upstream_id)[:7]}",
    )  # log the step
    if repository.ahead_behind(local_id, upstream_id)[1] == 0:  # nothing new remotely
        write_log_message(
            "DEBUG", "No new commits on the remote; no rebase needed"
        )  # log the step
        return  # no rebase needed
    walker = repository.walk(
        local_id, pygit2.enums.SortMode.TOPOLOGICAL | pygit2.enums.SortMode.REVERSE
    )  # oldest first
    walker.hide(upstream_id)  # only local commits
    tip = repository[upstream_id]  # start at the remote tip
    for commit in walker:  # each local commit
        write_log_message(
            "DEBUG", f"Replaying local commit {str(commit.id)[:7]}"
        )  # log the step
        if len(commit.parents) != 1:  # merge commit
            raise FatalError(
                "A local merge commit cannot be rebased; a person must resolve it."
            )  # stop
        merged_index = repository.merge_trees(
            commit.parents[0].tree, tip.tree, commit.tree
        )  # apply in memory
        if merged_index.conflicts:  # both changed the same thing
            raise FatalError(
                "Rebase conflict while pulling; a person must resolve it."
            )  # stop
        tree = merged_index.write_tree(repository)  # resulting snapshot
        if tree != tip.tree.id:  # not already upstream
            new_id = repository.create_commit(
                None,
                commit.author,
                repository.default_signature,
                commit.message,
                tree,
                [tip.id],
            )  # copy
            tip = repository[new_id]  # advance
    try:  # may clash with local edits
        write_log_message(
            "DEBUG", f"Updating the working files to {str(tip.id)[:7]}"
        )  # log the step
        repository.checkout_tree(
            tip, strategy=pygit2.enums.CheckoutStrategy.SAFE
        )  # never overwrite edits
    except pygit2.GitError as error:  # clash
        raise FatalError(
            f"Uncommitted changes clash with incoming ones; nothing was changed: {error}"
        )  # stop
    repository.head.set_target(tip.id)  # move the branch
    write_log_message(
        "INFO", f"Rebased onto {upstream.shorthand}: HEAD is now {str(tip.id)[:7]}"
    )  # report


def pull_and_push_once():  # one synchronisation attempt
    branch, upstream = get_upstream_branch()  # branches
    remote_name = upstream.remote_name  # remote
    write_log_message(
        "INFO",
        f"Synchronizing branch '{branch.branch_name}' with '{upstream.shorthand}'",
    )  # log the step
    git_directory = runtime_state.repository.path  # .git folder
    status, _ = run_in_worker_process(
        "fetch",
        configuration.GIT_NETWORK_TIMEOUT_SECONDS,
        fetch_remote,
        git_directory,
        remote_name,
        get_ssh_settings(),
    )  # fetch
    if status != "ok":  # failed
        return False  # retry later
    rebase_onto_upstream()  # combine
    target = runtime_state.repository.config[
        f"branch.{branch.branch_name}.merge"
    ]  # remote branch name
    reference_specification = (
        f"refs/heads/{branch.branch_name}:{target}"  # what goes where
    )
    status, _ = run_in_worker_process(
        "push",
        configuration.GIT_NETWORK_TIMEOUT_SECONDS,
        push_remote,
        git_directory,
        remote_name,
        reference_specification,
        get_ssh_settings(),
    )  # push
    return status == "ok"  # result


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
    _, upstream = get_upstream_branch()  # upstream branch
    write_log_message(
        "DEBUG", "Checking for commits left unpushed by an earlier run"
    )  # log the step
    if (
        runtime_state.repository.ahead_behind(
            runtime_state.repository.head.target, upstream.target
        )[0]
        > 0
    ):  # unpushed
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
        refresh_batch_counters()  # step 3: figures
        if is_batch_ready():  # step 4: limit reached
            push_batch()  # commit and push
        log_heartbeat_if_due()  # status line
        write_log_message(
            "DEBUG",
            f"Cycle {runtime_state.cycle} finished; sleeping {configuration.CHECK_INTERVAL_SECONDS}s",
        )  # log the step
        time.sleep(configuration.CHECK_INTERVAL_SECONDS)  # pause


def clean_up(exit_code):  # runs however the script ends
    if not runtime_state.options_applied:  # nothing was started
        return  # done
    write_log_message("INFO", f"Shutting down with exit code {exit_code}.")  # report
    if runtime_state.started:  # the loop ran
        log_statistics()  # final totals
    if runtime_state.work_directory:  # scratch exists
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
